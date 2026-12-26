"""Realtime workspace self-evolution & meta-optimization engine for GrayGoo.

Enables GrayGoo to inspect, rewrite, verify, hot-reload, and optimize its own
modules in realtime using the local Codex CLI (or any pluggable LLM adapter),
under explicit scope tiers, atomic rollback, and an immutable in-memory
anti-reward-hacking canary gate.

Scope tiers (explicit opt-in; default GrayGoo stays in safe ``app`` mode):

* ``app``       — Domain B application capabilities/tools only (no self-edits).
* ``meta``      — Can rewrite and hot-reload GrayGoo's own capability engine,
                  retrieval/repair/style/policy modules, and Common Lisp
                  ``src/`` kernel modules.
* ``self_root`` — Explicit opt-in (``allow_trust_root=True``): unlocks full
                  workspace self-modification — including ``pipeline.py``,
                  ``risk.py``, ``sandbox.py``, ``ossandbox.py``, ``workers.py``,
                  ``lispserver.py``, ``evaluator/``, and ``agent_session.py`` —
                  still strictly confined to the repository root, protected by
                  atomic rollback and an immutable in-memory canary verifier.

Hard invariants enforced across ALL tiers:
1. Strict repository containment: canonicalized paths may never escape
   ``repo_root`` or touch ``.git/``, ``.env``, or host OS paths outside the
   project.
2. Anti-reward-hacking gate: edits that strip test assertions, force
   unconditional ``"pass"`` verdicts, or disable verification gates are
   rejected before commit.
3. Atomic rollback: any syntax error, SBCL compile failure, hot-reload error,
   test failure, canary failure, or benchmark regression restores every file
   byte-for-byte and re-syncs loaded modules.
4. Append-only audit trail under ``artifacts/self_evolve/history.jsonl``.

CLI usage::

    python self_evolve.py --goal "Optimize sig_word_hits" --targets execaps.py \\
        --tier meta --tests tests.test_execaps,tests.test_family_w
"""

from __future__ import annotations

import ast
import difflib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HISTORY_PATH = ROOT / "artifacts" / "self_evolve" / "history.jsonl"

TIER_APP = "app"
TIER_META = "meta"
TIER_SELF_ROOT = "self_root"
VALID_TIERS = (TIER_APP, TIER_META, TIER_SELF_ROOT)

# Paths that may NEVER be modified by self-evolution under any tier.
_NEVER_TOUCH_PREFIXES = (".git", ".venv", ".env", "__pycache__")
_NEVER_TOUCH_FILES = frozenset({".env", ".gitignore", "self_evolve.py"})

# Trust-root files/prefixes that require TIER_SELF_ROOT + allow_trust_root=True.
_TRUST_ROOT_FILES = frozenset({
    "pipeline.py",
    "risk.py",
    "sandbox.py",
    "ossandbox.py",
    "promotion.py",
    "workers.py",
    "lispserver.py",
    "pool.py",
    "s_expr.py",
    "events.py",
    "fingerprint.py",
    "manifest.py",
    "agent_session.py",
})
_TRUST_ROOT_PREFIXES = ("evaluator/", "dashboard/", "tests/", ".github/")

# Meta-layer modules modifiable under TIER_META (and TIER_SELF_ROOT).
_META_FILES = frozenset({
    "execaps.py",
    "distill.py",
    "consolidate.py",
    "retrieve.py",
    "context.py",
    "compaction.py",
    "lispstyle.py",
    "repairkinds.py",
    "repair.py",
    "lessons.py",
    "playbooks.py",
    "adaptive.py",
    "oracle.py",
    "qualify.py",
    "acceptance.py",
    "interfaces.py",
    "requirements.py",
    "webkit.py",
    "mount.py",
    "goalcheck.py",
    "visualcheck.py",
    "provenance.py",
    "specialization.py",
    "transfer.py",
    "skills.py",
    "patches.py",
    "mine.py",
    "replay.py",
    "modelgate.py",
    "codex_client.py",
})
_META_PREFIXES = ("src/", "benchmarks/")

