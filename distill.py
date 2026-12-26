"""Distill executable capabilities from exposure tasks (synthesis learning).

Pipeline per exposure task (session goal: no more hand-written
capabilities)::

    Qwen synthesis (solve/applies source + types + signature words)
    -> AST gate (pure-stdlib subset) + rehearsal (subprocess trial)
    -> verification (all exposure checks pass through execaps.compare)
    -> registration (ExecCapability built from source, saved to JSON)

then consolidation: behavioral set-cover over all exposure tasks plus
a cross-task harm check (claims-but-fails elsewhere quarantines).

The model writes exactly TWO functions plus two metadata comments::

    # TYPES: in=<type> out=<type>
    # SIG: <six lowercase words>
    def solve(text): ...
    def applies(text): ...

Trust boundary: untrusted model code NEVER runs in-process before
verification -- rehearsal executes it in a subprocess with a timeout.
Only gated + verified code loads into the driver registry (via
:func:`load_learned`, which re-gates on load).

CLI (live; costs tokens)::

    uv run python distill.py --tasks benchmarks/family-w --split exposure
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import execaps  # noqa: E402
import ossandbox  # noqa: E402

ALLOWED_IMPORTS = frozenset({"json", "re", "csv", "io", "math"})
_ALLOWED_IO_NAMES = frozenset({"StringIO"})

_FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "open", "compile", "__import__", "globals",
    "locals", "vars", "dir", "input", "breakpoint", "exit", "quit",
    "help", "memoryview", "bytearray", "getattr", "setattr", "delattr",
})

# File-I/O attributes on stdlib modules (notably ``io.open`` / ``io.FileIO``)
# that would escape the pure-transform boundary if accessed via ``import io``.
_FORBIDDEN_ATTRS = frozenset({
    "open", "open_code", "FileIO", "BufferedReader", "BufferedWriter",
    "BufferedRandom", "BufferedRWPair", "TextIOWrapper", "RawIOBase",
    "BufferedIOBase", "IOBase", "TextIOBase",
})

# Only ``StringIO`` is exposed when candidate code imports ``io``.
_SAFE_IO = types.SimpleNamespace(StringIO=io.StringIO)

# Allowlisted environment variables for Python rehearsal children (no API keys
# or host credentials are ever inherited).
_REHEARSAL_ENV_ALLOWLIST = (
    "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP",
    "PYTHONIOENCODING", "PYTHONUTF8", "HOME", "LANG", "LC_ALL",
)

_REHEARSAL_TIMEOUT_S = 20

# Builtins available to learned code (both rehearsal and load): pure
# data handling only -- no open/eval/import machinery beyond the
# allowlisted-module importer.
_SAFE_BUILTINS = {
    "len": len, "str": str, "int": int, "float": float, "bool": bool,
    "list": list, "dict": dict, "set": set, "tuple": tuple,
    "range": range, "enumerate": enumerate, "zip": zip,
    "sorted": sorted, "sum": sum, "min": min, "max": max, "abs": abs,
    "all": all, "any": any, "isinstance": isinstance, "type": type,
    "repr": repr, "round": round, "iter": iter, "next": next,
    "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError,
    "AttributeError": AttributeError, "StopIteration": StopIteration,
    "Exception": Exception,
}


class DistillError(Exception):
    """Any synthesis/gate/rehearsal/verification failure."""


def type_vocabulary():
    """Shared type vocabulary (from seeds + glue specs)."""
    vocab = set()
    for cap in execaps.seed_capabilities():
        vocab.update(cap.descriptor.input_types)
        vocab.update(cap.descriptor.output_types)
    for _name, (glue_in, glue_out, _fn) in execaps.GLUE_SPECS.items():
        vocab.update(glue_in)
        vocab.update(glue_out)
    return frozenset(vocab)


def gate_source(src, *, what="candidate"):
    """Reject model source outside the pure-transform subset.

    Allows: two required functions (``applies`` one arg; ``solve``
    one arg, or two when the second is a mode flag with a string
    default) plus ``_``-prefixed helpers, stdlib imports from
    :data:`ALLOWED_IMPORTS`, and ordinary data-flow statements.
    Rejects: classes, async, globals, dunder/private attribute
    access, dangerous builtins, star imports, and anything that
    fails to parse. Raises :class:`DistillError` on violation.
    """
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        raise DistillError("%s does not parse: %s" % (what, exc))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    raise DistillError(
                        "%s imports forbidden module %r" % (what,
                                                             alias.name))
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in ALLOWED_IMPORTS:
                raise DistillError(
                    "%s imports forbidden module %r" % (what,
                                                         node.module))
            if any(a.name == "*" for a in node.names):
                raise DistillError("%s uses star import" % what)
            if root == "io":
                for alias in node.names:
                    if alias.name not in _ALLOWED_IO_NAMES:
                        raise DistillError(
                            "%s imports forbidden io symbol %r" % (
                                what, alias.name))
        elif isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef,
                               ast.AsyncFor, ast.AsyncWith,
                               ast.Global, ast.Nonlocal)):
            raise DistillError("%s uses forbidden %s" % (
                what, type(node).__name__))
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES or (
                    node.id.startswith("__") and node.id.endswith("__")):
                raise DistillError("%s uses forbidden name %r" % (
                    what, node.id))
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in _FORBIDDEN_ATTRS:
                raise DistillError("%s touches forbidden attribute %r" % (
                    what, node.attr))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in _FORBIDDEN_NAMES:
                raise DistillError("%s calls forbidden %r" % (
                    what, func.id))
    top = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    names = {fn.name for fn in top}
    if "solve" not in names or "applies" not in names:
        raise DistillError(
            "%s must define solve(text) and applies(text)" % what)
    for fn in top:
        if fn.name == "applies":
            args = fn.args
            if len(args.args) != 1 or args.vararg or args.kwarg:
                raise DistillError(
                    "%s.applies must take exactly one arg" % what)
        elif fn.name == "solve":
            args = fn.args
            names_ = [a.arg for a in args.args]
            if args.vararg or args.kwarg or len(names_) > 2:
                raise DistillError(
                    "%s.solve takes (text[, mode]) only" % what)
            if len(names_) == 2 and (
                    len(args.defaults) != 1
                    or not isinstance(args.defaults[0], ast.Constant)
                    or not isinstance(args.defaults[0].value, str)):
                raise DistillError(
                    "%s.solve mode arg needs a string default" % what)
        elif not fn.name.startswith("_"):
            raise DistillError(
                "%s helper %r must be _-prefixed" % (what, fn.name))


_HARNESS_SRC = r'''
import csv as _csv
import io as _real_io
import json
import math as _math
import re as _re
import sys
import types as _types

_SAFE_IO = _types.SimpleNamespace(StringIO=_real_io.StringIO)
_ALLOWED = {
    "json": json, "re": _re, "csv": _csv, "math": _math, "io": _SAFE_IO,
}

_SAFE = {
    "len": len, "str": str, "int": int, "float": float, "bool": bool,
    "list": list, "dict": dict, "set": set, "tuple": tuple,
    "range": range, "enumerate": enumerate, "zip": zip,
    "sorted": sorted, "sum": sum, "min": min, "max": max, "abs": abs,
    "all": all, "any": any, "isinstance": isinstance, "type": type,
    "repr": repr, "round": round, "iter": iter, "next": next,
    "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError,
    "AttributeError": AttributeError, "StopIteration": StopIteration,
    "Exception": Exception,
}


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".")[0]
    if root not in _ALLOWED:
        raise ImportError("forbidden import %r" % (name,))
    if root == "io" and fromlist:
        for item in fromlist:
            if item != "StringIO":
                raise ImportError("forbidden io import %r" % (item,))
    return _ALLOWED[root]


_SAFE["__import__"] = _safe_import


def main():
    payload = json.load(sys.stdin)
    namespace = {"__builtins__": dict(_SAFE)}
    namespace.update(_ALLOWED)
    # Candidate print() must not corrupt the JSON protocol.
    buf = _real_io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        exec(compile(payload["code"], "<candidate>", "exec"), namespace)
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        sys.stdout = old
        json.dump({"ok": False, "error": "exec: %r" % (exc,)},
                  sys.stdout)
        return
    finally:
        sys.stdout = old
    try:
        solve = namespace["solve"]
        applies = namespace["applies"]
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        json.dump({"ok": False, "error": "shape: %r" % (exc,)},
                  sys.stdout)
        return
    outputs = []
    flags = []
    errors = {}
    for i, text in enumerate(payload["inputs"]):
        try:
            flag = bool(applies(text))
        except Exception as exc:  # noqa: BLE001 - per-index report
            errors[i] = "applies: %r" % (exc,)
            flags.append(False)
            outputs.append(None)
            continue
        flags.append(flag)
        if not flag:
            outputs.append(None)
            continue
        try:
            outputs.append(solve(text))
        except Exception as exc:  # noqa: BLE001 - per-index report
            errors[i] = "solve: %r" % (exc,)
            outputs.append(None)
    json.dump({"ok": True, "outputs": outputs, "applies": flags,
               "errors": errors},
              sys.stdout)


main()
'''


def _rehearsal_env(env=None):
    """Minimal allowlisted environment for Python rehearsal children."""
    source = os.environ if env is None else env
    cleaned = {}
    for key in _REHEARSAL_ENV_ALLOWLIST:
        val = source.get(key)
        if val is not None:
            cleaned[key] = val
    cleaned.setdefault("PYTHONIOENCODING", "utf-8")
    return cleaned


def rehearse(code, inputs, timeout=_REHEARSAL_TIMEOUT_S):
    """Trial model code in an isolated, OS-sandboxed subprocess.

    Returns ``(outputs, flags, errors)`` where ``outputs[i]`` is the
    solve() result (None when applies() is False) and ``errors`` maps
    int index -> message for per-index crashes. Raises :class:`DistillError`
    only on timeout, sandbox refusal, protocol breach, or whole-batch
    failure. Inputs must be strings.
    """
    payload = json.dumps({"code": code, "inputs": list(inputs)}).encode("utf-8")
    try:
        proc = ossandbox.popen(
            [sys.executable, "-I", "-c", _HARNESS_SRC],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=_rehearsal_env())
    except ossandbox.SandboxError as exc:
        raise DistillError("rehearsal sandbox refused: %s" % exc) from exc
    except OSError as exc:
        raise DistillError("rehearsal spawn failed: %s" % exc) from exc
    try:
        try:
            stdout_b, stderr_b = proc.communicate(
                input=payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            raise DistillError(
                "rehearsal timed out after %ss (infinite loop?)" %
                timeout)
        returncode = proc.returncode
    finally:
        ossandbox.release(proc)
    stdout = (stdout_b or b"").decode("utf-8", errors="replace")
    stderr = (stderr_b or b"").decode("utf-8", errors="replace")
    if returncode != 0:
        raise DistillError("rehearsal harness failed: %s" %
                           (stderr or stdout)[-500:])
    try:
        result = json.loads(stdout)
    except ValueError:
        raise DistillError("rehearsal protocol breach: %r" %
                           stdout[-300:])
    if not result.get("ok"):
        raise DistillError("rehearsal error: %s" %
                           result.get("error", "?"))
    errors = {int(k): v for k, v in
              result.get("errors", {}).items()}
    return result["outputs"], result["applies"], errors


_SYNTH_SYSTEM = (
    "You distill reusable text-processing capabilities from task "
    "examples. Output exactly one ```python block and nothing else."
)

_SYNTH_TEMPLATE = """\
Task {task_id}: {prompt}

