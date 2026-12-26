"""Tests for realtime self-evolution engine (self_evolve.py) & Lisp evo.policy."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import self_evolve  # noqa: E402
import workers  # noqa: E402
from dashboard import server as dash_server  # noqa: E402


class TierAndBoundaryTests(unittest.TestCase):
    def test_rejects_escape_and_protected_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in ("../outside.py", "/etc/passwd", r"C:\Windows\win.ini",
                        ".git/config", ".env", "self_evolve.py"):
                with self.assertRaises(self_evolve.EvolutionError, msg=bad):
                    self_evolve.resolve_repo_path(root, bad)

    def test_tier_authorization_rules(self):
        # tier="app" blocks all self-edits.
        with self.assertRaises(self_evolve.EvolutionError):
            self_evolve.check_tier_authorized("execaps.py", tier=self_evolve.TIER_APP)
        # tier="meta" allows meta modules & Lisp src/, blocks trust root.
        self_evolve.check_tier_authorized("execaps.py", tier=self_evolve.TIER_META)
        self_evolve.check_tier_authorized("src/kernel/dispatch.lisp", tier=self_evolve.TIER_META)
        with self.assertRaises(self_evolve.EvolutionError):
            self_evolve.check_tier_authorized("risk.py", tier=self_evolve.TIER_META)
        # tier="self_root" requires explicit allow_trust_root=True.
        with self.assertRaises(self_evolve.EvolutionError):
            self_evolve.check_tier_authorized(
                "risk.py", tier=self_evolve.TIER_SELF_ROOT, allow_trust_root=False
            )
        self_evolve.check_tier_authorized(
            "risk.py", tier=self_evolve.TIER_SELF_ROOT, allow_trust_root=True
        )
        self_evolve.check_tier_authorized(
            "evaluator/service.py", tier=self_evolve.TIER_SELF_ROOT, allow_trust_root=True
        )

    def test_anti_reward_hacking_detector(self):
        issues = self_evolve.detect_gaming(
            "tests/test_demo.py",
            "self.assertEqual(x, 1)\nself.assertTrue(y)\n",
            "pass\n",
        )
        self.assertTrue(any("removes assertions" in m for m in issues), issues)
        issues2 = self_evolve.detect_gaming(
            "evaluator/service.py",
            'verdict = "fail"',
            'return {"verdict": "pass"}',
        )
        self.assertTrue(any("hardcoded pass verdict" in m for m in issues2), issues2)


class RealtimeHotReloadAndRollbackTests(unittest.TestCase):
    def test_live_hot_reload_promotes_optimization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_name = "evolve_demo_mod_%d" % os.getpid()
            mod_file = root / f"{mod_name}.py"
            mod_file.write_text(
                "def compute(n):\n"
                "    total = 0\n"
                "    for i in range(n):\n"
                "        total += i\n"
                "    return total\n",
                encoding="utf-8",
            )
            sys.path.insert(0, str(root))
            try:
                mod = importlib.import_module(mod_name)
                self.assertEqual(mod.compute(10), 45)
                calls = {"n": 0}

                def bench():
                    calls["n"] += 1
                    # Simulate faster latency once closed-form formula is active.
                    src = mod_file.read_text(encoding="utf-8")
                    lat = 1.0 if "n * (n - 1) // 2" in src else 50.0
                    return {"score": 1.0 if mod.compute(100) == 4950 else 0.0, "latency_ms": lat}

                def canary():
                    ok = (mod.compute(0) == 0 and mod.compute(10) == 45 and mod.compute(100) == 4950)
                    return ok, "canary ok" if ok else "wrong arithmetic"

                def fake_gen(_sys, _usr):
                    return {
                        "text": json.dumps({
                            "rationale": "Use O(1) arithmetic series formula",
                            "edits": [{
                                "path": f"{mod_name}.py",
                                "old": (
                                    "def compute(n):\n"
                                    "    total = 0\n"
                                    "    for i in range(n):\n"
                                    "        total += i\n"
                                    "    return total\n"
                                ),
                                "new": (
                                    "def compute(n):\n"
                                    "    return n * (n - 1) // 2\n"
                                ),
                            }],
                        })
                    }

                evolver = self_evolve.SelfEvolver(
                    repo_root=root,
                    tier=self_evolve.TIER_META,
                    generate_fn=fake_gen,
                    history_path=root / "history.jsonl",
                )
                res = evolver.evolve(
                    "Optimize compute(n) to O(1)",
                    [f"{mod_name}.py"],
                    benchmark_fn=bench,
                    canary_fn=canary,
                    require_improvement=True,
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["verdict"], "promoted")
                self.assertIn(mod_name, res["reloaded"])
                # The already-imported module is live-updated in-process!
                self.assertEqual(mod.compute(1000), 499500)
                self.assertIn("n * (n - 1) // 2", mod_file.read_text(encoding="utf-8"))
            finally:
                sys.modules.pop(mod_name, None)
                if str(root) in sys.path:
                    sys.path.remove(str(root))

    def test_canary_failure_triggers_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_name = "evolve_bad_mod_%d" % os.getpid()
            orig_src = "def double(x):\n    return x * 2\n"
            mod_file = root / f"{mod_name}.py"
            mod_file.write_text(orig_src, encoding="utf-8")
            sys.path.insert(0, str(root))
            try:
                mod = importlib.import_module(mod_name)

                def canary():
                    return (mod.double(7) == 14), "must equal 14"

                def bad_gen(_sys, _usr):
                    return {
                        "text": json.dumps({
                            "rationale": "buggy rewrite",
                            "edits": [{
                                "path": f"{mod_name}.py",
                                "old": "return x * 2",
                                "new": "return x * 3",
                            }],
                        })
                    }

                evolver = self_evolve.SelfEvolver(
                    repo_root=root,
                    tier=self_evolve.TIER_META,
                    generate_fn=bad_gen,
                    history_path=root / "history.jsonl",
                )
                res = evolver.evolve(
                    "Optimize double",
                    [f"{mod_name}.py"],
                    canary_fn=canary,
                    max_rounds=1,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["verdict"], "rolled_back")
                self.assertIn("immutable canary rejected", res["reason"])
                # File bytes AND live module state restored atomically!
                self.assertEqual(mod_file.read_text(encoding="utf-8"), orig_src)
                self.assertEqual(mod.double(7), 14)
            finally:
                sys.modules.pop(mod_name, None)
                if str(root) in sys.path:
                    sys.path.remove(str(root))


class DashboardEvolveEndpointTests(unittest.TestCase):
    def test_evolve_status_and_trust_root_refusal(self):
        ctx = SimpleNamespace(root=ROOT, manager=None, agent=None)
        st, body = dash_server.dispatch("GET", "/api/evolve/status", b"", ctx)
        self.assertEqual(st, 200)
        self.assertIn("self_root", body["tiers"])

        # Attempting trust-root mutation without allow_trust_root=True -> 403
        req = json.dumps({
            "goal": "edit risk",
            "targets": ["risk.py"],
            "tier": "self_root",
            "allow_trust_root": False,
        }).encode("utf-8")
        st2, body2 = dash_server.dispatch("POST", "/api/evolve/step", req, ctx)
        self.assertEqual(st2, 403)
        self.assertIn("allow_trust_root=True", body2["error"])


class LispPolicyEvolutionTests(unittest.TestCase):
    def test_sbcl_evo_policy_propose_promote_rollback(self):
        sbcl = workers.resolve_sbcl()
        if not sbcl or not os.path.exists(sbcl):
            self.skipTest("SBCL not installed")
        root_lisp = str(ROOT).replace("\\", "/")
        if not root_lisp.endswith("/"):
            root_lisp += "/"
        code = (
            '(require "asdf")\n'
            '(push #P"%s" asdf:*central-registry*)\n'
            '(asdf:load-system :graygoo)\n'
            '(let* ((p1 (evo.policy:propose-policy-change :max-repairs 4 :reason "tune"))\n'
            '       (g1 (evo.policy:promote-policy-change p1))\n'
            '       (v1 (evo.policy:policy-value :max-repairs))\n'
            '       (g2 (evo.policy:rollback-policy 0))\n'
            '       (v2 (evo.policy:policy-value :max-repairs :unset)))\n'
            '  (assert (= g1 1))\n'
            '  (assert (= v1 4))\n'
            '  (assert (= g2 2))\n'
            '  (assert (eq v2 :unset))\n'
            '  (format t "POLICY-EVOLVE-OK~%%"))\n'
            '(sb-ext:exit :code 0)\n' % root_lisp
        )
        with tempfile.NamedTemporaryFile(
            "w", suffix=".lisp", delete=False, encoding="utf-8"
        ) as fh:
            fh.write(code)
            script = fh.name
        try:
            proc = subprocess.run(
                [sbcl, "--non-interactive", "--no-userinit", "--no-sysinit",
                 "--disable-debugger", "--load", script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
            )
            out = (proc.stdout or b"").decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0, out)
            self.assertIn("POLICY-EVOLVE-OK", out)
        finally:
            try:
                os.unlink(script)
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