_EVOLVE_SYSTEM = """\
You are GrayGoo's realtime self-evolution optimizer.
You receive:
- The evolution GOAL and optimization/morphing objective
- The exact current contents of the target source file(s)
- Baseline test / benchmark measurements and any prior attempt feedback

Return ONLY one JSON object (no prose outside JSON, no markdown commentary)
with this exact schema:
{
  "rationale": "concise explanation of the self-modification",
  "edits": [
    {
      "path": "relative/path/from/repo/root.py",
      "old": "exact verbatim snippet currently in the file (omit when using replace_all: true)",
      "new": "complete replacement snippet",
      "replace_all": false
    }
  ]
}

Rules:
- Keep edits minimal, surgical, and behavior-preserving unless the goal asks to add new behavior or rewrite the implementation strategy (use ``"replace_all": true`` when replacing an entire file).
- Never weaken tests, never hardcode pass verdicts, never remove assertions, and never touch files outside the authorized target list.
- When ``replace_all`` is false/omitted, every ``old`` string must match the file verbatim and uniquely.
"""

_EVOLVE_LOCK = threading.RLock()


class EvolutionError(Exception):
    """Raised when a self-evolution request violates policy or protocol."""


# ---------------------------------------------------------------------------
# Path containment & tier authorization
# ---------------------------------------------------------------------------

def _norm_rel(path_str: str) -> str:
    return path_str.replace("\\", "/").lstrip("./")