Examples (input -> expected output, {compare} comparison):
{examples}

Allowed input/output types (pick exactly one each): {types}

Write a GENERAL solution as two pure functions plus two metadata comments:

# TYPES: in=<input-type> out=<output-type>
# SIG: <six distinct lowercase words describing this procedure>
def solve(text):
    \"\"\"Transform one check input into the expected output string.\"\"\"
    ...
def applies(text):
    \"\"\"True ONLY for inputs this procedure genuinely handles.\"\"\"
    ...

Rules:
- Solve the GENERAL procedure shown by the task, not these examples.
- Allowed imports: json, re, csv, io, math. No I/O, no network, no
  classes, no globals, no dunder access, no print(). Extra helpers
  must be _-prefixed. Both functions take exactly one string arg.
  Available builtins: len str int float bool list dict set tuple
  range enumerate zip sorted sum min max abs all any isinstance type
  repr round iter next plus ValueError/TypeError/KeyError.
- applies() must return False for inputs outside the procedure
  (wrong shape, unparsable, unsupported variants) AND for inputs that
  do not need the procedure at all (no duplicates for a dedup, every
  value already clean for a normalizer, no cursor pages for a pager).
  Firing where a DIFFERENT procedure is needed is the worst failure:
  when in doubt, abstain. applies() must never raise -- guard all
  parsing with try/except and return False.
