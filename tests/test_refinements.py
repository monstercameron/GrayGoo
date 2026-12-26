"""Regression & capability tests for GrayGoo security, bug, and thesis refinements.

All tests are offline and stdlib-only (no SBCL executable or network required).
Covers:
  1. distill.py io.open/FileIO AST+runtime block, env scrubbing, ossandbox wiring
  2. lispserver.py lexical wire isolation + serious-condition handling,
     lispstyle.py host-stream rejection
  3. s_expr.py CL reader-escape / reader-macro differential closure (#73)
  4. pool.py allowlist env scrub, fail-closed sandbox, read-all-before-compile,
     generation expiry
  5. promotion.py policy-floor threshold enforcement, monotonic rollback epoch,
     thread-safe atomic writes
  6. qualify.py real_rows preservation (shadowing bug fix)
  7. agent_session.py ToolRegistry per-prompt call cache preservation
  8. dashboard/server.py HTTP PUT handler support
  9. execaps.py paraphrase-resilient retrieval/composition + veto preservation,
     distill.py automatic sibling-pair discovery
 10. Common Lisp runtime source invariants (dispatch, registry, transfer)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_session as ag  # noqa: E402
import distill  # noqa: E402
import events  # noqa: E402
import execaps  # noqa: E402
import lispserver  # noqa: E402
import lispstyle  # noqa: E402
import ossandbox  # noqa: E402
import pool  # noqa: E402
import promotion  # noqa: E402
import qualify  # noqa: E402
import risk  # noqa: E402
import s_expr  # noqa: E402
from dashboard import server as dash_server  # noqa: E402


class DistillSecurityTests(unittest.TestCase):
    def test_gate_blocks_io_open_and_fileio(self):
        attacks = [
            "import io\ndef applies(t): return True\ndef solve(t): return io.open('.env').read()\n",
            "import io\ndef applies(t): return True\ndef solve(t): return str(io.FileIO('.env'))\n",
            "from io import open\ndef applies(t): return True\ndef solve(t): return open('.env').read()\n",
            "from io import FileIO\ndef applies(t): return True\ndef solve(t): return str(FileIO('.env'))\n",
            "import io\ndef applies(t): return True\ndef solve(t): return getattr(io, 'open')('.env').read()\n",
        ]
        for src in attacks:
            with self.assertRaises(distill.DistillError, msg=src):
                distill.gate_source(src)

    def test_gate_and_rehearse_still_allow_stringio(self):
        code = (
            "import csv, io, json\n"
            "def applies(t): return ',' in t\n"
            "def solve(t):\n"
            "    rows = list(csv.DictReader(io.StringIO(t)))\n"
            "    return json.dumps(rows)\n"
        )
        distill.gate_source(code)
        solve, applies = distill._exec_trusted(code, "stringio-ok")
        self.assertTrue(applies("a,b\n1,2"))
        self.assertEqual(json.loads(solve("a,b\n1,2")), [{"a": "1", "b": "2"}])
        outs, flags, errs = distill.rehearse(code, ["a,b\n1,2"], timeout=15)
        self.assertEqual(flags, [True])
        self.assertEqual(errs, {})
        self.assertEqual(json.loads(outs[0]), [{"a": "1", "b": "2"}])

    def test_safe_io_proxy_lacks_open_at_runtime(self):
        mod = distill._safe_import("io")
        self.assertTrue(hasattr(mod, "StringIO"))
        self.assertFalse(hasattr(mod, "open"))
        self.assertFalse(hasattr(mod, "FileIO"))
        with self.assertRaises(ImportError):
            distill._safe_import("io", fromlist=("open",))

    def test_rehearsal_env_strips_secrets_by_allowlist(self):
        dirty = {
            "PATH": "/usr/bin",
            "SYSTEMROOT": r"C:\Windows",
            "CEREBRAS_API_KEY": "secret-cerebras",
            "AWS_SECRET_ACCESS_KEY": "secret-aws",
            "GITHUB_TOKEN": "secret-gh",
        }
        cleaned = distill._rehearsal_env(dirty)
        self.assertEqual(cleaned["PATH"], "/usr/bin")
        self.assertEqual(cleaned["SYSTEMROOT"], r"C:\Windows")
        for secret in ("CEREBRAS_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(secret, cleaned)

    def test_rehearse_routes_through_ossandbox_popen(self):
        refusal = ossandbox.SandboxError("forced refusal")
        with mock.patch.object(distill.ossandbox, "popen", side_effect=refusal):
            with self.assertRaises(distill.DistillError) as ctx:
                distill.rehearse("def applies(t): return True\ndef solve(t): return t", ["x"])
        self.assertIn("sandbox refused", str(ctx.exception))


class LispServerAndStyleSecurityTests(unittest.TestCase):
    def test_lispserver_captures_wire_lexically_and_redirects_terminal_io(self):
        self.assertIn("(let ((gg-wire *terminal-io*))", lispserver._LOOP)
        self.assertIn("(*terminal-io* out)", lispserver._LOOP)
        self.assertIn("(*query-io* out)", lispserver._LOOP)
        self.assertIn("(*debug-io* out)", lispserver._LOOP)
        self.assertIn("(serious-condition (c)", lispserver._LOOP)

    def test_lispstyle_rejects_host_stream_references(self):
        spoof = '(defun f (x) (format *terminal-io* "GGR ok 54 ~%") x)'
        probs = lispstyle.trust_problems(spoof)
        self.assertTrue(any("*terminal-io*" in p for p in probs), probs)
        for stream in ("*debug-io*", "*query-io*", "*standard-input*"):
            probs = lispstyle.trust_problems("(defun f (x) (print x %s))" % stream)
            self.assertTrue(any(stream in p for p in probs), (stream, probs))
        # Inside a string literal it is plain data, not a stream reference.
        benign = '(defun f (x) (declare (ignore x)) "*terminal-io*")'
        self.assertEqual(lispstyle.trust_problems(benign), [])


class SExprDifferentialSecurityTests(unittest.TestCase):
    def test_rejects_cl_escaped_symbols_and_reader_macros(self):
        bypasses = [
            '(|OPEN| "/etc/passwd")',
            r'(\O\P\E\N "/etc/passwd")',
            '(foo|bar| 1)',
            '(#.(+ 1 2))',
            '(#|hidden|# + 1 2)',
            '(#+sbcl (open "x") 1)',
            '(#-sbcl 1 (open "x"))',
            '(#1=(a . #1#))',
        ]
        for bad in bypasses:
            with self.assertRaises(s_expr.SExprSyntaxError, msg=bad):
                s_expr.parse(bad)

    def test_preserves_valid_char_literals_and_strings(self):
        parsed = s_expr.parse(r'(list #\Space #\\ #\| #\" "a|b\\c")')
        self.assertEqual(parsed[0], "list")
        self.assertEqual(parsed[1], r"#\Space")
        self.assertEqual(parsed[2], r"#\\")
        self.assertEqual(parsed[3], r"#\|")
        self.assertEqual(parsed[4], r"#\"")
        self.assertEqual(str(parsed[5]), r"a|b\c")


class PoolHardeningTests(unittest.TestCase):
    def test_scrub_env_uses_allowlist(self):
        env = {
            "PATH": "p",
            "GRAYGOO_SBCL": "s",
            "CEREBRAS_API_KEY": "k1",
            "AWS_SECRET_ACCESS_KEY": "k2",
            "OPENAI_API_KEY": "k3",
        }
        cleaned = pool._scrub_env(env)
        self.assertEqual(cleaned, {"PATH": "p", "GRAYGOO_SBCL": "s"})

    def test_sandbox_prelude_fails_closed_when_module_missing(self):
        with mock.patch.object(pool, "_sandbox", None):
            with self.assertRaises(pool.WorkerSpawnError):
                pool._sandbox_prelude(True, None)
            self.assertEqual(pool._sandbox_prelude(False, None), "")

    def test_worker_script_reads_all_before_compile_and_binds_terminal_io(self):
        self.assertIn("(funcall (compile nil `(lambda () ,form)))", pool._WORKER_SCRIPT)
        self.assertIn("(*terminal-io* captured)", pool._WORKER_SCRIPT)
        self.assertIn("(*query-io* captured)", pool._WORKER_SCRIPT)

    def test_expired_checks_generation_mismatch(self):
        dummy = pool.Pool(size=1, generation="gen-new", oneshot_fallback=False)
        stale_worker = mock.Mock(generation="gen-old", jobs_completed=1, age_s=1.0)
        fresh_worker = mock.Mock(generation="gen-new", jobs_completed=1, age_s=1.0)
        self.assertTrue(dummy._expired(stale_worker))
        self.assertFalse(dummy._expired(fresh_worker))


class PromotionHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.versions = os.path.join(self.tmp.name, "versions")
        self.ledger = events.EventLedger(os.path.join(self.tmp.name, "events.db"))

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def _green_evidence(self, **overrides):
        corpus = json.loads(
            (ROOT / "evaluator" / "hidden_cases.json").read_text(encoding="utf-8")
        )
        outputs = {}
        for case in corpus:
            for idx, chk in enumerate(case["checks"]):
                outputs["%s:%d" % (case["id"], idx)] = chk["expected"]
        ev = {
            "capability_id": "cap-demo",
            "source_generation": "gen-1",
            "risk_level": "R0",
            "gates_passed": list(risk.GATES["R0"]),
            "outputs": outputs,
        }
        ev.update(overrides)
        return ev

    def test_rejects_weakened_caller_thresholds(self):
        res = promotion.evaluate_promotion(
            "cand-weak",
            self._green_evidence(
                outputs={"HID-A-01:0": "wrong"},
                thresholds={"min_case_pass_rate": 0.0, "min_check_pass_rate": 0.0},
            ),
            generation="gen-1",
            ledger=self.ledger,
            versions_dir=self.versions,
        )
        self.assertEqual(res["decision"], promotion.DECISION_REJECT)
        self.assertTrue(any("below promotion policy floor" in r for r in res["reasons"]))

    def test_rollback_advances_epoch_monotonically(self):
        r1 = promotion.evaluate_promotion(
            "c1", self._green_evidence(version=1),
            generation="gen-1", ledger=self.ledger, versions_dir=self.versions)
        r2 = promotion.evaluate_promotion(
            "c2", self._green_evidence(version=2),
            generation="gen-1", ledger=self.ledger, versions_dir=self.versions)
        self.assertEqual((r1["epoch"], r2["epoch"]), (1, 2))
        rb = promotion.set_current_version("cap-demo", 1, versions_dir=self.versions)
        self.assertEqual(rb["epoch"], 3)
        self.assertEqual(promotion.get_current_epoch(self.versions), 3)


class QualifyAndCacheBugfixTests(unittest.TestCase):
    def test_qualify_preserves_real_rows_with_and_without_interface_issues(self):
        tools = [
            {
                "name": "handle-request",
                "description": "Entry.",
                "definition": '(defun handle-request (method path params state now) (list :status 200 :body "ok" :state state))',
                "tests": [],
            },
            {
                "name": "list-items",
                "description": "Reads items.",
                "definition": '(defun list-items (state) (second (assoc "items" state :test #\'string=)))',
                "tests": [
                    {
                        "call": '(list-items \'(("items" ((1 "bread" 5)))))',
                        "expect": '((1 "bread" 5))',
                    }
                ],
            },
        ]
        state = '(("items" ((1 "milk"))))'
        q_clean = qualify.qualify(tools, state=state, iface=[])
        self.assertIsInstance(q_clean["real_rows"], dict)
        self.assertIn("items", q_clean["real_rows"])

        iface = [{"kind": "dead-route", "detail": "missing /nope"}]
        q_dirty = qualify.qualify(tools, state=state, iface=iface)
        self.assertIsInstance(q_dirty["real_rows"], dict)
        self.assertIn("items", q_dirty["real_rows"])
        # Must work cleanly with layout_faults (previously threw AttributeError on list).
        faults = qualify.layout_faults(tools, "list-items", q_dirty["real_rows"])
        self.assertTrue(any("items" in f for f in faults), faults)

    def test_tool_registry_caches_call_per_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = ag.ToolRegistry(Path(tmp) / "tools.json")
            # Mirrors _promote(): initial add carries prompts + call without prompt_calls.
            reg.add({
                "name": "square",
                "description": "Square a number.",
                "definition": "(defun square (n) (* n n))",
                "tests": [],
                "prompts": [ag.normalize_prompt("square 12")],
                "call": "(square 12)",
            })
            reg.note_use("square", "square 7", "(square 7)")
            c12 = reg.find_cached("square 12")
            c7 = reg.find_cached("square 7")
            self.assertIsNotNone(c12)
            self.assertIsNotNone(c7)
            self.assertEqual(c12["call"], "(square 12)")
            self.assertEqual(c7["call"], "(square 7)")

            reg.forget_prompt("square 12")
            self.assertIsNone(reg.find_cached("square 12"))
            self.assertEqual(reg.find_cached("square 7")["call"], "(square 7)")


class DashboardPutHandlerTests(unittest.TestCase):
    def test_handler_implements_do_put(self):
        self.assertTrue(callable(getattr(dash_server.Handler, "do_PUT", None)))


class ExecapsAndGeneralizationSharpeningTests(unittest.TestCase):
    def test_paraphrased_prompts_reuse_zero_llm_calls(self):
        reg = execaps.ExecRegistry()
        cases = [
            (
                {
                    "id": "PARA-CSV",
                    "category": "csv",
                    "prompt": "Decode the comma-separated spreadsheet into JSON records with header columns. Return a JSON array.",
                },
                "name,score\nalice,10\nbob,20",
                "cap-csv-parse",
            ),
            (
                {
                    "id": "PARA-DATE",
                    "category": "dates",
                    "prompt": "Standardize each calendar timestamp line to canonical YYYY-MM-DD order.",
                },
                "5 Oct 2026\n2026/10/06",
                "cap-date-iso",
            ),
            (
                {
                    "id": "PARA-NORM",
                    "category": "api",
                    "prompt": "Sanitize records: trim spaces and downcase email fields.",
                },
                '[{"name": " Ada ", "email": "ADA@EX.IO"}]',
                "cap-normalize",
            ),
        ]
        for task, sample, expected_cap in cases:
            matches = reg.find_for_task(task, sample)
            self.assertTrue(matches, task["id"])
            self.assertEqual(matches[0].id, expected_cap)

    def test_paraphrased_three_step_composition(self):
        reg = execaps.ExecRegistry()
        task = {
            "id": "PARA-CMP-3",
            "category": "api",
            "prompt": (
                "Gather all items across paged chunks, trim spaces and "
                "downcase email entries, then deduplicate identical records. "
                "Return a JSON array."
            ),
        }
        sample = (
            '{"items": [{"name": " Ada ", "email": "ADA@EX.IO"}]}\n'
            '{"items": [{"name": "Ada", "email": "ada@ex.io"}]}\n'
        )
        plan = reg.find_composition(task, sample)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.uses, ["cap-paginate", "cap-normalize", "cap-dedup"])
        out = json.loads(plan.execute(reg, sample, task))
        self.assertEqual(out, [{"name": "Ada", "email": "ada@ex.io"}])

    def test_synonym_matching_preserves_precision_on_adapt_trap(self):
        reg = execaps.ExecRegistry()
        # Key-based dedup trap (W-ADP-01 pattern): must NOT trigger whole-row cap-dedup.
        trap = {
            "id": "TRAP-KEY-DEDUP",
            "category": "api",
            "prompt": "Deduplicate the JSON array by email key, keeping the first record per email.",
        }
        sample = '[{"email": "a@x.io", "n": 1}, {"email": "a@x.io", "n": 2}]'
        self.assertEqual(reg.find_for_task(trap, sample), [])

    def test_adversarial_near_match_vetoes_still_block(self):
        reg = execaps.ExecRegistry()
        norm = reg.get("cap-normalize")
        norm.veto_words = frozenset({"uppercase"})
        trap = {
            "id": "TRAP-UPPER",
            "category": "api",
            "prompt": "Sanitize records: trim spaces and UPPERCASE email fields.",
        }
        self.assertEqual(
            reg.find_for_task(trap, '[{"email": "a@b.c"}]'),
            [],
        )

    def test_discover_sibling_pairs_finds_generalization_candidates(self):
        cap_a = execaps.ExecCapability(
            "lc-csv-empty", "parse csv empty as string", "csv",
            ("csv-text",), ("json-array",),
            execaps.fn_csv_parse, execaps.pre_csv_parse,
            ("parse", "csv", "header", "json", "array", "empty"),
            "A-EXP-05",
        )
        cap_b = execaps.ExecCapability(
            "lc-csv-null", "parse csv empty as null", "csv",
            ("csv-text",), ("json-array",),
            execaps.fn_csv_parse, execaps.pre_csv_parse,
            ("parse", "csv", "header", "json", "array", "null"),
            "A-EXP-08",
        )
        cap_other = execaps.ExecCapability(
            "lc-date", "convert dates to iso", "dates",
            ("date-text",), ("iso-date-text",),
            execaps.fn_date_iso, execaps.pre_date_iso,
            ("convert", "date", "iso", "format", "line", "order"),
            "A-EXP-01",
        )
        pairs = distill.discover_sibling_pairs([cap_a, cap_b, cap_other])
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual((pair["cap_a"], pair["cap_b"]), ("lc-csv-empty", "lc-csv-null"))
        self.assertIn("empty", pair["only_a"])
        self.assertIn("null", pair["only_b"])
        self.assertIn("null", pair["suggested_alt_triggers"])


class CodexClientTests(unittest.TestCase):
    def test_parse_jsonl_extracts_text_thread_and_usage(self):
        import codex_client
        sample = "\n".join([
            '{"type":"thread.started","thread_id":"th-123"}',
            '{"type":"turn.started"}',
            '{"type":"item.completed","item":{"id":"i0","type":"agent_message","text":"OK"}}',
            '{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":5,"reasoning_output_tokens":2}}',
        ])
        parsed = codex_client._parse_jsonl(sample)
        self.assertEqual(parsed["request_id"], "th-123")
        self.assertEqual(parsed["text"], "OK")
        self.assertEqual(parsed["input_tokens"], 100)
        self.assertEqual(parsed["output_tokens"], 5)
        self.assertEqual(parsed["reasoning_tokens"], 2)

    def test_agent_live_status_selects_codex_when_configured(self):
        import codex_client
        with mock.patch.dict(os.environ, {"GRAYGOO_PROVIDER": "codex"}), \
             mock.patch.object(codex_client, "available", return_value=(True, "/fake/codex")):
            st = ag.live_status()
        self.assertTrue(st["available"])
        self.assertEqual(st["provider"], "codex")
        self.assertEqual(st["exe"], "/fake/codex")


class LispRuntimeSourceInvariantTests(unittest.TestCase):
    def test_dispatch_uses_synchronized_tables_and_cow_snapshot(self):
        src = (ROOT / "src" / "kernel" / "dispatch.lisp").read_text(encoding="utf-8")
        self.assertIn(":synchronized t", src)
        self.assertIn("Copy-on-write snapshot replacement", src)

    def test_registry_locks_reads_and_handles_uninterned_symbols(self):
        src = (ROOT / "src" / "capability" / "registry.lisp").read_text(encoding="utf-8")
        self.assertIn("(defun find-capability-version (id version)\n  \"Return the record plist for ID at VERSION, or NIL when absent.\"\n  (with-registry-lock ()", src)
        self.assertIn("(if pkg (package-name pkg) nil)", src)
        self.assertIn("((null package-name) (make-symbol name))", src)

    def test_transfer_gate_enforces_deltas(self):
        src = (ROOT / "src" / "memory" / "transfer.lisp").read_text(encoding="utf-8")
        self.assertIn("transfer-evidence-success-delta", src)
        self.assertIn("transfer-evidence-token-delta", src)
        self.assertIn("(or (> s-delta 0) (< t-delta 0))", src)


if __name__ == "__main__":
    unittest.main()