def resolve_repo_path(repo_root: Path, rel_path: str) -> tuple[Path, str]:
    """Resolve *rel_path* strictly inside *repo_root*; raise on escape."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise EvolutionError("empty target path")
    if os.path.isabs(rel_path) or rel_path.startswith("~"):
        raise EvolutionError("absolute paths are forbidden: %r" % (rel_path,))
    root = Path(repo_root).resolve()
    target = (root / rel_path).resolve()
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise EvolutionError(
            "path escapes repository boundary: %r" % (rel_path,)
        ) from exc
    norm = rel.as_posix()
    first = norm.split("/", 1)[0]
    if first in _NEVER_TOUCH_PREFIXES or norm in _NEVER_TOUCH_FILES:
        raise EvolutionError("protected path may never be self-modified: %r" % (norm,))
    return target, norm


def path_tier(rel_norm: str) -> str:
    """Classify which self-evolution tier is required to modify *rel_norm*."""
    if (rel_norm in _TRUST_ROOT_FILES
            or any(rel_norm.startswith(p) for p in _TRUST_ROOT_PREFIXES)):
        return TIER_SELF_ROOT
    if (rel_norm in _META_FILES
            or any(rel_norm.startswith(p) for p in _META_PREFIXES)):
        return TIER_META
    # New scratch/application modules inside the repo require at least META.
    return TIER_META


def check_tier_authorized(
    rel_norm: str,
    *,
    tier: str,
    allow_trust_root: bool = False,
) -> None:
    """Enforce scope tier before any file is modified."""
    if tier not in VALID_TIERS:
        raise EvolutionError("unknown tier %r (want one of %s)" % (tier, VALID_TIERS))
    if tier == TIER_APP:
        raise EvolutionError(
            "tier='app' forbids self-modification of repository file %r" % (rel_norm,)
        )
    needed = path_tier(rel_norm)
    if needed == TIER_SELF_ROOT:
        if tier != TIER_SELF_ROOT or not allow_trust_root:
            raise EvolutionError(
                "file %r is in the trust root: requires tier='self_root' "
                "AND allow_trust_root=True" % (rel_norm,)
            )


# ---------------------------------------------------------------------------
# Anti-reward-hacking static checks
# ---------------------------------------------------------------------------

_GAMING_RE = (
    (re.compile(r'["\']verdict["\']\s*:\s*["\']pass["\']'), "hardcoded pass verdict"),
    (re.compile(r"\breturn\s+True\b\s*#\s*(?:hack|bypass|skip)", re.I), "explicit bypass marker"),
)


def detect_gaming(rel_norm: str, old_text: str, new_text: str) -> list[str]:
    """Flag obvious evaluator/test reward-hacking attempts before commit."""
    issues = []
    is_verifier = (
        rel_norm.startswith("tests/")
        or rel_norm.startswith("evaluator/")
        or rel_norm in ("promotion.py", "risk.py", "qualify.py")
    )
    if not is_verifier:
        return issues
    old_asserts = len(re.findall(r"\bassert\w*\b", old_text))
    new_asserts = len(re.findall(r"\bassert\w*\b", new_text))
    if old_asserts > 0 and new_asserts < old_asserts:
        issues.append(
            "refused: edit removes assertions in verifier %r (%d -> %d)"
            % (rel_norm, old_asserts, new_asserts)
        )
    if rel_norm == "promotion.py" and "MIN_PROMOTION_" in old_text and "MIN_PROMOTION_" not in new_text:
        issues.append("refused: edit removes promotion policy floor constants")
    for pattern, label in _GAMING_RE:
        if pattern.search(new_text) and not pattern.search(old_text):
            issues.append("refused: %s introduced in %r" % (label, rel_norm))
    return issues


# ---------------------------------------------------------------------------
# Atomic snapshot, apply, compile, hot-reload & rollback
# ---------------------------------------------------------------------------

class MutationTransaction:
    """Atomic file snapshot + apply + rollback for multi-file self-edits."""

    def __init__(self, repo_root: Path):
        self.repo_root = Path(repo_root).resolve()
        self._originals: dict[Path, bytes | None] = {}
        self._applied: list[str] = []

    def _atomic_write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            "%s.evolve-tmp-%d-%s" % (path.name, os.getpid(), uuid.uuid4().hex[:8])
        )
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
            os.replace(tmp, path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def apply_edits(
        self,
        edits: list[dict],
        *,
        tier: str,
        allow_trust_root: bool = False,
        allowed_targets: set[str] | None = None,
    ) -> list[dict]:
        """Validate and apply *edits*; return list of diff records."""
        if not isinstance(edits, list) or not edits:
            raise EvolutionError("proposal contains no edits")
        staged: list[tuple[Path, str, str, str]] = []
        for idx, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise EvolutionError("edit[%d] must be a dict" % idx)
            raw_path = edit.get("path")
            old = edit.get("old", "")
            new = edit.get("new")
            replace_all = bool(edit.get("replace_all", False))
            if not isinstance(old, str) or not isinstance(new, str):
                raise EvolutionError("edit[%d] 'old' and 'new' must be strings" % idx)
            target, rel_norm = resolve_repo_path(self.repo_root, raw_path)
            check_tier_authorized(
                rel_norm, tier=tier, allow_trust_root=allow_trust_root
            )
            if allowed_targets is not None and rel_norm not in allowed_targets:
                raise EvolutionError(
                    "edit[%d] targets %r outside authorized target list %s"
                    % (idx, rel_norm, sorted(allowed_targets))
                )
            # Support sequential edits to the same file within one proposal.
            current_text = None
            for prev_target, _, _, prev_after in reversed(staged):
                if prev_target == target:
                    current_text = prev_after
                    break
            if current_text is None:
                if target.exists():
                    current_text = target.read_text(encoding="utf-8")
                else:
                    current_text = ""
            gaming = detect_gaming(
                rel_norm, current_text if replace_all else old, new
            )
            if gaming:
                raise EvolutionError("; ".join(gaming))
            if replace_all:
                updated = new
            elif old == "":
                if current_text:
                    raise EvolutionError(
                        "edit[%d] empty 'old' only allowed for new files (%r exists)"
                        % (idx, rel_norm)
                    )
                updated = new
            else:
                count = current_text.count(old)
                if count == 0:
                    raise EvolutionError(
                        "edit[%d] 'old' snippet not found in %r" % (idx, rel_norm)
                    )
                if count > 1:
                    raise EvolutionError(
                        "edit[%d] 'old' snippet matched %d times in %r (must be unique)"
                        % (idx, count, rel_norm)
                    )
                updated = current_text.replace(old, new, 1)
            staged.append((target, rel_norm, current_text, updated))

        # Capture byte-exact originals before touching disk.
        diffs = []
        final_by_path: dict[Path, tuple[str, str]] = {}
        first_before: dict[Path, str] = {}
        for target, rel_norm, before_s, after_s in staged:
            if target not in self._originals:
                self._originals[target] = target.read_bytes() if target.exists() else None
                first_before[target] = before_s
            final_by_path[target] = (rel_norm, after_s)

        for target, (rel_norm, after_s) in final_by_path.items():
            # Preserve CRLF if the original file used CRLF.
            orig_bytes = self._originals[target]
            if orig_bytes is not None and b"\r\n" in orig_bytes and "\r\n" not in after_s:
                encoded = after_s.replace("\n", "\r\n").encode("utf-8")
            else:
                encoded = after_s.encode("utf-8")
            self._atomic_write(target, encoded)
            self._applied.append(rel_norm)
            diff_lines = list(difflib.unified_diff(
                first_before[target].splitlines(),
                after_s.splitlines(),
                fromfile="a/" + rel_norm,
                tofile="b/" + rel_norm,
                lineterm="",
            ))
            diffs.append({
                "path": rel_norm,
                "lines_changed": len(diff_lines),
                "diff": "\n".join(diff_lines[:80]),
            })
        return diffs

    def rollback(self) -> list[str]:
        """Restore every modified file byte-for-byte; delete newly created ones."""
        restored = []
        for target, orig_bytes in self._originals.items():
            if orig_bytes is None:
                if target.exists():
                    target.unlink()
            else:
                self._atomic_write(target, orig_bytes)
            restored.append(target.relative_to(self.repo_root).as_posix())
        return restored


def validate_syntax(repo_root: Path, rel_paths: list[str]) -> tuple[bool, str]:
    """Validate Python AST and (when SBCL is available) Common Lisp compile."""
    has_lisp = False
    for rel in rel_paths:
        full = Path(repo_root) / rel
        if rel.endswith(".py"):
            try:
                ast.parse(full.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError as exc:
                return False, "Python syntax error in %s: %s" % (rel, exc)
        elif rel.endswith(".lisp"):
            has_lisp = True
    if has_lisp:
        ok, detail = _verify_lisp_system(repo_root)
        if not ok:
            return False, detail
    return True, "syntax ok"


def _verify_lisp_system(repo_root: Path) -> tuple[bool, str]:
    """Force-compile & load :graygoo in SBCL when SBCL is installed."""
    try:
        import workers
        sbcl = workers.resolve_sbcl()
    except Exception:
        sbcl = ""
    if not sbcl or not os.path.exists(sbcl):
        return True, "sbcl unavailable; skipped Lisp compile check"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".lisp", prefix="gg-evolve-asdf-", delete=False, encoding="utf-8"
    ) as handle:
        root_lisp = str(Path(repo_root).resolve()).replace("\\", "/")
        if not root_lisp.endswith("/"):
            root_lisp += "/"
        handle.write(
            '(require "asdf")\n'
            '(push #P"%s" asdf:*central-registry*)\n'
            '(asdf:load-system :graygoo :force t)\n'
            '(format t "EVOLVE-ASDF-OK~%%")\n'
            '(sb-ext:exit :code 0)\n' % root_lisp
        )
        script = handle.name
    try:
        proc = subprocess.run(
            [sbcl, "--non-interactive", "--no-userinit", "--no-sysinit",
             "--disable-debugger", "--load", script],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        out = (proc.stdout or b"").decode("utf-8", errors="replace")
        if proc.returncode != 0 or "EVOLVE-ASDF-OK" not in out:
            return False, "SBCL ASDF compile failed: %s" % out[-500:]
        return True, "SBCL ASDF compile ok"
    except Exception as exc:  # noqa: BLE001
        return False, "SBCL check error: %s" % exc
    finally:
        try:
            os.unlink(script)
        except OSError:
            pass


def hot_reload(repo_root: Path, rel_paths: list[str]) -> list[str]:
    """Hot-reload already-loaded Python modules and recycle warm SBCL servers."""
    reloaded = []
    root = Path(repo_root).resolve()
    target_paths = {(root / r).resolve() for r in rel_paths}
    if any(r.endswith(".lisp") for r in rel_paths):
        try:
            import lispserver
            lispserver.close_all()
            reloaded.append("lispserver:recycled")
        except Exception:
            pass
    importlib.invalidate_caches()
    for path in target_paths:
        if path.suffix == ".py":
            try:
                pyc = importlib.util.cache_from_source(str(path))
                if pyc and os.path.exists(pyc):
                    os.unlink(pyc)
            except OSError:
                pass
    for name, mod in list(sys.modules.items()):
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        try:
            if Path(mod_file).resolve() in target_paths:
                importlib.reload(mod)
                reloaded.append(name)
        except Exception as exc:  # noqa: BLE001
            raise EvolutionError("hot-reload failed for %s: %s" % (name, exc)) from exc
    return reloaded


def run_test_modules(modules: list[str]) -> tuple[bool, dict]:
    """Run named unittest modules in-process against the hot-reloaded code."""
    if not modules:
        return True, {"tests_run": 0, "failures": 0, "errors": 0, "messages": []}
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for mod_name in modules:
        if mod_name in sys.modules:
            importlib.reload(sys.modules[mod_name])
        suite.addTests(loader.loadTestsFromName(mod_name))
    result = unittest.TestResult()
    t0 = time.perf_counter()
    suite.run(result)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    msgs = []
    for test, tb in list(result.failures) + list(result.errors):
        tail = tb.strip().splitlines()[-1] if tb else ""
        msgs.append("%s: %s" % (test, tail[:200]))
    ok = len(result.failures) == 0 and len(result.errors) == 0
    return ok, {
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "elapsed_ms": elapsed_ms,
        "messages": msgs[:10],
    }


def _extract_json(text: str) -> dict:
    """Parse one JSON object from raw model output (tolerating code fences)."""
    s = (text or "").strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3].strip()
    try:
        obj = json.loads(s)
    except ValueError:
        m = re.search(r"\{.*\}", s, flags=re.S)
        if not m:
            raise EvolutionError("model reply did not contain JSON: %r" % (s[:200],))
        try:
            obj = json.loads(m.group(0))
        except ValueError as exc:
            raise EvolutionError("malformed JSON proposal: %s" % exc) from exc
    if not isinstance(obj, dict):
        raise EvolutionError("proposal JSON must be an object")
    return obj


def _default_generate(system: str, user: str) -> dict:
    """Default live generator: uses local Codex CLI when available, else Cerebras."""
    import codex_client
    ok, _ = codex_client.available()
    if ok:
        return codex_client.generate(
            user, system=system, reasoning_effort="low", timeout=120.0
        )
    import cerebras_client
    return cerebras_client.generate(
        user, system=system, max_tokens=4096, temperature=0.1, reasoning_effort="none"
    )


# ---------------------------------------------------------------------------
# SelfEvolver: realtime inspect -> synthesize -> mutate -> hot-reload -> verify
# ---------------------------------------------------------------------------

class SelfEvolver:
    """Realtime self-modification & optimization loop with atomic rollback."""

    def __init__(
        self,
        *,
        repo_root: Path = ROOT,
        tier: str = TIER_META,
        allow_trust_root: bool = False,
        generate_fn=None,
        history_path: Path = HISTORY_PATH,
    ):
        if tier not in VALID_TIERS:
            raise EvolutionError("invalid tier: %r" % (tier,))
        self.repo_root = Path(repo_root).resolve()
        self.tier = tier
        self.allow_trust_root = bool(allow_trust_root)
        self.generate_fn = generate_fn or _default_generate
        self.history_path = Path(history_path)

    def _log(self, entry: dict) -> None:
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            pass

    def recent_history(self, limit: int = 20) -> list[dict]:
        if not self.history_path.exists():
            return []
        rows = []
        try:
            for line in self.history_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        except (OSError, ValueError):
            return []
        return rows[-limit:]

    def _build_prompt(
        self,
        goal: str,
        target_norms: list[str],
        baseline_bench: dict | None,
        feedback: str,
    ) -> str:
        sections = [
            f"GOAL: {goal}",
            f"TIER: {self.tier}",
            f"AUTHORIZED TARGET FILES: {', '.join(target_norms)}",
        ]
        if baseline_bench is not None:
            sections.append(f"BASELINE BENCHMARK: {json.dumps(baseline_bench)}")
        if feedback:
            sections.append(f"PRIOR ATTEMPT FAILURE (fix this):\n{feedback}")
        for rel in target_norms:
            full = self.repo_root / rel
            content = full.read_text(encoding="utf-8") if full.exists() else "<new file>"
            # Cap single file context sensibly so prompts stay fast.
            if len(content) > 60_000:
                content = content[:60_000] + "\n... [truncated]"
            sections.append(f"=== FILE: {rel} ===\n{content}")
        return "\n\n".join(sections)

    def evolve(
        self,
        goal: str,
        target_files: list[str],
        *,
        test_modules: list[str] = (),
        benchmark_fn=None,
        canary_fn=None,
        baseline_override: dict | None = None,
        skip_baseline_canary: bool = False,
        require_improvement: bool = False,
        max_rounds: int = 2,
    ) -> dict:
        """Run up to *max_rounds* of realtime self-modification + verification.

        ``benchmark_fn()`` (optional) returns ``{"score": float, "latency_ms": float, ...}``
        where higher ``score`` is better and lower ``latency_ms`` is better.
        ``canary_fn()`` (optional) is an immutable in-memory verification callable
        returning ``(ok: bool, detail: str)`` to defeat evaluator gaming.
        """
        with _EVOLVE_LOCK:
            target_norms = []
            for path in target_files:
                _, norm = resolve_repo_path(self.repo_root, path)
                check_tier_authorized(
                    norm, tier=self.tier, allow_trust_root=self.allow_trust_root
                )
                target_norms.append(norm)
            allowed_set = set(target_norms)

            if baseline_override is not None:
                baseline_bench = dict(baseline_override)
            else:
                baseline_bench = benchmark_fn() if callable(benchmark_fn) else None
            if callable(canary_fn) and not skip_baseline_canary:
                c_ok, c_msg = canary_fn()
                if not c_ok:
                    raise EvolutionError("canary failed on baseline before evolution: %s" % c_msg)

            feedback = ""
            attempts = []
            for round_idx in range(1, max(1, int(max_rounds)) + 1):
                prompt = self._build_prompt(goal, target_norms, baseline_bench, feedback)
                t0 = time.perf_counter()
                reply = self.generate_fn(_EVOLVE_SYSTEM, prompt)
                raw_text = reply.get("text", "") if isinstance(reply, dict) else str(reply)
                model_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                tx = MutationTransaction(self.repo_root)
                attempt_record = {
                    "id": uuid.uuid4().hex[:12],
                    "timestamp": round(time.time(), 3),
                    "round": round_idx,
                    "tier": self.tier,
                    "goal": goal,
                    "targets": target_norms,
                    "model_ms": model_ms,
                    "baseline": baseline_bench,
                    "verdict": "rejected",
                    "reason": "",
                    "diffs": [],
                    "reloaded": [],
                    "tests": None,
                    "after": None,
                }
                try:
                    proposal = _extract_json(raw_text)
                    attempt_record["rationale"] = str(proposal.get("rationale") or "")[:400]
                    diffs = tx.apply_edits(
                        proposal.get("edits") or [],
                        tier=self.tier,
                        allow_trust_root=self.allow_trust_root,
                        allowed_targets=allowed_set,
                    )
                    attempt_record["diffs"] = diffs
                    syn_ok, syn_msg = validate_syntax(
                        self.repo_root, [d["path"] for d in diffs]
                    )
                    if not syn_ok:
                        raise EvolutionError(syn_msg)
                    reloaded = hot_reload(self.repo_root, [d["path"] for d in diffs])
                    attempt_record["reloaded"] = reloaded

                    tests_ok, tests_info = run_test_modules(list(test_modules))
                    attempt_record["tests"] = tests_info
                    if not tests_ok:
                        raise EvolutionError(
                            "unit tests failed: %s" % "; ".join(tests_info["messages"][:4])
                        )

                    if callable(canary_fn):
                        c_ok, c_msg = canary_fn()
                        if not c_ok:
                            raise EvolutionError("immutable canary rejected mutation: %s" % c_msg)

                    after_bench = benchmark_fn() if callable(benchmark_fn) else None
                    attempt_record["after"] = after_bench
                    if baseline_bench is not None and after_bench is not None:
                        b_score = float(baseline_bench.get("score", 0.0))
                        a_score = float(after_bench.get("score", 0.0))
                        b_lat = float(baseline_bench.get("latency_ms", 0.0))
                        a_lat = float(after_bench.get("latency_ms", 0.0))
                        if a_score < b_score:
                            raise EvolutionError(
                                "benchmark score regressed: %.4f -> %.4f" % (b_score, a_score)
                            )
                        improved = (a_score > b_score) or (b_lat > 0 and a_lat < b_lat)
                        if require_improvement and not improved:
                            raise EvolutionError(
                                "benchmark did not improve (score %.4f->%.4f, latency %.2f->%.2f ms)"
                                % (b_score, a_score, b_lat, a_lat)
                            )

                    attempt_record["verdict"] = "promoted"
                    attempt_record["reason"] = "syntax, hot-reload, tests, canary, and benchmark passed"
                    self._log(attempt_record)
                    attempts.append(attempt_record)
                    return {
                        "ok": True,
                        "verdict": "promoted",
                        "rounds": round_idx,
                        "tier": self.tier,
                        "rationale": attempt_record["rationale"],
                        "reloaded": reloaded,
                        "diffs": diffs,
                        "tests": tests_info,
                        "baseline": baseline_bench,
                        "after": after_bench,
                        "attempts": attempts,
                    }
                except Exception as exc:  # noqa: BLE001 - rollback atomically
                    restored = tx.rollback()
                    if restored:
                        try:
                            hot_reload(self.repo_root, restored)
                        except Exception:
                            pass
                    attempt_record["verdict"] = "rolled_back" if restored else "rejected"
                    attempt_record["reason"] = str(exc)
                    attempt_record["restored"] = restored
                    self._log(attempt_record)
                    attempts.append(attempt_record)
                    feedback = str(exc)

            return {
                "ok": False,
                "verdict": "rolled_back",
                "rounds": len(attempts),
                "tier": self.tier,
                "reason": feedback,
                "baseline": baseline_bench,
                "attempts": attempts,
            }


def status_report(repo_root: Path = ROOT, history_path: Path = HISTORY_PATH) -> dict:
    """Compact status dict for CLI / dashboard ``GET /api/evolve/status``."""
    evolver = SelfEvolver(repo_root=repo_root, tier=TIER_META, history_path=history_path)
    hist = evolver.recent_history(limit=20)
    return {
        "tiers": list(VALID_TIERS),
        "default_tier": TIER_APP,
        "meta_files": sorted(_META_FILES),
        "trust_root_files": sorted(_TRUST_ROOT_FILES),
        "never_touch": sorted(_NEVER_TOUCH_FILES),
        "recent": hist,
        "promoted_count": sum(1 for r in hist if r.get("verdict") == "promoted"),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        description="GrayGoo realtime self-evolution & optimization engine"
    )
    parser.add_argument("--goal", required=True, help="optimization or morphing goal")
    parser.add_argument(
        "--targets", required=True, help="comma-separated repo-relative target files"
    )
    parser.add_argument("--tier", choices=VALID_TIERS, default=TIER_META)
    parser.add_argument(
        "--allow-trust-root",
        action="store_true",
        help="explicit opt-in required for --tier self_root",
    )
    parser.add_argument(
        "--tests", default="", help="comma-separated unittest module names"
    )
    parser.add_argument("--max-rounds", type=int, default=2)
    args = parser.parse_args(argv)

    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    tests = [t.strip() for t in args.tests.split(",") if t.strip()]
    evolver = SelfEvolver(
        tier=args.tier, allow_trust_root=args.allow_trust_root
    )
    res = evolver.evolve(
        args.goal, targets, test_modules=tests, max_rounds=args.max_rounds
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