- SIG words must be distinct lowercase alphanumerics (2+ chars) naming
  the procedure steps (nouns/verbs from the task, not "input/output").
- TYPES must come from the allowed list above.
- csv.writer defaults to \r\n line endings: pass lineterminator="\n"
  when the expected output uses plain newlines.
{feedback}\
"""

_CODE_FENCE = re.compile(r"```python\s*(.*?)```", re.DOTALL)
_TYPES_LINE = re.compile(r"^#\s*TYPES:\s*in=([a-z0-9-]+)\s+out=([a-z0-9-]+)",
                         re.MULTILINE)
_SIG_LINE = re.compile(r"^#\s*SIG:\s*([A-Za-z0-9 ]+)", re.MULTILINE)
_SIG_WORD = re.compile(r"^[a-z0-9]{2,}$")
_PARAMS_LINE = re.compile(
    r"^#\s*PARAMS:\s*([a-z_][a-z0-9_]*)\s+default=([a-z0-9]+)"
    r"\s+alt=([a-z0-9]+)",
    re.MULTILINE)


def parse_candidate(text, vocab):
    """Split model output into (in_type, out_type, sig, code).

    Raises :class:`DistillError` on missing fences, malformed
    metadata, unknown types, or bad signature words.
    """
    match = _CODE_FENCE.search(text)
    code = match.group(1) if match else text
    if "def solve" not in code or "def applies" not in code:
        raise DistillError("no ```python block with solve/applies")
    types = _TYPES_LINE.search(code)
    if not types:
        raise DistillError("missing '# TYPES: in=<t> out=<t>' line")
    in_type, out_type = types.group(1), types.group(2)
    if in_type not in vocab or out_type not in vocab:
        raise DistillError("types %r/%r outside vocabulary" % (
            in_type, out_type))
    sig = _SIG_LINE.search(code)
    if not sig:
        raise DistillError("missing '# SIG: <six words>' line")
    raw = sig.group(1)
    words = tuple(raw.lower().split())
    if (len(words) != 6 or len(set(words)) != 6
            or not all(_SIG_WORD.match(w) for w in words)):
        if len(words) != 6:
            hint = ("you wrote %d words; %s" % (
                len(words),
                "delete %d word%s" % (len(words) - 6,
                                      "" if len(words) == 7 else "s")
                if len(words) > 6
                else "add %d more word%s" % (6 - len(words),
                                             "" if len(words) == 5
                                             else "s")))
        elif len(set(words)) != 6:
            hint = "words must be distinct (no repeats)"
        else:
            hint = ("every word must match [a-z0-9]{2,} "
                    "(no hyphens/capitals/single letters)")
        raise DistillError(
            "SIG must be exactly six distinct words, got %r: %s "
            "(e.g. 'paginate pages cursor items collect next')" % (
                raw, hint))
    return in_type, out_type, words, code


def _examples_block(task, max_chars=600):
    lines = []
    for check in task.get("checks", []):
        lines.append("IN: %s" % check["input"][:max_chars])
        lines.append("OUT: %s" % check["expected"][:max_chars])
    return "\n".join(lines)


def failure_feedback(task, failures):
    """Repair-loop feedback from verification failures."""
    lines = ["\nYour previous attempt FAILED. Fix it:"]
    for index, kind, detail in failures:
        lines.append("- check %d: %s: %s" % (index, kind, detail))
    lines.append("Return the full corrected ```python block.")
    return "\n".join(lines)


def bind_source(code, mode):
    """Wrap 2-arg solve() fixating one mode (verification only).

    Appends alias lines rebinding ``solve`` to a one-arg closure so
    the unchanged rehearsal harness can trial each (task, mode)
    pair. The wrapped text is NEVER persisted or re-gated: only
    the original gated source ships.
    """
    return (code + "\n_solve_bound = solve\n"
            "solve = lambda t: _solve_bound(t, %r)\n" % (mode,))


def sig_prompt_overlap(sig, task):
    """Fraction of SIG words present in the task prompt (runtime gate).

    Delegates to :func:`execaps.sig_overlap` so the synthesis gate
    scores exactly what the runtime retrieval gates score
    (inflection-tolerant stem matching).
    """
    words = set(re.findall(r"[a-z0-9]+",
                           str(task.get("prompt", "")).lower()))
    return execaps.sig_overlap(tuple(sig), words)


def synthesize_one(task, generate, vocab=None, max_attempts=3,
                   negatives=None):
    """Synthesize + verify one capability for an exposure task.

    ``generate(prompt)`` returns ``(text, usage_dict)``. ``negatives``
    is a list of OTHER exposure task dicts: firing (full runtime
    gate: category + prompt overlap + applies) on a negative check
    but solving it wrong is an over-application failure (teaches
    safe abstention). Retries with failure feedback up to
    ``max_attempts``. Returns ``(candidate_dict, attempts,
    usage_list)``; raises :class:`DistillError` when all attempts fail.
    """
    vocab = vocab or type_vocabulary()
    feedback = ""
    usage_all = []
    last_error = "no attempt"
    # Escalating temperature breaks deterministic failure loops: the
    # same prompt + same temperature reproduces the same bad SIG.
    temps = (0.2, 0.5, 0.7, 0.9)
    for _attempt in range(max_attempts):
        prompt = _SYNTH_TEMPLATE.format(
            task_id=task.get("id", "?"),
            prompt=task.get("prompt", ""),
            compare=task["checks"][0]["compare"],
            examples=_examples_block(task),
            types=", ".join(sorted(vocab)),
            feedback=feedback)
        temperature = temps[min(_attempt, len(temps) - 1)]
        text, usage = generate(prompt, temperature=temperature)
        usage_all.append(usage)
        try:
            in_type, out_type, sig, code = parse_candidate(text, vocab)
            gate_source(code, what=task["id"])
            overlap = sig_prompt_overlap(sig, task)
            if overlap < 0.5:
                words = set(re.findall(
                    r"[a-z0-9]+", str(task.get("prompt", "")).lower()))
                hits = execaps.sig_word_hits(sig, words)
                missing = sorted(w for w in sig if hits[w] is None)
                raise DistillError(
                    "SIG prompt overlap %.2f < 0.50: replace %s with "
                    "words copied from the task prompt (at least 3 of "
                    "6 must appear there; the runtime fires only "
                    "above this bar)" % (overlap, missing))

            def _gate(neg_task, _check, flag, _sig=sig,
                      _cat=task.get("category")):
                return bool(
                    flag and neg_task.get("category") == _cat
                    and sig_prompt_overlap(_sig, neg_task) >= 0.5)

            failures = verify_code(code, task, negatives=negatives,
                                   gate=_gate if negatives else None)
            if failures:
                feedback = failure_feedback(task, failures)
                last_error = "; ".join(
                    "%s %s" % (k, d) for _, k, d in failures)
                continue
            return ({"task_id": task["id"], "in_type": in_type,
                     "out_type": out_type, "sig": list(sig),
                     "code": code},
                    _attempt + 1, usage_all)
        except DistillError as exc:
            feedback = ("\nYour previous attempt FAILED: %s\nReturn the "
                        "full corrected ```python block." % exc)
            last_error = str(exc)
    raise DistillError("%s: %d attempts failed (%s)" % (
        task["id"], max_attempts, last_error))


_MERGE_TEMPLATE = """\
Two sibling tasks share one procedure but differ in one semantic flag:

Task {task_a_id} ({value_a}): {prompt_a}

Examples ({value_a}, {compare_a} comparison):
{examples_a}

Task {task_b_id} ({value_b}): {prompt_b}

Examples ({value_b}, {compare_b} comparison):
{examples_b}

Write ONE parameterized solution as two pure functions plus three
metadata comments:

# TYPES: in={in_type} out={out_type}
# SIG: <six distinct lowercase words shared by BOTH prompts>
# PARAMS: {param} default={default} alt={alt}
def solve(text, {param}="{default}"):
    \"\"\"Transform one check input; {param} selects the sibling.\"\"\"
    ...
def applies(text):
    \"\"\"True ONLY for inputs this procedure genuinely handles.\"\"\"
    ...

Rules:
- ONE procedure with a flag: solve(text, "{value_a}") must reproduce
  task {task_a_id} exactly; solve(text, "{value_b}") must reproduce
  task {task_b_id} exactly. Never blend the two behaviors.
- Allowed imports: json, re, csv, io, math. No I/O, no network, no
  classes, no globals, no dunder access, no print(). Extra helpers
  must be _-prefixed. applies() takes exactly one string arg and
  must never raise. solve() takes exactly (text, {param}) with the
  string default shown above.
- applies() must return False for inputs outside the procedure
  (wrong shape, unparsable, unsupported variants) AND for inputs
  that do not need the procedure at all. When in doubt, abstain.
- SIG words must be distinct lowercase alphanumerics (2+ chars) and
  overlap BOTH task prompts (at least 3 of 6 in each).
- TYPES and PARAMS lines must match this prompt exactly.
{feedback}\
"""


def parse_merge_candidate(text, spec):
    """Split merge output into (sig, code); validate against ``spec``.

    ``spec`` is ``{"name", "default", "alt", "in_type",
    "out_type"}``: the model's TYPES/PARAMS lines and solve()
    signature must match it exactly. Raises :class:`DistillError`.
    """
    match = _CODE_FENCE.search(text)
    code = match.group(1) if match else text
    if "def solve" not in code or "def applies" not in code:
        raise DistillError("no ```python block with solve/applies")
    types = _TYPES_LINE.search(code)
    if not types:
        raise DistillError("missing '# TYPES: in=<t> out=<t>' line")
    if ((types.group(1), types.group(2))
            != (spec["in_type"], spec["out_type"])):
        raise DistillError("TYPES %r/%r must be %r/%r" % (
            types.group(1), types.group(2),
            spec["in_type"], spec["out_type"]))
    params = _PARAMS_LINE.search(code)
    if not params:
        raise DistillError("missing '# PARAMS: <name> default=<d> "
                           "alt=<a>' line")
    if ((params.group(1), params.group(2), params.group(3))
            != (spec["name"], spec["default"], spec["alt"])):
        raise DistillError("PARAMS must be '%s default=%s alt=%s'" % (
            spec["name"], spec["default"], spec["alt"]))
    tree = ast.parse(code)
    sig = _SIG_LINE.search(code)
    if not sig:
        raise DistillError("missing '# SIG: <six words>' line")
    words = tuple(sig.group(1).lower().split())
    if (len(words) != 6 or len(set(words)) != 6
            or not all(_SIG_WORD.match(w) for w in words)):
        raise DistillError("SIG must be exactly six distinct words, "
                           "got %r" % (sig.group(1),))
    for node in ast.walk(tree):
        if (isinstance(node, ast.FunctionDef)
                and node.name == "solve"):
            got = [a.arg for a in node.args.args]
            if got != ["text", spec["name"]]:
                raise DistillError(
                    "solve() must be (text, %s)" % spec["name"])
    return words, code


def generalize_pair(cap_a, cap_b, task_a, task_b, spec, generate,
                    vocab=None, max_attempts=4):
    """Collapse two sibling capabilities into one parameterized cap.

    ``spec`` is ``{"name", "default", "alt", "values":
    {task_id: value}}``: the caller names the semantic flag (e.g.
    empty-handling) and each sibling's value; Qwen writes the unified
    procedure and distill verifies each (task, mode) pair through
    rehearsal plus the repair loop. Triggers binding the alt value
    are mined deterministically (words in the alt prompt absent from
    the default prompt). Returns ``(cap, attempts, usage)``; raises
    :class:`DistillError` when siblingship fails or all attempts do.
    """
    if task_a.get("category") != task_b.get("category"):
        raise DistillError("merge needs one category, got %r/%r" % (
            task_a.get("category"), task_b.get("category")))
    types_a = (cap_a.descriptor.input_types,
               cap_a.descriptor.output_types)
    types_b = (cap_b.descriptor.input_types,
               cap_b.descriptor.output_types)
    if types_a != types_b:
        raise DistillError("merge needs matching types, got %r/%r" % (
            types_a, types_b))
    full_spec = dict(spec, in_type=types_a[0][0],
                     out_type=types_a[1][0])
    values = spec["values"]
    tasks = {task_a["id"]: task_a, task_b["id"]: task_b}
    feedback = ""
    usage_all = []
    last_error = "no attempt"
    temps = (0.2, 0.5, 0.7, 0.9)
    pair_id = "%s+%s" % (task_a["id"], task_b["id"])
    for _attempt in range(max_attempts):
        prompt = _MERGE_TEMPLATE.format(
            task_a_id=task_a["id"], value_a=values[task_a["id"]],
            prompt_a=task_a.get("prompt", ""),
            compare_a=task_a["checks"][0]["compare"],
            examples_a=_examples_block(task_a),
            task_b_id=task_b["id"], value_b=values[task_b["id"]],
            prompt_b=task_b.get("prompt", ""),
            compare_b=task_b["checks"][0]["compare"],
            examples_b=_examples_block(task_b),
            in_type=full_spec["in_type"], out_type=full_spec["out_type"],
            param=spec["name"], default=spec["default"],
            alt=spec["alt"], feedback=feedback)
        temperature = temps[min(_attempt, len(temps) - 1)]
        text, usage = generate(prompt, temperature=temperature)
        usage_all.append(usage)
        try:
            sig, code = parse_merge_candidate(text, full_spec)
            gate_source(code, what=pair_id)
            for task in (task_a, task_b):
                overlap = sig_prompt_overlap(sig, task)
                if overlap < 0.5:
                    raise DistillError(
                        "SIG overlap %.2f < 0.50 on %s: at least 3 "
                        "of 6 words must appear in EACH sibling "
                        "prompt" % (overlap, task["id"]))
            failures = []
            for task_id, task in tasks.items():
                mode = values[task_id]
                for index, kind, detail in verify_code(
                        code, task, mode=mode):
                    failures.append((task_id, index, kind, detail))
            if failures:
                feedback = ("\nYour previous attempt FAILED. Fix it:"
                            + "".join(
                                "\n- %s check %d: %s: %s" % item
                                for item in failures)
                            + "\nReturn the full corrected "
                              "```python block.")
                last_error = "; ".join(
                    "%s %s %s" % item[:3] for item in failures)
                continue
            cap = _merged_capability(
                pair_id, code, sig, full_spec, tasks, values,
                task_a, task_b, cap_a, cap_b)
            return cap, _attempt + 1, usage_all
        except DistillError as exc:
            feedback = ("\nYour previous attempt FAILED: %s\nReturn the "
                        "full corrected ```python block." % exc)
            last_error = str(exc)
    raise DistillError("%s: %d attempts failed (%s)" % (
        pair_id, max_attempts, last_error))


def _merged_capability(pair_id, code, sig, spec, tasks, values,
                       task_a, task_b, cap_a, cap_b):
    """Build the merged cap; mine triggers; prove the collapse."""
    solve, applies = _exec_trusted(code, pair_id)
    alt_task = next(t for tid, t in tasks.items()
                    if values[tid] == spec["alt"])
    default_task = next(t for tid, t in tasks.items()
                        if values[tid] == spec["default"])
    slug = "%s-%s" % (learned_cap_id(task_a["id"])[3:],
                      learned_cap_id(task_b["id"])[3:])
    cap = execaps.ExecCapability(
        "lc-abs-" + slug,
        "generalized from %s + %s" % (task_a["id"], task_b["id"]),
        task_a.get("category"),
        (spec["in_type"],), (spec["out_type"],),
        solve, applies, sig, pair_id,
        params={"name": spec["name"], "default": spec["default"],
                "alt": spec["alt"], "alt_triggers": []})
    cap.learned_source = code
    triggers = mine_vetoes(cap, alt_task, [default_task])
    if not triggers:
        raise DistillError(
            "%s: alt prompt has no discriminative triggers" % pair_id)
    cap.params["alt_triggers"] = sorted(triggers)
    for task_id, task in tasks.items():
        covered, harmed = coverage_and_harm(cap, [task])
        if task_id not in covered or harmed:
            raise DistillError(
                "%s: merged cap fails %s (covered=%s harmed=%s)" % (
                    pair_id, task_id, sorted(covered),
                    sorted(harmed)))
    cap.absorbed = sorted({cap_a.id, cap_b.id})
    return cap


def verify_code(code, task, negatives=None, gate=None, mode=None):
    """Verify gated code against a task; return failure list.

    Each failure is ``(check_index, kind, detail)``. Empty list means
    verified: ``applies`` true on every check input and ``solve``
    matching every expected output through :func:`execaps.compare`.
    ``negatives`` (full task dicts from other tasks) add
    over-application failures: firing on a foreign check but solving
    it wrong means the precondition is too lax. Firing and solving
    correctly is bonus coverage, not a failure. ``gate(task, check,
    flag)`` decides firing; default is the raw flag. Callers pass
    the full runtime gate (category + prompt + flag) so same-shape
    siblings that the prompt gate disambiguates do not count.
    ``mode`` fixates a parameterized solve() to one value (sibling
    merges verify each (task, mode) pair separately); None trials
    the code as written.
    """
    trial_code = bind_source(code, mode) if mode is not None else code
    inputs = [c["input"] for c in task.get("checks", [])]
    try:
        outputs, flags, errors = rehearse(trial_code, inputs)
    except DistillError as exc:
        return [(0, "rehearsal", str(exc))]
    failures = []
    for j, check in enumerate(task.get("checks", [])):
        if j in errors:
            failures.append((j, "raised", errors[j][:200]))
            continue
        if not flags[j]:
            failures.append((j, "abstains",
                             "applies() False on a task input"))
            continue
        if not isinstance(outputs[j], str):
            failures.append((j, "type",
                             "solve() returned non-string"))
            continue
        if not execaps.compare(check["expected"], outputs[j],
                               check["compare"]):
            failures.append((j, "mismatch",
                             "expected %r got %r" % (
                                 check["expected"][:120],
                                 outputs[j][:120])))
    if failures or not negatives:
        return failures
    neg_inputs = []
    neg_meta = []
    for neg_task in negatives:
        for j, check in enumerate(neg_task.get("checks", [])):
            neg_inputs.append(check["input"])
            neg_meta.append((neg_task, j, check))
    if not neg_inputs:
        return failures
    try:
        neg_outputs, neg_flags, neg_errors = rehearse(
            trial_code, neg_inputs)
    except DistillError as exc:
        return [(0, "rehearsal-negatives", str(exc))]
    for i, (flag, out, (neg_task, j, check)) in enumerate(zip(
            neg_flags, neg_outputs, neg_meta)):
        fires = flag if gate is None else gate(neg_task, check, flag)
        if not fires:
            continue
        task_id = neg_task["id"]
        if i in neg_errors:
            failures.append((j, "over-applies",
                             "fires on %s check %d but crashes: %s; "
                             "tighten applies()" % (
                                 task_id, j, neg_errors[i][:120])))
        elif not isinstance(out, str) or not execaps.compare(
                check["expected"], out, check["compare"]):
            failures.append((j, "over-applies",
                             "fires on %s check %d but solves it "
                             "wrongly; tighten applies()" % (task_id, j)))
    return failures


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".")[0]
    if root not in ALLOWED_IMPORTS:
        raise ImportError("forbidden import %r" % (name,))
    if root == "io":
        if fromlist:
            for item in fromlist:
                if item not in _ALLOWED_IO_NAMES:
                    raise ImportError("forbidden io import %r" % (item,))
        return _SAFE_IO
    return __import__(name, globals, locals, fromlist, level)


def _exec_trusted(code, what):
    """Exec gated code in a restricted namespace; return (solve, applies).

    Only for code that passed :func:`gate_source` AND verification.
    Untrusted candidates always go through :func:`rehearse` first.
    """
    gate_source(code, what=what)
    builtins = dict(_SAFE_BUILTINS)
    builtins["__import__"] = _safe_import
    namespace = {"__builtins__": builtins}
    exec(compile(code, "<%s>" % what, "exec"), namespace)  # noqa: S102
    return namespace["solve"], namespace["applies"]


def learned_cap_id(source_task_id):
    """Deterministic learned id, e.g. W-EXP-01 -> lc-w-exp-01."""
    slug = re.sub(r"[^a-z0-9]+", "-", source_task_id.lower()).strip("-")
    return "lc-" + slug


def to_exec_capability(candidate, task):
    """Build an ExecCapability from a verified candidate + source task."""
    solve, applies = _exec_trusted(candidate["code"], candidate["task_id"])
    intent = "distilled from %s: %s" % (
        task["id"], str(task.get("prompt", ""))[:80])
    cap = execaps.ExecCapability(
        learned_cap_id(task["id"]), intent, task.get("category"),
        (candidate["in_type"],), (candidate["out_type"],),
        solve, applies, candidate["sig"], task["id"])
    cap.learned_source = candidate["code"]
    return cap


def coverage_and_harm(cap, tasks):
    """Behavioral coverage vs harm of one capability over tasks.

    Covers a task when it applies (full gate) to EVERY check input
    and solves every check. Harms a task when it applies to ANY
    check but fails to solve the task. Returns (covered_ids,
    harmed_ids). Pure measurement over trusted checks.
    """
    covered = set()
    harmed = set()
    for task in tasks:
        fired = []
        solved = []
        for check in task.get("checks", []):
            try:
                applies = cap.applies_to(task, check["input"])
            except Exception:
                applies = False
            fired.append(bool(applies))
            if applies:
                try:
                    out = cap.execute(check["input"], task)
                except Exception:
                    solved.append(False)
                    continue
                solved.append(bool(execaps.compare(
                    check["expected"], out, check["compare"])))
            else:
                solved.append(None)
        if fired and all(fired) and all(s is True for s in solved):
            covered.add(task["id"])
        elif any(fired) and not all(s is not False for s in solved):
            harmed.add(task["id"])
    return covered, harmed


_MIN_VETO_LEN = 4

# Function words veto-mining must never use: procedural glue ("then",
# "with", "from") appears in legitimate prompts -- including compose
# prompts that join procedures with "then" -- so vetoing on it would
# trade one misfire for systematic misses. Vetoes must be content
# words that name a different procedure ("null", "semicolon").
_VETO_STOPWORDS = frozenset({
    "then", "than", "with", "from", "that", "this", "into", "over",
    "under", "between", "through", "during", "each", "every", "such",
    "only", "also", "very", "more", "most", "other", "some", "such",
    "have", "has", "had", "will", "would", "should", "could", "been",
    "they", "them", "their", "there", "here", "where", "when",
    "which", "while", "whom", "your", "ours", "ourselves",
})


def _task_words(task):
    return set(re.findall(r"[a-z0-9]+",
                          str(task.get("prompt", "")).lower()))


def mine_vetoes(cap, harmed_task, safe_tasks):
    """Discriminative veto words separating a harm pair.

    Returns prompt words of ``harmed_task`` that stem-match nothing
    in any safe task prompt (the capability's covered tasks plus its
    source) and nothing in the capability's own signature: vocabulary
    proving a different procedure is needed. Short words (< 4 chars)
    are too generic to veto on. Empty means the pair is
    indistinguishable at the prompt level -- the harm stands.
    """
    safe_words = set()
    for task in safe_tasks:
        safe_words.update(_task_words(task))
    claimed = set(cap.prompt_keywords) | set(
        getattr(cap, "veto_words", ()))
    vetoes = set()
    for word in sorted(_task_words(harmed_task)):
        if len(word) < _MIN_VETO_LEN or word in _VETO_STOPWORDS:
            continue
        if execaps.sig_word_hits(
                (word,), safe_words, allow_synonyms=False)[word] is not None:
            continue
        if execaps.sig_word_hits(
                (word,), claimed, allow_synonyms=False)[word] is not None:
            continue
        vetoes.add(word)
    return vetoes


def discover_sibling_pairs(caps, tasks_by_id=None, min_overlap=0.35):
    """Automatically detect candidate sibling capability pairs for collapse.

    Scans unparameterized capabilities sharing ``category``, ``input_types``,
    and ``output_types`` whose signature/prompt overlap meets ``min_overlap``
    and whose distinguishing vocabulary is non-empty (meaning one parameterized
    abstraction could replace both procedures, driving sublinear library
    growth per plan.md §2/§67).

    Returns a deterministic list of candidate dicts ordered by descending
    overlap, then ``(cap_a, cap_b)`` id. Pure offline computation — zero
    model calls.
    """
    tasks_by_id = tasks_by_id or {}
    ordered = sorted(
        (c for c in caps if getattr(c, "params", None) is None),
        key=lambda c: c.id,
    )

    def _vocab(cap):
        words = set(cap.prompt_keywords)
        src = tasks_by_id.get(cap.source_task)
        if src is not None:
            words.update(_task_words(src))
        return words

    def _discriminators(mine, other):
        out = []
        for word in sorted(mine):
            if len(word) < _MIN_VETO_LEN or word in _VETO_STOPWORDS:
                continue
            if execaps.sig_word_hits(
                    (word,), other, allow_synonyms=False)[word] is None:
                out.append(word)
        return out

    pairs = []
    for i, cap_a in enumerate(ordered):
        for cap_b in ordered[i + 1:]:
            if cap_a.category != cap_b.category:
                continue
            if (cap_a.descriptor.input_types != cap_b.descriptor.input_types
                    or cap_a.descriptor.output_types
                    != cap_b.descriptor.output_types):
                continue
            kw_a = set(cap_a.prompt_keywords)
            kw_b = set(cap_b.prompt_keywords)
            if not kw_a or not kw_b:
                continue
            ab = execaps.sig_overlap(kw_a, kw_b)
            ba = execaps.sig_overlap(kw_b, kw_a)
            overlap = 0.5 * (ab + ba)
            if overlap < min_overlap:
                continue
            vocab_a = _vocab(cap_a)
            vocab_b = _vocab(cap_b)
            only_a = _discriminators(vocab_a, vocab_b)
            only_b = _discriminators(vocab_b, vocab_a)
            if not only_a and not only_b:
                continue
            pairs.append({
                "cap_a": cap_a.id,
                "cap_b": cap_b.id,
                "category": cap_a.category,
                "input_types": list(cap_a.descriptor.input_types),
                "output_types": list(cap_a.descriptor.output_types),
                "overlap": round(overlap, 4),
                "only_a": only_a,
                "only_b": only_b,
                "suggested_alt_triggers": only_b[:4] or only_a[:4],
            })
    pairs.sort(key=lambda row: (-row["overlap"], row["cap_a"], row["cap_b"]))
    return pairs


def consolidate(caps, tasks):
    """Greedy set-cover over covered tasks; quarantine harmers.

    A capability that harms a task first gets a chance to redeem
    itself: discriminative veto words are mined from each harm pair
    and attached, and the harm/coverage measurement re-runs. Vetoes
    that eliminate the harm with zero coverage loss keep the
    capability (precision repair); otherwise -- or when the pair is
    prompt-indistinguishable -- severe negative transfer vetoes
    promotion and the capability quarantines (directive §9). The
    survivors then go through greedy set-cover: one broad capability
    absorbs every task it behaviorally covers. Returns
    ``(kept, dropped_redundant, quarantined, uncovered)``; kept caps
    carry their mined ``veto_words``.
    """
    by_id = {c.id: c for c in caps}
    tasks_by_id = {t["id"]: t for t in tasks}
    cover = {}
    harm = {}
    for cap in caps:
        covered, harmed = coverage_and_harm(cap, tasks)
        if harmed:
            safe = [tasks_by_id[i] for i in covered
                    if i in tasks_by_id]
            source = tasks_by_id.get(cap.source_task)
            if source is not None and source not in safe:
                safe.append(source)
            vetoes = set()
            for hid in harmed:
                vetoes.update(mine_vetoes(cap, tasks_by_id[hid], safe))
            cap.veto_words = frozenset(vetoes)
            recheck_covered, recheck_harmed = coverage_and_harm(
                cap, tasks)
            if recheck_harmed or recheck_covered != covered:
                cap.veto_words = frozenset()
                harm[cap.id] = sorted(harmed)
            else:
                cover[cap.id] = covered
        else:
            cover[cap.id] = covered
    safe = {cid: cov for cid, cov in cover.items()}
    uncovered = set()
    for cov in safe.values():
        uncovered.update(cov)
    kept = []
    remaining = set(uncovered)
    candidates = sorted(safe.items(), key=lambda kv: kv[0])
    while remaining:
        best = None
        best_gain = 0
        for cid, cov in candidates:
            gain = len(set(cov) & remaining)
            if gain > best_gain:
                best = cid
                best_gain = gain
        if best is None or best_gain == 0:
            break
        kept.append(best)
        remaining -= set(safe[best])
    kept_caps = [by_id[cid] for cid in kept]
    dropped = sorted(set(safe) - set(kept))
    uncoverable = sorted({t["id"] for t in tasks} - set(uncovered))
    return kept_caps, dropped, harm, uncoverable


LEARNED_FORMAT_VERSION = 3


def save_learned(path, caps, run_meta):
    """Persist learned capabilities (source form) to ``path`` JSON."""
    payload = {
        "version": LEARNED_FORMAT_VERSION,
        "run": dict(run_meta),
        "caps": [{
            "id": cap.id,
            "intent": cap.descriptor.intent,
            "category": cap.category,
            "input_types": list(cap.descriptor.input_types),
            "output_types": list(cap.descriptor.output_types),
            "prompt_keywords": sorted(cap.prompt_keywords),
            "source_task": cap.source_task,
            "code": cap.learned_source,
            "veto_words": sorted(
                getattr(cap, "veto_words", ())),
            "params": getattr(cap, "params", None),
            "absorbed": sorted(getattr(cap, "absorbed", ())),
        } for cap in caps],
    }
    Path(path).write_text(json.dumps(payload, indent=2) + "\n",
                          encoding="utf-8")
    return payload


def load_learned(path):
    """Load learned capabilities from JSON; re-gate every source.

    Returns ``(caps, run_meta)``. Raises :class:`DistillError` on
    version mismatch or any gate failure -- loaded code is only as
    trusted as its gate.
    """
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("version") != LEARNED_FORMAT_VERSION:
        raise DistillError("learned format %r != %r" % (
            payload.get("version"), LEARNED_FORMAT_VERSION))
    caps = []
    for entry in payload.get("caps", []):
        solve, applies = _exec_trusted(entry["code"], entry["id"])
        cap = execaps.ExecCapability(
            entry["id"], entry["intent"], entry["category"],
            tuple(entry["input_types"]), tuple(entry["output_types"]),
            solve, applies, entry["prompt_keywords"],
            entry["source_task"],
            veto_words=entry.get("veto_words", ()),
            params=entry.get("params"))
        cap.learned_source = entry["code"]
        cap.absorbed = list(entry.get("absorbed", ()))
        caps.append(cap)
    return caps, payload.get("run", {})


def cerebras_generate(prompt, max_tokens=2048, temperature=0.2):
    """Live Qwen call returning (text, usage)."""
    import cerebras_client  # deferred: tests must not need a key
    result = cerebras_client.generate(
        prompt, system=_SYNTH_SYSTEM, max_tokens=max_tokens,
        temperature=temperature, reasoning_effort="none")
    usage = {"input_tokens": result.get("input_tokens") or 0,
             "output_tokens": result.get("output_tokens") or 0,
             "latency_ms": result.get("latency_ms") or 0.0,
             "cost_usd": result.get("cost_usd") or 0.0,
             "model": result.get("model")}
    return result["text"] or "", usage


def codex_generate(prompt, max_tokens=2048, temperature=0.2):
    """Live local Codex CLI call returning (text, usage)."""
    import codex_client  # deferred: stdlib-only local CLI client
    result = codex_client.generate(
        prompt, system=_SYNTH_SYSTEM, max_tokens=max_tokens,
        temperature=temperature, reasoning_effort="low")
    usage = {"input_tokens": result.get("input_tokens") or 0,
             "output_tokens": result.get("output_tokens") or 0,
             "latency_ms": result.get("latency_ms") or 0.0,
             "cost_usd": result.get("cost_usd") or 0.0,
             "model": result.get("model")}
    return result["text"] or "", usage


def fake_generate(responses):
    """Deterministic generate() from {task_id: [texts]} (tests)."""
    counts = {}

    def run(prompt, temperature=None):
        _ = temperature
        for task_id, texts in responses.items():
            if task_id in prompt:
                i = counts.get(task_id, 0)
                counts[task_id] = i + 1
                return texts[min(i, len(texts) - 1)], {
                    "input_tokens": 0, "output_tokens": 0,
                    "latency_ms": 0.0, "cost_usd": 0.0, "model": "fake"}
        raise DistillError("fake has no response for prompt: %r" %
                           prompt[:80])

    run.counts = counts
    return run


def distill_task(task, generate, vocab=None, max_attempts=3,
                 negatives=None):
    """Full per-task rung: synthesize -> register. Returns record."""
    candidate, attempts, usage = synthesize_one(
        task, generate, vocab=vocab, max_attempts=max_attempts,
        negatives=negatives)
    cap = to_exec_capability(candidate, task)
    return {"cap": cap, "candidate": candidate, "attempts": attempts,
            "usage": usage}


def distill_run(tasks, generate, out_dir, vocab=None, max_attempts=3,
                run_meta=None):
    """Distill + consolidate over exposure tasks; write artifacts.

    Returns the report dict. ``learned.json`` holds kept capabilities;
    ``report.json`` holds per-task attempts/usage plus consolidation.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    vocab = vocab or type_vocabulary()
    records = []
    failures = []
    for task in tasks:
        negatives = [other for other in tasks
                     if other["id"] != task["id"]]
        try:
            record = distill_task(task, generate, vocab=vocab,
                                  max_attempts=max_attempts,
                                  negatives=negatives)
            record["task_id"] = task["id"]
            records.append(record)
        except DistillError as exc:
            failures.append({"task_id": task["id"],
                             "error": str(exc)})
    caps = [r["cap"] for r in records]
    kept, dropped, quarantined, uncoverable = consolidate(caps, tasks)
    kept_ids = {c.id for c in kept}
    report = {
        "run": dict(run_meta or {}),
        "targets": [t["id"] for t in tasks],
        "synthesized": sorted(r["cap"].id for r in records),
        "failed": failures,
        "kept": sorted(kept_ids),
        "dropped_redundant": dropped,
        "quarantined": quarantined,
        "uncoverable": uncoverable,
        "per_task": [{
            "task_id": r["task_id"], "cap_id": r["cap"].id,
            "attempts": r["attempts"],
            "input_tokens": sum(u.get("input_tokens", 0)
                                for u in r["usage"]),
            "output_tokens": sum(u.get("output_tokens", 0)
                                 for u in r["usage"]),
            "cost_usd": round(sum(u.get("cost_usd", 0.0)
                                  for u in r["usage"]), 6),
        } for r in records],
    }
    save_learned(out_dir / "learned.json", kept, report["run"])
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv=None):
    """CLI: distill exposure tasks into learned.json + report.json."""
    import argparse
    parser = argparse.ArgumentParser(description="Distill capabilities")
    parser.add_argument("--tasks", action="append", default=[],
                        help="task dirs (repeatable)")
    parser.add_argument("--split", default="exposure")
    parser.add_argument("--ids", default=None,
                        help="comma-separated task ids to distill")
    parser.add_argument("--adapter", choices=("cerebras", "codex", "fake"),
                        default="cerebras")
    parser.add_argument("--fake", default=None,
                        help="JSON {task_id: [response texts]} for --adapter fake")
    parser.add_argument("--artifacts", default="artifacts/distill")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--include-synthetic-table", action="store_true",
                        help="also distill the table-csv inverse contract")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).resolve().parent
                           / "benchmarks"))
    import runner  # noqa: E402

    dirs = args.tasks or ["benchmarks/family-w", "benchmarks/family-a"]
    tasks = []
    for dirname in dirs:
        tasks.extend(runner.load_tasks(Path(dirname)))
    tasks = [t for t in tasks if t.get("split") == args.split]
    if args.ids:
        wanted = set(args.ids.split(","))
        tasks = [t for t in tasks if t["id"] in wanted]
    if args.include_synthetic_table:
        tasks.append(execaps.TABLE_CSV_TASK)
    tasks = sorted(tasks, key=lambda t: t["id"])
    if not tasks:
        raise SystemExit("no distill targets selected")
    if args.adapter == "fake":
        if not args.fake:
            raise SystemExit("--adapter fake needs --fake FILE")
        responses = json.loads(Path(args.fake).read_text(
            encoding="utf-8"))
        # Prompts carry "Task <id>:" so the fake routes per task.
        generate = fake_generate(responses)
    elif args.adapter == "codex":
        generate = codex_generate
    else:
        generate = cerebras_generate
    report = distill_run(
        tasks, generate, args.artifacts, max_attempts=args.max_attempts,
        run_meta={"adapter": args.adapter, "split": args.split})
    print("distilled %d/%d, kept %d, dropped %s, quarantined %s" % (
        len(report["synthesized"]), len(report["targets"]),
        len(report["kept"]), report["dropped_redundant"],
        sorted(report["quarantined"])), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
