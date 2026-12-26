"""Interactive agent session: prompt -> model -> Lisp tool -> verified runtime.

One user prompt becomes one session. The model sees the goal plus the
persistent tool registry (``artifacts/agent/tools.json``) and answers with
JSON: ``use`` (call an existing tool), ``build`` (define a new Lisp tool
with tests), or ``plan`` (build a multi-function tool or web/CLI app).
Builds pass through deterministic gates -- static purity/trust lint
(``lispstyle.py``), risk classification (``risk.py``), and isolated SBCL
rehearsal (warm tamper-evident ``lispserver.py`` or fresh ``workers.py``,
both started behind the fail-closed OS sandbox ``ossandbox.py``) -- plus
independent verification (``oracle.py``, ``qualify.py``, ``acceptance.py``,
``requirements.py``, ``interfaces.py``, and guarded rollback on regression).

Every step is emitted as an event dict (also appended to a JSONL file) so
the dashboard UI can render the session live. Event ``kind`` values include:
goal, registry, model_call, model_reply, decision, repl, verdict, repair,
promoted, qualification, result, error, done.

Honest limits: ``ossandbox.py`` enforces Win32 Job Objects, Low Integrity,
and explicit handle lists on Windows (fail-closed by default), while outbound
network, Medium-integrity reads, and Linux OS containment remain explicitly
listed in ``ossandbox.NOT_ENFORCED`` (see ``documents/adversarial-report.md``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pipeline
import projects
import risk
import s_expr
import toolmeta
import webkit
import goalcheck
import lispserver
import lispstyle
import acceptance
import compaction
import interfaces
import modelgate
import screenshot
import visualcheck
import oracle as orc
import qualify
import workers

ROOT = Path(__file__).resolve().parent
AGENT_DIR = ROOT / "artifacts" / "agent"
MAX_MODEL_CALLS = 5          # per session: quick check + plan + repairs
MAX_REPAIRS = 3
REWRITE_TEMPERATURE = 0.7    # fresh-rewrite repairs sample for a different idea
MAX_PLAN_STEPS = 6
MAX_APP_STEPS = 10           # an app (web or command line) needs more parts than a tool
FAST_REHEARSAL = True        # run tests in one warm SBCL process instead of one per test
MAX_MODEL_CALLS_PLAN = 80    # when a goal is split into small tools
# THINKING. A deep call lets the model reason before it answers: about 2-3 s
# and $0.007 instead of 0.4 s and $0.002. It goes where one better answer
# saves many calls: the plan of a large goal, extending or splitting a plan,
# and a step's LAST rewrite. In the logs 36 thinking rewrites, all on steps
# that had already failed twice, passed 31% of the time; 5 of them were lost
# because the reasoning used the whole 3500/5000-token budget. So the budget
# is 8000 (the largest complete reply used 4242), and a reply that comes back
# empty or cut off is asked again without thinking instead of being lost.
MAX_DEEP_CALLS = 8           # thinking calls per session
THINK_TOKENS = {"low": 8000, "medium": 12000}
# First live run with thinking (4 sessions, 11 thinking calls): the 8 that
# answered used 1022-4843 tokens; the 3 that used all 8000 and answered nothing
# were all asked to fix UNBALANCED PARENTHESES in a test call. Counting parens
# is not something reasoning helps with, so a rewrite or a split thinks only
# when the code itself is wrong, and gets a smaller budget than a plan.
THINK_TOKENS_REPAIR = 5000
# TIMEOUTS AND REPLY SIZE, from the second live run with lanes (4 sessions):
# - A plain call answers in about a second (the slowest that answered took 16 s),
#   yet a call that hung was waited on for the full 60 s, twice, turning 45 s
#   builds into two-minute ones. A hung call is now given up after 30 s and
#   asked again at once: a timeout is not a rate limit, there is nothing to wait for.
# - A thinking rewrite that answers does so in 2-3 s; the ones that ran away
#   took 6-10 s and answered nothing. It gets 8 s, then the plain answer.
# - 9 page replies were cut off at 2200 tokens (a styled page is longer than
#   that) and each had to be asked again. A reply may now be 4500 tokens long.
CALL_TIMEOUT_S = 30.0
THINK_TIMEOUT_S = 60.0
THINK_REPAIR_TIMEOUT_S = 8.0
REPLY_TOKENS = 4500
REPLY_TOKENS_RETRY = 8000
THINK_CLASSES = ("IMPLEMENTATION_WRONG", "RUNTIME_ERROR", "TEST_WRONG", "AMBIGUOUS",
                 "REGRESSION")
THINK_PLAN_WORDS = 12        # a goal this long (and every app) gets a thought-out plan
# CONCURRENCY. Plan steps that do not call each other are built at the same
# time, each in its own lane; a step waits only for the planned functions it
# calls. PARALLEL_STEPS caps the model calls one session has in flight; the
# shared modelgate.GATE lowers the real number when the API answers 429 and
# raises it again after a quiet spell. 1 builds strictly in order.
PARALLEL_STEPS = 8
# SCREENSHOT CHECK. A finished web app is opened the way a visitor would (front
# page, sign-in when its state holds a user, the first links behind it); each
# page is rendered in a headless browser and the pictures go to the model with
# the goal. What it still sees wrong is built as one more round of changes,
# then the pages are looked at once more. Costs one or two model calls plus up
# to 2304 prompt tokens per picture.
VISUAL_PAGES = 3             # pictures per look (the API's free tier allows 2 per call)
MAX_VISUAL_FIXES = 2         # rounds of changes after the first look; a round that does
                             # not leave FEWER problems than the look before ends the loop
VISUAL_SYSTEM = (
    "You check a finished web app against what its user asked for by looking at "
    "screenshots of its pages. Answer with ONE JSON object and nothing else: "
    '{"done": true or false, "problems": ["one short, concrete, VISIBLE problem", ...], '
    '"fix": "one instruction that would fix the problems, or an empty string"}. '
    "Judge only what the pictures show: something the goal asks for that is "
    "missing from the pages, a broken or unreadable layout, a page with no styling "
    "when styling was asked for, raw code, markup or an error message shown as text, "
    "an empty page. A page you were not shown is not a problem. Do not ask for "
    "anything the goal does not mention. If the pages do what the goal asks, "
    'answer {"done": true, "problems": [], "fix": ""}.')
MAX_SPLIT_DEPTH = 1         # a failed step may be split once into smaller tools

# Tolerant test comparison, defined in every rehearsal: numbers compare within
# a relative 1e-4 (so 0.6 equals 3/5), lists elementwise, everything else EQUAL.
GG_CHECK = (
    "(proclaim '(sb-ext:muffle-conditions style-warning sb-ext:compiler-note))\n"
    "(defun gg-near (a b) (cond ((and (realp a) (realp b)) "
    "(<= (abs (- a b)) (* 1d-4 (max 1 (abs a) (abs b))))) "
    "((and (consp a) (consp b)) (and (gg-near (car a) (car b)) "
    "(gg-near (cdr a) (cdr b)))) "
    # a test cannot type a line break, so the model writes ~% in the expected
    # string: accept that spelling for a real newline in the result
    "((and (stringp a) (stringp b)) (or (string= a b) (string= a (gg-nl b)))) "
    "(t (equal a b))))\n"
    "(defun gg-nl (s) (let ((p (search \"~%\" s))) (if p (concatenate 'string "
    "(subseq s 0 p) (string #\\Newline) (gg-nl (subseq s (+ p 2)))) s)))\n"
    # A response plist is compared by MEANING, because a test cannot know the
    # incidental parts: status must match; each expected header must be there
    # (a cookie is compared by name=value, not by its attributes); "..." in an
    # expected body stands for any text; :state is compared when expected, and
    # :state-unchanged S accepts a response that leaves :state out.
    "(defun gg-cookie (s) (subseq s 0 (or (position #\\; s) (length s))))\n"
    "(defun gg-body (got want) (or (string= got want) (string= got (gg-nl want)) "
    "(and (search \"...\" want) (let ((pos 0) (start 0)) (loop (let* ((cut (search "
    "\"...\" want :start2 start)) (part (subseq want start (or cut (length want)))) "
    "(at (search part got :start2 pos))) (unless at (return nil)) (setf pos (+ at "
    "(length part))) (if cut (setf start (+ cut 3)) (return t))))))))\n"
    "(defun gg-headers (got want) (every (lambda (h) (let ((g (find (first h) got "
    ":key (function first) :test (function string-equal)))) (and g (if (string-equal "
    "(first h) \"Set-Cookie\") (string= (gg-cookie (second g)) (gg-cookie (second h))) "
    "(equal (second g) (second h)))))) want))\n"
    "(defun gg-resp (got want) (and (consp got) (eql (getf got :status) (getf want "
    ":status)) (gg-headers (getf got :headers) (getf want :headers)) "
    "(or (not (member :body want)) (and (stringp (getf got :body)) (stringp (getf want "
    ":body)) (gg-body (getf got :body) (getf want :body)))) "
    "(or (not (member :state want)) (gg-near (getf got :state) (getf want :state))) "
    "(or (not (member :state-unchanged want)) (not (member :state got)) "
    "(gg-near (getf got :state) (getf want :state-unchanged)))))\n"
    # expect T is a property test: any true value passes, as in Lisp itself
    # ...but a test that calls the function itself and expects T is a claim that it
    # RETURNS T (the third argument). Text, a list or a number is not T, however non-empty.
    # A command's plist likewise: the expected :output may hold "..." for any text and ~%
    # for a line break, and :state is compared only when the test expects one.
    "(defun gg-out (got want) (and (consp got) (stringp (getf got :output)) (stringp (getf want "
    ":output)) (gg-body (getf got :output) (getf want :output)) "
    "(or (not (member :state want)) (gg-near (getf got :state) (getf want :state)))))\n"
    "(defun gg-check (got want &optional is-t) (if (or (cond ((and (consp want) (eq (car want) :status)) "
    "(gg-resp got want)) ((and (consp want) (eq (car want) :output) (stringp (second want)) "
    "(evenp (length want))) (ignore-errors (gg-out got want))) (t (gg-near got want))) "
    "(and (eq want t) (if is-t (eq got t) got))) "
    "t (list :got got)))")


def check_form(name, call, expect):
    """The Lisp form that checks one test of the function NAME.

    ``(cmd-calc '("1" "2") nil 0) => T`` used to pass for any result that was
    not NIL, including "Invalid input": the model had found that an expected T
    is satisfied by anything, and wrote such tests to get a function saved
    (live build 65d48905f0). A property test, which wraps the call in a
    condition, keeps the usual Lisp meaning of true.
    """
    if (expect or "").strip().upper() == "T" and isinstance(name, str) and \
            re.match(r"\s*\(\s*%s(?=[\s)])" % re.escape(name), call or "", re.I):
        return "(gg-check %s 'T :is-t)" % call
    return "(gg-check %s '%s)" % (call, expect)
LIVE_SPEND_CAP_USD = 1.00   # per server process; live sessions refuse past it
# One build may make up to MAX_MODEL_CALLS_PLAN calls, so it also gets a spend and
# a time limit of its own. Reaching one stops the build with what is saved so
# far; sending the prompt again (Continue) is the explicit go-ahead to spend more.
MAX_SESSION_USD = 0.40
# Planned functions that could not be built are tried again by the build itself,
# with what went wrong in front of the planner, instead of ending the build and
# waiting for someone to press Continue. A round that builds none of them ends it.
MAX_RECOVERY_ROUNDS = 2
# After the app answers, what its proofs show wrong is fixed in rounds. They go on while
# the build has budget and the failures keep changing; two rounds that leave the very
# same failures mean the model is stuck, and only then does the build stop and say so.
MAX_FIX_ROUNDS = 6
MAX_GOAL_ROUNDS = 2                  # rounds of work on what a review of the goal found missing
MAX_FIX_STEPS = 4                    # saved functions rebuilt in one round of fixes
MAX_INTEGRATION_TESTS = 8            # written for a new project
MAX_INTEGRATION_MORE = 4             # added when a later prompt adds functions
MAX_INTEGRATION_TOTAL = 16           # kept per project

# A build that is not an app has no entry point to try it through. What can be asked is
# whether the functions, as described and tested, do what the user's words say. The
# question goes to the model in a call of its own, as a reviewer and not as the author.
GOAL_REVIEW_SYSTEM = (
    "You review software against what its user asked for. You did not write it. Reply "
    "with ONE JSON object and nothing else: {\"action\":\"review\",\"met\":true,"
    "\"missing\":[],\"why\":\"one sentence\"}. \"met\" is true when the functions, as "
    "described and tested, do what the user asked; then \"missing\" is empty. Otherwise "
    "\"met\" is false and \"missing\" lists what the user asked for that is not there.\n"
    "RULES\n"
    "- Judge only against the user's own words. Every condition they state counts, above "
    "all one they call the challenge, the point or the hard part.\n"
    "- Look at how the functions are CALLED in their tests: that is all a user can do "
    "with them. If the user said they may give anything, or only some of the values, "
    "and every test spells out every value in one fixed form, that part is missing.\n"
    "- \"Any\" means any reasonable input of the kind the user describes, not every "
    "input that exists. A table of the common cases, together with a way for the user "
    "to give the value themselves when theirs is not in the table, meets it: do not "
    "call a table missing or hardcoded.\n"
    "- If the answer shown is not an answer to the user's latest question or example "
    "(the value of a helper, a bare fraction such as 200/3, an example with other "
    "numbers than the user's), say so.\n"
    "- List only what a user following their own words would run into. What works is "
    "not listed, not even to say that it works.\n"
    "- Each entry says what a user would give and what should come back, concretely "
    "enough to build it. At most 4 entries.\n"
    "- Do not ask for more than the user did: no extra features, formats, error "
    "handling or polish they did not mention."
)

# Integration tests are written once per project, from the goal and from what the app
# offers, never from its code: they say what a user who types a command or opens a page
# must see. The harness runs them through the entry point in every qualification.
INTEGRATION_SYSTEM = (
    "You write integration tests for a small app. Reply with ONE JSON object and nothing "
    "else: {\"action\":\"tests\",\"lines\":[\"...\", ...]}. Each line is one test in exactly "
    "one of these forms.\n"
    "For a command-line app:\n"
    "  run \"put blue kite\" prints \"blue kite\"\n"
    "  run \"put blue kite\" then run \"show\" prints \"blue kite\"\n"
    "  run \"drop 9\" does not print \"blue kite\"\n"
    "For a web app:\n"
    "  GET /notes shows \"Hello\"\n"
    "  POST /notes with text=\"blue kite\" then GET /notes shows \"blue kite\"\n"
    "  GET /missing answers 404\n"
    "  run \"put blue kite\" then run \"show\" works\n"
    "RULES\n"
    "- Use ONLY the commands or pages of THIS app, named in the message. The words above "
    "are examples of the form, not of your app.\n"
    "- Every test goes through the app as its user does: a command typed, a page asked for.\n"
    "- At least half of the tests chain two steps: one that stores or changes something, "
    "then one that shows it. That is what proves the parts work together.\n"
    "- After prints or shows comes ONLY text typed in that same line, which must come back "
    "(the note that was put, the amount that was saved), or the name of a command. Never a "
    "heading, a label, a format or a figure that you imagine the app prints: you have not "
    "seen its output. When a line has no such text, end it with the word works: it then "
    "checks that the commands run without an error.\n"
    "- Each test starts from an empty app: do not rely on an earlier line.\n"
    "- 4 to 8 lines, one test per line."
)
MIN_BUILD_USD = 0.10            # a build is not started with less than this left to spend
RECOVERY_RESERVE_CALLS = 4      # a round is not started with fewer model calls left
# A goal with one of these words is also looked at on a phone-sized screen.
PHONE_GOAL = re.compile(r"\b(?:responsive|mobile|phones?|small screens?|narrow screens?)\b", re.I)
PHONE_SIZE = (390, 844)
MAX_SESSION_SECONDS = 300
WORKER_TIMEOUT_S = 15.0
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,40}$")

SYSTEM_PROMPT = (
    "You write small Common Lisp (SBCL) functions for a self-extending REPL. "
    "Answer with ONE JSON object and nothing else.\n"
    "FORMAT - one of:\n"
    '{"action":"use","call":"(tool-name arg ...)","why":"..."}  reuse a saved tool\n'
    '{"action":"build","name":"kebab-name","description":"one line",'
    '"definition":"(defun kebab-name (...) ...)",'
    '"tests":[{"call":"(kebab-name ...)","expect":"printed result"}],'
    '"call":"(kebab-name ...)"}  build one new tool\n'
    '{"action":"plan","steps":[{"name":"vec-dot","spec":"one function: exact '
    'name and arguments, with a concrete example and its result"}]}  when the '
    "goal needs several functions (an app, a parser, a ray tracer): at most 6 "
    "small single-function steps in dependency order, the top-level function "
    "last; a spec names every other planned function it calls.\n"
    "RULES\n"
    "- Pure ANSI Common Lisp: no I/O, files, network, processes or reader eval. "
    "Exactly ONE defun per tool; saved tools are already loaded and may be "
    "called.\n"
    "- Data are plain quoted lists such as '(0 0 -5): no #( ) vectors, structs "
    "or hash tables. Quote every list literal.\n"
    "- In LET a binding cannot use an earlier one: use LET*.\n"
    "TESTS\n"
    "- Give 2-4 tests whose results you can compute by hand. 'expect' is the "
    "PRIN1 text of the result: \"25\", \"\\\"abc\\\"\", \"(1 2 3)\", \"T\", \"NIL\". "
    "Numbers compare with a small tolerance.\n"
    "- Every test call is one form that calls the tool being built.\n"
    "- Never guess a value you cannot compute (hashes, digits of a float): use "
    "a property test whose expect is T, e.g. (let ((h (my-hash \"abc\"))) (and "
    "(integerp h) (= h (my-hash \"abc\")))).\n"
    "- 'call' answers the user's request with the literal data from the goal.\n"
) + lispstyle.STYLE_GUIDE


SHORT_SYSTEM = (
    "Reply with ONE JSON object. If a listed tool answers the goal, reply "
    '{"action":"use","call":"(tool args)"}. Otherwise reply {"action":"none"}. '
    "Use the literal data given in the goal and quote list literals, e.g. "
    "'(1 2 3)."
)

_GENERIC = {"a", "an", "the", "of", "for", "to", "and", "or", "in", "on",
            "write", "make", "function", "list", "number", "numbers",
            "again", "please", "give", "me", "compute", "calculate", "find"}


def _stems(text):
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(text).lower()):
        if w in _GENERIC:
            continue
        out.add(w[:-1] if w.endswith("s") and len(w) > 3 else w)
    return out


def retrieve(prompt, tools):
    """Tools whose name+description share >= 2 content words with PROMPT.

    Cheap local pre-filter: only when it fires do we spend a short
    'use an existing tool?' call before the full build prompt.
    """
    want = _stems(prompt)
    hits = []
    for t in tools:
        have = _stems("%s %s" % (t.get("name", ""), t.get("description", "")))
        if len(want & have) >= 2:
            hits.append(t)
    return hits


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

def normalize_prompt(text):
    return " ".join(re.findall(r"[a-z0-9]+", str(text).lower()))


def tool_line(t, with_example=True):
    """``TOOL name (args): description  e.g. (call) => value`` for prompts.

    The example is the tool's first passing test, so the model sees the exact
    argument SHAPES (lists, nesting, units) that are known to work.
    """
    line = "TOOL %s %s: %s" % (t["name"], signature(t["definition"]).split(" ", 1)[1][:-1],
                              t.get("description", ""))
    if with_example:
        tests = [x for x in (t.get("tests") or []) if isinstance(x, dict)
                 and x.get("call") and (x.get("expect") or "").strip().upper() != "T"]
        tests = tests or [x for x in (t.get("tests") or []) if isinstance(x, dict) and x.get("call")]
        if tests:
            ex = tests[0]
            line += "  e.g. %s => %s" % (ex["call"][:110], str(ex.get("expect"))[:50])
    return line


# CONTEXT COMPACTION. Measured over four live builds of a 36-function app: of
# 384k input tokens a third was the REGISTRY block (4,200 characters in every
# step, repair and rewrite call, 7,500 in every plan) and repairs sent whole
# functions back to change one line. So each call now gets its context inside
# a budget, compacted automatically, in this order, only as far as needed:
#   1. the registry: tools the call names keep a full line with an example; the
#      others shrink to "name (args)"; kit helpers to one line of signatures;
#      then the examples go, then the descriptions (see compact_registry);
#   2. the project note becomes one sentence outside planning calls;
#   3. a repair says what failed once, with advice for THAT kind of failure;
#   4. the reply is compacted too: a repair may be a few small edits, a reply
#      may leave out tests it does not change, and a test repair returns only
#      tests (compaction.merge_reply puts the full candidate back together).
# Every model_call event records what was sent and what compaction saved.
# Thinking is not part of this: its budgets and where it is used are unchanged.
REGISTRY_BUDGET = 2600        # characters of REGISTRY in a working call
REGISTRY_BUDGET_PLAN = 4800   # ...and in a planning call, which has to see every tool
EDIT_OFFER = (
    "ANSWER IN THE SHORTEST FORM THAT WORKS. For a small fix reply "
    '{"action":"edit","name":"%s","edits":[{"old":"exact text copied from the '
    'definition","new":"its replacement"}]}: each old must occur exactly once in '
    "the definition, and the tests are kept unless you add \"tests\". Otherwise "
    "reply with build JSON; you may leave out \"tests\" and \"call\" to keep them "
    "as they are.")
FOCUS_OVER = 8          # registries larger than this are sent focused
FOCUS_RECENT = 4        # the newest tools are the likeliest dependencies


def compact_line(t):
    """``name (args): first words of the description`` - a tool the call may use."""
    desc = " ".join((t.get("description") or "").split())
    return "%s %s%s" % (t["name"], signature(t["definition"]).split(" ", 1)[1][:-1],
                        ": " + (desc[:57] + "..." if len(desc) > 60 else desc) if desc else "")


def relevant_tools(tools, text):
    """Names of the tools TEXT is about: mentioned by name, or the newest few."""
    text = text or ""
    named = {t["name"] for t in tools
             if re.search(r"(?<![^\s('\"#])%s(?![^\s)\".,;:])" % re.escape(t["name"]),
                          text, re.I)}
    recent = {t["name"] for t in tools[-FOCUS_RECENT:]}
    return named | recent


def registry_text(tools, focus=None):
    """The REGISTRY block. With FOCUS (the call's own text) and a large registry,
    only relevant tools get a full line with an example; the rest are listed
    compactly so the model still knows they exist and how to call them."""
    if not tools:
        return "(no tools yet)"
    if focus is None or len(tools) <= FOCUS_OVER:
        return "\n".join(tool_line(t) for t in tools)
    keep = relevant_tools(tools, focus)
    full = [tool_line(t) for t in tools if t["name"] in keep]
    rest = [compact_line(t) for t in tools if t["name"] not in keep]
    return "\n".join(full) + ("\nOTHER SAVED TOOLS (callable the same way): "
                              + "; ".join(rest) if rest else "")


def _is_kit(t):
    return bool(t.get("kit")) or t.get("session") == "web-kit"


def _sig(t):
    """``name (args)``: enough to call a tool."""
    return "%s %s" % (t["name"], signature(t["definition"]).split(" ", 1)[1][:-1])


_STOP_WORDS = frozenset(
    "about after again along already always because before being between could every first "
    "from given giving have having into itself list lists make makes more must only other "
    "over plain returns return should some state string strings such takes taking text than "
    "that their them then there these they this those through under using value values "
    "when where which while with within without would request response".split())


def _content_words(text):
    """The words of TEXT that say what it is about (five letters or more, no filler)."""
    return {w for w in re.findall(r"[a-z]{5,}", (text or "").lower()) if w not in _STOP_WORDS}


def compact_registry(tools, focus=None, budget=None):
    """``(text, level)``: the REGISTRY block made to fit BUDGET characters.

    Level 0 is ``registry_text`` unchanged and is used whenever it fits, so a
    small project loses nothing. Past the budget the block is rebuilt, each
    level giving up the least useful text first:

    working call (FOCUS is the call's own text)
      1  tools the text names: full line with example; other tools: ``name
         (args)``; kit helpers: one line of signatures
      2  as 1, without the examples
      3  named tools: ``name (args)``; the rest: names only
    planning call (no FOCUS: every tool matters, none more than another)
      1  every own tool with its description, no example; kit signatures
      2  descriptions cut to a few words

    The last level is returned even if it is still over the budget.
    """
    plain = registry_text(tools, focus)
    if not tools or budget is None or len(plain) <= budget:
        return plain, 0
    kit = [t for t in tools if _is_kit(t)]
    own = [t for t in tools if not _is_kit(t)]
    kit_head = "KIT TOOLS (harness helpers, callable the same way): "
    if focus is None:
        levels = [[tool_line(t, with_example=False) for t in own],
                  ["TOOL " + compact_line(t) for t in own]]
        for n, lines in enumerate(levels, 1):
            text = "\n".join(lines + ([kit_head + "; ".join(_sig(t) for t in kit)] if kit else []))
            if len(text) <= budget or n == len(levels):
                return text, n
    named = {t["name"] for t in tools if re.search(
        r"(?<![^\s('\"#])%s(?![^\s)\".,;:])" % re.escape(t["name"]), focus or "", re.I)}
    levels = [(tool_line, _sig),
              (lambda t: tool_line(t, with_example=False), _sig),
              (lambda t: "TOOL " + _sig(t), lambda t: t["name"])]
    words = _content_words(focus)
    related = {t["name"] for t in own if t["name"] not in named and
               len(_content_words(t.get("description") or "") & words) >= 2}
    for n, (full, brief) in enumerate(levels, 1):
        parts = [full(t) for t in tools if t["name"] in named]
        # an older tool the call does not name but clearly concerns keeps its
        # description at the first level, so it is not rebuilt for want of knowing it
        rest = [compact_line(t) if n == 1 and t["name"] in related else brief(t)
                for t in own if t["name"] not in named]
        helpers = [brief(t) for t in kit if t["name"] not in named]
        if rest:
            parts.append("OTHER SAVED TOOLS (callable the same way): " + "; ".join(rest))
        if helpers:
            parts.append(kit_head + "; ".join(helpers))
        text = "\n".join(parts)
        if len(text) <= budget or n == len(levels):
            return text, n


# One line for every non-planning call of a web app (the full contract goes to the planner).
WEB_REMINDER = (
    "WEB APP: REQUEST is a plist (read it with the kit tools or GETF, never "
    "ASSOC); STATE is a list of (name rows) tables, e.g. '((\"notes\" ()) "
    "(\"tags\" ())); responses are plists made with html-page, redirect-to, "
    "with-state and with-cookie. TESTS of a page or handler: call it directly "
    "and expect a response plist holding only what matters, e.g. (:status 303 "
    ":headers ((\"Location\" \"/notes\"))) or (:status 200 :body "
    "\"...Hello...\") where ... matches any text. Do not wrap the call in "
    "LET, compare a whole page, or pick a response apart with ASSOC, SECOND or "
    "SUBSEQ. HTML needs no line breaks: never write \\n in a string (Lisp reads "
    "it as the letter n) and use ~% only inside a FORMAT control string. In "
    "FORMAT use only ~a, one per argument; build repeated HTML with (apply "
    "#'concatenate 'string (mapcar ...)), not ~{ ~}. (/ a b) on integers is a "
    "ratio like 40/3: show (float ...) of it. Keep every definition under 3000 "
    "characters: a longer page is split into helper functions.")

# The same for a command-line app. Until 2026-10-10 such an app was sent WEB_REMINDER
# (it has kit tools), and in seven live builds 64% of 1,025 test runs failed: web-style
# expected values, tables picked apart by hand, text used as numbers.
CLI_REMINDER_ADVICE = (
    "A command tool is (cmd-<word> args state now), and its ARGS holds only the words "
    "typed AFTER the command word. ")
CLI_REMINDER = (
    "COMMAND-LINE APP: the harness calls (handle-command args state now). The words the "
    "user typed arrive as text, e.g. '(\"150000\" \"6.5\" "
    "\"30\"); turn a word into a number with (number-from-string word), exactly once. "
    "STATE is a list of (name rows) tables, e.g. '((\"entries\" ((\"blue kite\")))): "
    "read a table with (table-rows state \"entries\") and store new rows with "
    "(with-table-rows state \"entries\" rows); never take STATE apart with ASSOC, FIND "
    "or CONS. RETURN (list :output \"text\" :state new-state): a plist built with LIST "
    "(a form such as (:output \"x\") is not code); leave :state out when nothing "
    "changed. A line break in the output is made by FORMAT, e.g. (format nil \"Total: "
    "~a~%Rate: ~a\" total rate); the characters ~% in any other string are shown as they "
    "are. TESTS: call the tool directly with literal data and expect a plist holding "
    "only what matters: (:output \"...blue kite...\") where ... matches any text and ~% "
    "a line break; add :state only when the command changes the data, written out in "
    "full. Expect the words the output must contain, never a whole long text and never "
    "a figure you did not work out digit by digit. T is a constant: never name a "
    "parameter t. Keep every definition under 3000 characters: a longer one is split "
    "into helper functions.")

# Fixing test calls needs the output format and the data rules, not the whole build brief.
TEST_SYSTEM = (
    "You repair the TESTS of a Common Lisp tool. Answer with ONE JSON object and "
    "nothing else: {\"action\":\"build\",\"name\":\"...\","
    "\"tests\":[{\"call\":\"(name ...)\",\"expect\":\"printed result\"}]}. "
    "Send ONLY the tests: the definition is kept as it is and must not be "
    "repeated. Each call is exactly one Lisp "
    "form that calls the tool. Quote data lists with one leading quote, e.g. "
    "'(1 \"a\"), and put no quote marks inside quoted data. 'expect' is the "
    "PRIN1 text of the result, e.g. \"25\" or \"\\\"abc\\\"\" or \"(1 2)\"; use "
    "a property test with expect T when the exact value is long or uncertain. "
    "Only call functions that exist: the tool itself and the tools listed in "
    "the REGISTRY.")


def signature(definition):
    """``(name (args))`` header of a defun, enough to call it."""
    m = re.match(r"\s*\(defun\s+(\S+)\s+(\([^)]*\))", definition or "")
    return "(%s %s)" % (m.group(1), m.group(2)) if m else "(?)"

_REGISTRY_LOCKS = {}                    # one lock per registry file, whoever opens it
_REGISTRY_LOCKS_GUARD = threading.Lock()


def _registry_lock(path):
    """The lock of the registry file at PATH, shared by every object that opens it."""
    try:
        key = str(Path(path).resolve()).lower()
    except OSError:
        key = str(path).lower()
    with _REGISTRY_LOCKS_GUARD:
        return _REGISTRY_LOCKS.setdefault(key, threading.RLock())


class ToolRegistry:
    """Persistent store of promoted Lisp tools (JSON file).

    With ``mode`` set (``demo`` or ``live``) only tools built in that mode are
    visible, so scripted demo tools can never answer a live prompt (or the
    other way round). Tools without a recorded mode count as ``demo``.
    """

    def __init__(self, path=None, mode=None):
        self.path = Path(path) if path else AGENT_DIR / "tools.json"
        self.mode = mode
        # per file, not per object: two registries on one path (the dashboard's and
        # a session's) used to lose each other's adds
        self._lock = _registry_lock(self.path)

    def for_mode(self, mode):
        return ToolRegistry(self.path, mode)

    @staticmethod
    def _mode_of(tool):
        return tool.get("mode") or "demo"

    def _raw(self):
        # under the file's lock, so a read never lands in the middle of a replace
        # (which on Windows read as "no tools at all" and failed the writer)
        with self._lock:
            for attempt in range(4):
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    return []
                except PermissionError:          # another process is replacing the file
                    time.sleep(0.01 * (attempt + 1))
                    continue
                except (OSError, ValueError):
                    return []
                return data if isinstance(data, list) else []
            return []

    def _write(self, tools):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(tools, indent=2), encoding="utf-8")
            for attempt in range(6):
                try:
                    tmp.replace(self.path)
                    return
                except PermissionError:          # a reader in another process holds the file
                    if attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))

    def snapshot(self):
        """Everything in the registry file, all modes: pass it to ``restore`` to go back."""
        with self._lock:
            return json.loads(json.dumps(self._raw()))

    def restore(self, snapshot):
        """Put back a ``snapshot``; returns the names whose definition this changed or removed."""
        with self._lock:
            now = {(t.get("name"), self._mode_of(t)): t.get("definition") for t in self._raw()}
            then = {(t.get("name"), self._mode_of(t)): t.get("definition") for t in snapshot}
            self._write(snapshot)
        return sorted({k[0] for k in set(now) | set(then) if now.get(k) != then.get(k)})

    def _mine(self, tool):
        return not self.mode or self._mode_of(tool) == self.mode

    def load(self, retired=False):
        """Visible tools. Retired ones (kept on disk, with the reason) only on request."""
        return [t for t in self._raw() if self._mine(t) and (retired or not t.get("retired"))]

    def retire(self, reasons):
        """Mark tools as retired: REASONS maps a tool name to why. Returns the names."""
        done = []
        with self._lock:
            tools = self._raw()
            for t in tools:
                if self._mine(t) and t.get("name") in reasons and not t.get("retired"):
                    t["retired"] = reasons[t["name"]]
                    done.append(t["name"])
            if done:
                self._write(tools)
        return done

    def add(self, tool):
        with self._lock:
            tool = dict(tool)
            if self.mode:
                tool["mode"] = self.mode
            if tool.get("call") and tool.get("prompts"):
                pc = dict(tool.get("prompt_calls") or {})
                for p in tool.get("prompts") or ():
                    pc.setdefault(normalize_prompt(p), tool["call"])
                tool["prompt_calls"] = pc
            tools = [t for t in self._raw()
                     if not (t.get("name") == tool["name"] and self._mine(t))]
            tool.pop("retired", None)
            tools.append(tool)
            self._write(tools)

    def note_use(self, name, prompt, call):
        """Remember that PROMPT was answered by CALL on tool NAME."""
        with self._lock:
            tools = self._raw()
            for t in tools:
                if t.get("name") == name and self._mine(t):
                    if prompt and call:
                        key = normalize_prompt(prompt)
                        pc = dict(t.get("prompt_calls") or {})
                        old_call = t.get("call")
                        if old_call:
                            for existing in t.get("prompts") or ():
                                pc.setdefault(normalize_prompt(existing), old_call)
                        t["prompts"] = sorted(set(t.get("prompts", [])) | {key})
                        pc[key] = call
                        t["prompt_calls"] = pc
                        t["call"] = call
                    t["uses"] = t.get("uses", 0) + 1
            self._write(tools)

    def forget_prompt(self, prompt):
        """Stop answering PROMPT from the cache: the build it was noted in did not end as done."""
        key = normalize_prompt(prompt)
        with self._lock:
            tools, changed = self._raw(), False
            for t in tools:
                if self._mine(t):
                    prompts = t.get("prompts") or []
                    pc = t.get("prompt_calls") or {}
                    if key in prompts or key in pc:
                        t["prompts"] = [p for p in prompts if p != key]
                        if key in pc:
                            pc = dict(pc)
                            pc.pop(key, None)
                            t["prompt_calls"] = pc
                        changed = True
            if changed:
                self._write(tools)
        return changed

    def find_cached(self, prompt):
        key = normalize_prompt(prompt)
        for t in self.load():
            pc = t.get("prompt_calls") or {}
            if key in pc and pc[key]:
                out = dict(t)
                out["call"] = pc[key]
                return out
            if key in t.get("prompts", []) and t.get("call"):
                return t
        return None

    def _epoch_path(self):
        return self.path.with_name("epoch.txt")

    def epoch(self):
        """Time of the last reset; history before it is not shown."""
        try:
            return float(self._epoch_path().read_text())
        except (OSError, ValueError):
            return 0.0

    def clear(self):
        with self._lock:
            if self.path.exists():
                self.path.unlink()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._epoch_path().write_text(str(time.time()))

    def prelude(self):
        """Lisp source that defines every visible tool, in order."""
        return "\n".join(t["definition"] for t in self.load())


# --------------------------------------------------------------------------
# Model adapters: generate(system, user) -> {"text", "input_tokens", ...}
# --------------------------------------------------------------------------

def live_status():
    """Whether live mode can run, with a reason when it cannot.

    Supports Cerebras (default when ``CEREBRAS_API_KEY`` + ``openai`` are
    present) and the local Codex CLI (selected via ``GRAYGOO_PROVIDER=codex``
    or automatically when Cerebras is unavailable and ``codex`` is installed).
    Never reads or returns any API key value.
    """
    import importlib.util
    import os
    provider = (os.environ.get("GRAYGOO_PROVIDER") or "").strip().lower()

    def _codex_ok():
        try:
            import codex_client
            ok, info = codex_client.available()
            if ok:
                return {"available": True, "reason": "", "provider": "codex",
                        "model": "%s (Codex CLI)" % (codex_client.DEFAULT_MODEL or "codex-cli"),
                        "exe": info}
            return {"available": False, "reason": info, "provider": "codex"}
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "reason": str(exc), "provider": "codex"}

    if provider == "codex":
        return _codex_ok()

    missing_mod = None
    for mod in ("openai", "dotenv"):
        if importlib.util.find_spec(mod) is None:
            missing_mod = mod
            break
    has_key = False
    if missing_mod is None:
        has_key = bool(os.environ.get("CEREBRAS_API_KEY")
                       or os.environ.get("CEREBRAS"))
        if not has_key:
            try:
                for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
                    name = line.split("=", 1)[0].strip().upper()
                    if name in ("CEREBRAS_API_KEY", "CEREBRAS") and "=" in line \
                            and line.split("=", 1)[1].strip():
                        has_key = True
            except OSError:
                pass
    if missing_mod is None and has_key:
        return {"available": True, "reason": "", "provider": "cerebras",
                "model": "qwen-3.8-27b (Cerebras)"}

    if provider != "cerebras":
        codex_st = _codex_ok()
        if codex_st["available"]:
            return codex_st

    if missing_mod is not None:
        return {"available": False, "reason":
                "Python module '%s' missing: start the dashboard with "
                "`uv run python dashboard/server.py` (or install codex CLI)" % missing_mod}
    return {"available": False,
            "reason": "no CEREBRAS_API_KEY in the environment or .env"}


_TEMP = threading.local()     # per-thread sampling temperature override
BASE_TEMPERATURE = 0.0        # evidence_run --temperature sets this
_RETRY_WAITS = (3, 8, 20)    # seconds between retries of transient API errors


GATE = modelgate.GATE         # shared by every live call of this process


def _timed_out(exc):
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _with_retry(fn, tries=None):
    """Call FN through the shared gate; retry rate limits, overload and timeouts.

    A 429 lowers how many calls may run at once and holds every new call back
    for the wait the API asked for, so concurrent lanes slow down together
    instead of hammering the limit. A call that timed out is asked again at
    once. TRIES=1 makes a single attempt. Progress goes to ``_TEMP.notify``.
    """
    last = (len(_RETRY_WAITS) if tries is None else tries - 1)
    for i in range(last + 1):
        try:
            with GATE.slot():
                res = fn()
            GATE.succeeded()
            return res
        except Exception as exc:  # noqa: BLE001 - classified by modelgate
            if not modelgate.transient(exc) or i == last:
                raise
            limited = modelgate.rate_limited(exc)
            wait = 0.5 if (_timed_out(exc) and not limited) else \
                modelgate.retry_after(exc, _RETRY_WAITS[i])
            extra = {"rate_limited": True, "limit": GATE.throttled(wait),
                     "wait_s": round(wait, 1)} if limited else {}
            note = getattr(_TEMP, "notify", None)
            if note:
                note("The model API is busy (%s). Retrying in %gs (attempt %d of %d)..."
                     % (str(exc).lower().split(":")[0][:40] or "temporary error",
                        wait, i + 2, last + 1), **extra)
            time.sleep(wait)


def _usable(res):
    """A reply that has text and was not cut off by its token budget."""
    return bool((res.get("text") or "").strip()) and res.get("finish_reason") != "length"


def live_generate(system, user):
    status = live_status()
    if not status["available"]:
        raise RuntimeError("live mode unavailable: " + status["reason"])
    if status.get("provider") == "codex":
        import codex_client as backend_client
    else:
        import cerebras_client as backend_client
    temp = getattr(_TEMP, "value", None)
    temp = BASE_TEMPERATURE if temp is None else temp

    def call(effort, max_tokens, timeout=CALL_TIMEOUT_S, tries=None):
        # max_retries=0: the gate has to see every 429, not the SDK's silent retries
        shown = getattr(_TEMP, "images", None)
        return _with_retry(lambda: backend_client.generate(
            user, system=system, max_tokens=max_tokens, temperature=temp,
            reasoning_effort=effort, timeout=timeout, max_retries=0,
            **({"images": shown} if shown else {})), tries=tries)

    if not getattr(_TEMP, "deep", False):
        return call("none", getattr(_TEMP, "max_tokens", REPLY_TOKENS))
    effort = getattr(_TEMP, "effort", "low")       # deep: let the model think first
    effort = effort if effort in THINK_TOKENS else "low"
    budget = getattr(_TEMP, "think_tokens", None)
    if budget:
        # a repair: one short try. Thinking that has not answered in a few
        # seconds is running away, and the plain answer is the better use of time.
        try:
            res = call(effort, budget, THINK_REPAIR_TIMEOUT_S, tries=1)
        except Exception as exc:  # noqa: BLE001 - only a timeout falls through to the plain call
            if not _timed_out(exc):
                raise
            res = {"text": "", "finish_reason": "timeout",
                   "latency_ms": THINK_REPAIR_TIMEOUT_S * 1000.0}
    else:
        res = call(effort, THINK_TOKENS[effort], THINK_TIMEOUT_S)
    if _usable(res):
        res["thinking"] = effort
        return res
    if budget and getattr(_TEMP, "no_fallback", False):
        # A repair whose reasoning ran out. In the logs the plain call that used to follow
        # passed the tests 2 times in 33, at twice the price of a call; a reasoning that
        # did finish passed 14 times in 24. The attempt is given up and the function is
        # split instead, which was the next step anyway.
        res.update(text="", thinking=None, thinking_fallback=True, thinking_exhausted=True)
        res["reasoning_tokens"] = res.get("reasoning_tokens") or res.get("output_tokens")
        return res
    # The reasoning used the whole budget and left no complete answer. Ask
    # again without it: a plain answer now beats a second expensive silence.
    plain = call("none", getattr(_TEMP, "max_tokens", REPLY_TOKENS))
    for key in ("input_tokens", "output_tokens", "cost_usd", "latency_ms"):
        plain[key] = (plain.get(key) or 0) + (res.get(key) or 0)
    plain["thinking"], plain["thinking_fallback"] = None, True
    plain["reasoning_tokens"] = res.get("reasoning_tokens") or res.get("output_tokens")
    plain["reasoning"] = res.get("reasoning")
    return plain


def step_deps(steps):
    """For each plan step, the positions of the EARLIER steps its spec names.

    A plan is written in dependency order, so only an earlier step can be a
    dependency; a later name in a spec ("used by render-page") is not one.
    """
    names = [(x.get("name") or "").lower() for x in steps]
    return [[j for j in range(i) if names[j] and names[j] != names[i] and re.search(
        r"(?<![^\s('\"#])%s(?![^\s)\".,;:])" % re.escape(names[j]),
        x.get("spec") or "", re.I)] for i, x in enumerate(steps)]


# Extra scripted examples for the demo model. Each entry fires when ALL
# `words` appear in the goal and none of `not_words` do; `needs` names a
# saved tool it can compose (else a standalone `alt` definition is built).
def _sphere_hits(n):
    """Independent count of grid points inside the unit disc (exact)."""
    from fractions import Fraction as F
    c = 0
    for j in range(n):
        for i in range(n):
            x = F(3 * i, n - 1) - F(3, 2)
            y = F(3 * j, n - 1) - F(3, 2)
            if x * x + y * y <= 1:
                c += 1
    return c


DEMO_TOOLS = [
    {"name": "vec-dot", "words": ["vec-dot"], "not_words": [],
     "desc": "Dot product of two number lists",
     "definition": "(defun vec-dot (a b) (reduce #'+ (mapcar #'* a b)))",
     "tests": [("(vec-dot '(1 2 3) '(4 5 6))", "32"), ("(vec-dot '(1 0 0) '(0 1 0))", "0")],
     "call": "(vec-dot '(1 2 3) '(4 5 6))"},
    {"name": "vec-sub", "words": ["vec-sub"], "not_words": [],
     "desc": "Elementwise difference of two number lists",
     "definition": "(defun vec-sub (a b) (mapcar #'- a b))",
     "tests": [("(vec-sub '(5 7 9) '(1 2 3))", "(4 5 6)")],
     "call": "(vec-sub '(5 7 9) '(1 2 3))"},
    {"name": "ray-hits-sphere-p", "words": ["ray-hits-sphere-p"], "not_words": [],
     "desc": "True when a ray hits a sphere",
     "definition": ("(defun ray-hits-sphere-p (origin dir center radius) "
                    "(let* ((oc (vec-sub origin center)) (a (vec-dot dir dir)) "
                    "(b (* 2 (vec-dot oc dir))) "
                    "(c (- (vec-dot oc oc) (* radius radius)))) "
                    "(>= (- (* b b) (* 4 a c)) 0)))"),
     "tests": [("(ray-hits-sphere-p '(0 0 -5) '(0 0 1) '(0 0 0) 1)", "T"),
               ("(ray-hits-sphere-p '(0 3 -5) '(0 0 1) '(0 0 0) 1)", "NIL")],
     "call": "(ray-hits-sphere-p '(0 0 -5) '(0 0 1) '(0 0 0) 1)"},
    {"name": "render-sphere-ascii", "words": ["render-sphere-ascii"], "not_words": [],
     "desc": "ASCII picture of a unit sphere traced with ray-hits-sphere-p",
     "definition": ("(defun render-sphere-ascii (n) (let ((rows nil)) "
                    "(dotimes (j n) (let ((line (make-string n :initial-element #\\.))) "
                    "(dotimes (i n) (let ((x (- (* 3 (/ i (- n 1))) 3/2)) "
                    "(y (- (* 3 (/ j (- n 1))) 3/2))) "
                    "(when (ray-hits-sphere-p (list x y -5) '(0 0 1) '(0 0 0) 1) "
                    "(setf (char line i) #\\#)))) (push line rows))) "
                    "(format nil \"~{~a~^~%~}\" (nreverse rows))))"),
     "tests": [("(count #\\# (render-sphere-ascii 9))", str(_sphere_hits(9))),
               ("(length (render-sphere-ascii 9))", str(9 * 9 + 8))],
     "call": "(render-sphere-ascii 9)"},
    {"name": "factorial", "words": ["factorial"], "not_words": [],
     "desc": "Factorial of a non-negative integer",
     "definition": "(defun factorial (n) (if (<= n 1) 1 (* n (factorial (- n 1)))))",
     "tests": [("(factorial 5)", "120"), ("(factorial 0)", "1")],
     "call": "(factorial 6)"},
    {"name": "palindrome-p", "words": ["palindrome"], "not_words": [],
     "desc": "True when a string reads the same backwards",
     "definition": "(defun palindrome-p (s) (string= s (reverse s)))",
     "tests": [('(palindrome-p "racecar")', "T"), ('(palindrome-p "abc")', "NIL")],
     "call": '(palindrome-p "level")'},
    {"name": "list-max", "words": ["largest"], "not_words": [],
     "desc": "Largest number in a list",
     "definition": "(defun list-max (xs) (reduce #'max xs))",
     "tests": [("(list-max '(3 9 2))", "9"), ("(list-max '(-5 -2))", "-2")],
     "call": "(list-max '(4 17 8))"},
    {"name": "count-evens", "words": ["count", "even"], "not_words": [],
     "desc": "Count the even numbers in a list",
     "needs": "is-even",
     "definition": "(defun count-evens (xs) (length (remove-if-not #'is-even xs)))",
     "alt": "(defun count-evens (xs) (count-if #'evenp xs))",
     "tests": [("(count-evens '(1 2 3 4))", "2"), ("(count-evens nil)", "0")],
     "call": "(count-evens '(1 2 3 4 6))"},
    {"name": "is-even", "words": ["even"], "not_words": ["count"],
     "desc": "True when an integer is even",
     "definition": "(defun is-even (n) (evenp n))",
     "tests": [("(is-even 10)", "T"), ("(is-even 7)", "NIL")],
     "call": "(is-even 10)"},
]


def _demo_example(goal, have, build, user):
    """Scripted build/use for the DEMO_TOOLS table, else None."""
    for ex in DEMO_TOOLS:
        if not all(w in goal for w in ex["words"]):
            continue
        if any(w in goal for w in ex["not_words"]):
            continue
        if ex["name"] in have:
            return _fake({"action": "use", "call": ex["call"],
                          "why": "existing tool covers it"}, user)
        definition = ex["definition"]
        if ex.get("needs") and ex["needs"] not in have:
            definition = ex["alt"]
        build.update(
            name=ex["name"], description=ex["desc"], definition=definition,
            tests=[{"call": c, "expect": e} for c, e in ex["tests"]],
            call=ex["call"])
        return _fake(build, user)
    return None


def _demo_short(goal, have):
    """Quick-reuse answer for DEMO_TOOLS (tool already saved), else None."""
    for ex in DEMO_TOOLS:
        if ex["name"] in have and all(w in goal for w in ex["words"]) \
                and not any(w in goal for w in ex["not_words"]):
            return ex["call"]
    return None


def demo_generate(system, user):
    """Offline scripted model: canned tools, then composition/reuse."""
    goal = user.split("GOAL:", 1)[-1].split("\n", 1)[0].lower()
    have = set(re.findall(r"^TOOL (\S+)", user, re.M))
    if system == SHORT_SYSTEM:
        call = None
        if "sum-of-squares" in have and "sum" in goal and "square" in goal:
            call = "(sum-of-squares '(3 4 5))"
        elif "mean-of-squares" in have and "mean" in goal and "square" in goal:
            call = "(mean-of-squares '(2 4 6 8))"
        elif "square" in have and "square" in goal and "sum" not in goal \
                and "mean" not in goal:
            call = "(square 12)"
        elif "reverse-words" in have and "reverse" in goal:
            call = '(reverse-words "one two three")'
        elif _demo_short(goal, have):
            call = _demo_short(goal, have)
        if call:
            return _fake({"action": "use", "call": call}, user, system)
        return _fake({"action": "none"}, user, system)
    build = {"action": "build"}
    if "all planned helper tools are built" in user.lower() \
            and "render-sphere-ascii" in have:
        return _fake({"action": "use", "call": "(render-sphere-ascii 9)",
                      "why": "the ray tracer's top-level tool is ready"}, user)
    if ("ray tracer" in goal or "raytracer" in goal) \
            and "render-sphere-ascii" not in have:
        return _fake({"action": "plan", "steps": [
            {"name": "vec-dot", "spec": "vec-dot (a b): dot product of two number lists, e.g. (vec-dot '(1 2 3) '(4 5 6)) is 32"},
            {"name": "vec-sub", "spec": "vec-sub (a b): elementwise difference of two number lists"},
            {"name": "ray-hits-sphere-p", "spec": "ray-hits-sphere-p (origin dir center radius): true when the ray hits the sphere"},
            {"name": "render-sphere-ascii", "spec": "render-sphere-ascii (n): n by n picture of a unit sphere, one ray per cell"}]}, user)
    if "square" in goal and "sum" in goal:
        if "square" in have and "sum-of-squares" not in have:
            build.update(
                name="sum-of-squares",
                description="Sum of squares of a list of numbers",
                definition="(defun sum-of-squares (xs) "
                           "(reduce #'+ (mapcar #'square xs)))",
                tests=[{"call": "(sum-of-squares '(1 2 3))", "expect": "14"},
                       {"call": "(sum-of-squares nil)", "expect": "0"}],
                call="(sum-of-squares '(3 4 5))")
            return _fake(build, user)
        if "sum-of-squares" in have:
            return _fake({"action": "use", "call": "(sum-of-squares '(3 4 5))",
                          "why": "existing tool covers it"}, user)
    if "cube" in goal:
        fixed = "PREVIOUS ATTEMPT FAILED" in user
        build.update(
            name="cube", description="Cube a number",
            definition="(defun cube (x) (* x x x))" if fixed
            else "(defun cube (x) (* x x))",
            tests=[{"call": "(cube 3)", "expect": "27"},
                   {"call": "(cube -2)", "expect": "-8"}],
            call="(cube 4)")
        return _fake(build, user)
    if "mean" in goal and "square" in goal:
        if "mean-of-squares" in have:
            return _fake({"action": "use", "call": "(mean-of-squares '(2 4 6 8))",
                          "why": "existing tool covers it"}, user)
        if "sum-of-squares" in have:
            build.update(
                name="mean-of-squares",
                description="Mean of squares of a list of numbers",
                definition="(defun mean-of-squares (xs) "
                           "(/ (sum-of-squares xs) (length xs)))",
                tests=[{"call": "(mean-of-squares '(2 4))", "expect": "10"},
                       {"call": "(mean-of-squares '(3))", "expect": "9"}],
                call="(mean-of-squares '(2 4 6 8))")
        else:
            build.update(
                name="mean-of-squares",
                description="Mean of squares of a list of numbers",
                definition="(defun mean-of-squares (xs) (/ (reduce #'+ "
                           "(mapcar (lambda (x) (* x x)) xs)) (length xs)))",
                tests=[{"call": "(mean-of-squares '(2 4))", "expect": "10"},
                       {"call": "(mean-of-squares '(3))", "expect": "9"}],
                call="(mean-of-squares '(2 4 6 8))")
        return _fake(build, user)
    if "square" in goal and "sum" in goal and "square" not in have:
        build.update(
            name="sum-of-squares",
            description="Sum of squares of a list of numbers",
            definition="(defun sum-of-squares (xs) "
                       "(reduce #'+ (mapcar (lambda (x) (* x x)) xs)))",
            tests=[{"call": "(sum-of-squares '(1 2 3))", "expect": "14"},
                   {"call": "(sum-of-squares nil)", "expect": "0"}],
            call="(sum-of-squares '(3 4 5))")
        return _fake(build, user)
    if "square" in goal:
        if "square" in have:
            return _fake({"action": "use", "call": "(square 12)",
                          "why": "existing tool covers it"}, user)
        build.update(
            name="square", description="Square a number",
            definition="(defun square (x) (* x x))",
            tests=[{"call": "(square 5)", "expect": "25"},
                   {"call": "(square -3)", "expect": "9"}],
            call="(square 12)")
        return _fake(build, user)
    if "reverse" in goal:
        if "reverse-words" in have:
            return _fake({"action": "use",
                          "call": '(reverse-words "one two three")',
                          "why": "existing tool covers it"}, user)
        build.update(
            name="reverse-words", description="Reverse word order in a string",
            definition=(
                "(defun reverse-words (s) (let ((words nil) (start 0)) "
                "(loop for i from 0 to (length s) do "
                "(when (or (= i (length s)) (char= (char s i) #\\Space)) "
                "(when (> i start) (push (subseq s start i) words)) "
                "(setf start (1+ i)))) "
                "(format nil \"~{~a~^ ~}\" words)))"),
            tests=[{"call": '(reverse-words "a b c")', "expect": '"c b a"'}],
            call='(reverse-words "one two three")')
        return _fake(build, user)
    scripted = _demo_example(goal, have, build, user)
    if scripted:
        return scripted
    raise RuntimeError(
        "The demo model only knows the example chips (square, sum/mean of "
        "squares, cube, reverse words, factorial, palindrome, largest, "
        "even numbers). Switch to Live for any other prompt.")


def _fake(obj, user="", system=None):
    text = json.dumps(obj)
    # Demo mode has no tokenizer: estimate ~4 chars/token so the token
    # chart is meaningful. The UI labels these as estimates.
    system = SYSTEM_PROMPT if system is None else system
    return {"text": text, "input_tokens": (len(system) + len(user)) // 4,
            "output_tokens": len(text) // 4, "estimated": True,
            "cost_usd": 0.0, "latency_ms": 0.0, "model": "demo-script",
            "request_id": None, "finish_reason": "stop"}


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------

def _worker_fn(code):
    return workers.run_lisp(code, timeout_s=WORKER_TIMEOUT_S)


def _risk_fn(parsed):
    return risk.classify(parsed, {"effects": ["pure"]})


# Forms whose arguments are clauses, never data: nothing inside them is quoted.
_CLAUSE_HEADS = frozenset({
    "cond", "case", "ccase", "ecase", "typecase", "etypecase", "handler-case",
    "handler-bind", "restart-case", "do", "do*"})
# Forms whose FIRST argument is a binding or lambda list (not data).
_BIND_HEADS = frozenset({
    "let", "let*", "flet", "labels", "macrolet", "symbol-macrolet",
    "destructuring-bind", "multiple-value-bind", "dolist", "dotimes",
    "with-slots", "defun", "defmacro", "lambda"})
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?(?![^\s()])")
_SYM_RE = re.compile(r"[^\s()\"';]+")
_SPACE_RE = re.compile(r"\s*")


def _head_of(text, i):
    """Classify the first element of the list whose ``(`` is just before I.

    Returns ``(kind, head, end)``: kind is ``str``, ``num``, ``list`` (a nested
    or quoted list), ``sym`` (HEAD is the lower-cased symbol, END is the index
    just past it) or None for an empty list.
    """
    j = _SPACE_RE.match(text, i).end()
    if text.startswith('"', j):
        return "str", None, j
    if text.startswith("(", j) or text.startswith("'(", j):
        return "list", None, j
    if _NUM_RE.match(text, j):
        return "num", None, j
    m = _SYM_RE.match(text, j)
    if m:
        return "sym", m.group(0).lower(), m.end()
    return None, None, j


def quote_literals(text):
    """Quote list data that the model wrote without a quote mark.

    ``(3 4 5)`` becomes ``'(3 4 5)``, since Lisp would read it as a call of 3.
    An argument list whose first element is a string, number or list, such as
    ``(("users" ()))`` or ``('(1 "a"))``, is data too and is quoted, with its
    inner quote marks stripped. Lists already quoted, ``nil``, and code such as
    ``(f (g x))`` stay as written. Binding and clause forms (``let``, ``cond``,
    lambda lists) are never touched, and strings and ``#\\x`` characters are
    copied verbatim.
    """
    out, i, n = [], 0, len(text)
    depth, qdepth = 0, None
    frames = []          # one (kind, head, end, start) per open "("
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if c == "#" and text[i + 1:i + 2] == "\\":
            out.append(text[i:i + 3])           # character literal, e.g. #\(
            i += 3
            continue
        if c == "'" and qdepth is not None and text[i + 1:i + 2] == "(":
            i += 1                 # nested quote inside quoted data: (a '(b)) -> (a (b))
            continue
        if c == "(":
            kind, head, end = _head_of(text, i + 1)
            enc_kind, enc_head, enc_end, enc_start = \
                frames[-1] if frames else (None, None, 0, 0)
            is_sym = enc_kind == "sym"
            if is_sym:
                # a direct argument of a clause or binding form is never data
                first_arg = text[enc_end:i].strip() == ""
                skip = enc_head in _CLAUSE_HEADS or \
                    (enc_head in _BIND_HEADS and first_arg)
            else:
                # a clause or binding list itself, e.g. ((1 2) "low") in a case
                gp_kind, gp_head, gp_end, _ = \
                    frames[-2] if len(frames) > 1 else (None, None, 0, 0)
                skip = gp_kind == "sym" and (
                    gp_head in _CLAUSE_HEADS or
                    (gp_head in _BIND_HEADS and
                     text[gp_end:enc_start].strip() == ""))
            if out and out[-1].endswith("'") and qdepth is None and \
                    not (len(out) > 1 and out[-2] == "#"):   # not #'(lambda ...)
                qdepth = depth
            elif qdepth is None and text.startswith("(quote ", i):
                qdepth = depth
            elif qdepth is None and not skip and (
                    kind == "num" or (is_sym and kind in ("str", "list"))):
                out.append("'")
                qdepth = depth
            depth += 1
            frames.append((kind, head, end, i))
        elif c == ")":
            depth -= 1
            if frames:
                frames.pop()
            if qdepth is not None and depth == qdepth:
                qdepth = None
        out.append(c)
        i += 1
    return "".join(out)


def complete_parens(text, max_missing=3):
    """Append up to MAX_MISSING ``)`` when TEXT has unclosed ``(``.

    Models often drop a trailing paren and cannot find it when asked to
    repair. Returns TEXT unchanged if balanced, over-closed, or too far off.
    Strings and ``;`` comments are skipped. The tests still judge behaviour.
    """
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == ";":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "#" and text[i + 1:i + 2] == "\\":
            i += 2
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return text
        i += 1
    if 0 < depth <= max_missing:
        return text + ")" * depth
    return text


def lisp_hint(detail):
    """Targeted advice for common Lisp slips, from the failing-test detail."""
    return " ".join(adv for _, adv in orc.lisp_hints(detail))


def _split_top(inner):
    """Split the inside of a Lisp form into its top-level argument strings."""
    args, depth, i, start, n = [], 0, 0, None, len(inner)
    while i < n:
        c = inner[i]
        if c.isspace() and depth == 0:
            if start is not None:
                args.append(inner[start:i]); start = None
            i += 1
            continue
        if start is None:
            start = i
        if c == '"':
            i += 1
            while i < n and inner[i] != '"':
                i += 2 if inner[i] == "\\" else 1
        elif c == "#" and inner[i + 1:i + 2] == "\\":
            i += 2
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    if start is not None:
        args.append(inner[start:])
    return args


def _form_end(text, open_idx):
    """Index of the ``)`` matching the ``(`` at OPEN_IDX, or -1."""
    depth, i, n = 0, open_idx, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "#" and text[i + 1:i + 2] == "\\":
            i += 2
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def fix_setf(text):
    """Flatten the SETF slip ``(setf a X (b Y))`` into ``(setf a X b Y)``.

    A SETF with an odd number of arguments whose last argument is a two-element
    list headed by a symbol is the model wrapping a place/value pair in
    parentheses; flattening it keeps the intended sequential assignment.
    """
    out, i = [], 0
    for m in re.finditer(r"\(setf\s", text, re.I):
        if m.start() < i:
            continue                      # inside a form already rewritten
        end = _form_end(text, m.start())
        if end < 0:
            continue
        inner = text[m.start() + len("(setf "):end]
        args = _split_top(inner)
        if len(args) % 2 == 1 and len(args) >= 3 and args[-1].startswith("("):
            last_end = _form_end(args[-1], 0)
            parts = _split_top(args[-1][1:last_end]) if last_end > 0 else []
            if last_end == len(args[-1]) - 1 and len(parts) == 2 and \
                    re.match(r"^[A-Za-z*+%-][\w*+%-]*$", parts[0]):
                args = args[:-1] + parts
                out.append((m.start(), end, "(setf " + " ".join(args) + ")"))
                i = end + 1
    for start, end, repl in reversed(out):
        text = text[:start] + repl + text[end + 1:]
    return text


_EG_RE = re.compile(r"e\.g\.\s*\(")


def _quote_spec_examples(spec):
    """Quote the call in each ``e.g. <call> => <value>`` example of a spec.

    Only the call is touched, and only when it is a call (its head is a
    symbol). The rest of the spec text is left exactly as written.
    """
    out, pos = [], 0
    for m in _EG_RE.finditer(spec):
        start = m.end() - 1                     # index of the example's "("
        if start < pos:
            continue
        end = _form_end(spec, start)
        if end < 0 or not re.match(r"\s*=>", spec[end + 1:]):
            continue
        call = spec[start:end + 1]
        if _head_of(call, 1)[0] != "sym":
            continue
        fixed = quote_literals(call)
        if fixed != call:
            out.append(spec[pos:start])
            out.append(fixed)
            pos = end + 1
    out.append(spec[pos:])
    return "".join(out)


def balance_call(call, definition):
    """Put back the ``)`` a model dropped inside nested data in a test call.

    ``(db-insert '(("users" (("bob" "x"))) "users" '("a"))`` is one paren
    short, and the model repeats the slip when asked to recount. The missing
    paren is restored only when exactly one placement makes the call pass as
    many arguments as the tool's ``defun`` takes; otherwise CALL is returned
    unchanged and validation reports it. Tools with ``&optional``/``&rest``
    parameters are left alone, since their argument count proves nothing.
    """
    m = re.match(r"\s*\(defun\s+(\S+)\s+\(([^)]*)\)", definition or "")
    if not m or "&" in m.group(2):
        return call
    name, argc = m.group(1).lower(), len(m.group(2).split())
    closes, depth, i, n = [], 0, 0, len(call)
    while i < n:                                  # ")" positions outside strings
        c = call[i]
        if c == '"':
            i += 1
            while i < n and call[i] != '"':
                i += 2 if call[i] == "\\" else 1
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            closes.append(i)
        i += 1
    if depth not in (1, 2) or not closes:
        return call
    found = set()
    for p in closes:
        cand = call[:p + 1] + ")" * depth + call[p + 1:]
        try:
            form = s_expr.parse(cand)
        except s_expr.SExprError:
            continue
        if isinstance(form, list) and len(form) == argc + 1 and \
                str(form[0]).lower() == name:
            found.add(cand)
    return found.pop() if len(found) == 1 else call


_STR_LIT = re.compile(r'"(?:[^"\\]|\\.)*"')


def _fix_string_escapes(literal):
    """One string literal with ``\\n`` turned into a line break and ``\\t`` into a space."""
    out, i, n = [], 0, len(literal)
    while i < n:
        c = literal[i]
        if c == "\\" and i + 1 < n:
            nxt = literal[i + 1]
            out.append("\n" if nxt == "n" else " " if nxt == "t" else c + nxt)
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def newline_escapes(text):
    """Turn ``\\n`` inside string literals into a real line break.

    Lisp has no ``\\n`` escape: it reads as the letter n, so a page built from
    such strings shows stray n characters all over (the screenshot check found
    exactly that, 38 of them in one saved page). A model that writes it always
    means a newline. An escaped backslash (``\\\\``) is left alone.
    """
    return _STR_LIT.sub(lambda m: _fix_string_escapes(m.group(0)), text)


def quote_bare_string(expect):
    """Wrap an expected value in quotes when it can only be an unquoted string.

    A printed Lisp value is exactly one datum. ``[ ] 1. Buy milk`` or
    ``No tasks.`` is several bare words, so the model meant the string.
    """
    text = expect.strip()
    if not text or text[0] in "\"('#:" or text.upper() in ("T", "NIL"):
        return expect
    if " " not in text:
        return expect
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


def one_line(printed):
    """A printed value on one line: line breaks INSIDE strings become a visible
    ``\\n``; layout whitespace between elements becomes one space."""
    out, in_str, i, n = [], False, 0, len(printed)
    while i < n:
        c = printed[i]
        if in_str:
            if c == "\\" and i + 1 < n:
                out.append(printed[i:i + 2])
                i += 2
                continue
            if c == '"':
                in_str = False
            out.append("\\n" if c == "\n" else c)
        elif c == '"':
            in_str = True
            out.append(c)
        elif c in " \t\r\n":
            if out and out[-1] != " ":
                out.append(" ")
        else:
            out.append(c)
        i += 1
    return "".join(out).strip()


def _paren_depth(text):
    """Open minus closed parentheses in TEXT, ignoring strings and character literals."""
    depth, i, n = 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "#" and text[i + 1:i + 2] == "\\":
            i += 2
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    return depth


def balance_let_call(call, definition):
    """Rebalance ``(let ((r (TOOL arg ...))) BODY)`` when the parens after the arguments are off.

    After deeply nested state data a model miscounts the run of ``)`` that has
    to close the data, the call, the binding and the binding list, and it
    miscounts again when told to recount. The tool's ``defun`` says how many
    arguments it takes, so they are read one whole form at a time; then exactly
    three ``)`` close the call, the binding and the binding list, and the end of
    the form is closed or trimmed to balance. Only an UNBALANCED call of this
    exact shape is touched, and only if the result reads as that shape.
    """
    m = re.match(r"\s*\(defun\s+(\S+)\s+\(([^)]*)\)", definition or "")
    if not m or "&" in m.group(2) or _paren_depth(call) == 0:
        return call
    name, argc = m.group(1), len(m.group(2).split())
    head = re.match(r"\s*\(let\*?\s*\(\(\s*[^\s()]+\s+\(%s(?=[\s)])" % re.escape(name),
                    call, re.I)
    if not head:
        return call
    i, n = head.end(), len(call)
    for _ in range(argc):
        while i < n and call[i].isspace():
            i += 1
        j = i
        while j < n and call[j] in "'`":
            j += 1
        if j >= n:
            return call
        if call[j] == "(":
            end = _form_end(call, j)
            if end < 0:
                return call
            i = end + 1
        elif call[j] == '"':
            k = j + 1
            while k < n and call[k] != '"':
                k += 2 if call[k] == "\\" else 1
            if k >= n:
                return call
            i = k + 1
        else:
            k = j
            while k < n and not call[k].isspace() and call[k] not in "()":
                k += 1
            if k == j:
                return call                  # a ")" where an argument should be
            i = k
    args_end = i
    while i < n and (call[i] == ")" or call[i].isspace()):
        i += 1
    if not call[i:].strip():
        return call
    fixed = call[:args_end] + "))) " + call[i:]
    depth = _paren_depth(fixed)
    if 0 < depth <= 3:
        fixed += ")" * depth
    elif depth < 0:
        fixed = trim_surplus_parens(fixed)
    try:
        form = s_expr.parse(fixed)
    except s_expr.SExprError:
        return call
    try:
        bound = form[1][0][1]
        ok = str(form[0]).lower() in ("let", "let*") and len(form) >= 3 and \
            len(form[1]) == 1 and str(bound[0]).lower() == name.lower() and \
            len(bound) == argc + 1
    except (IndexError, TypeError):
        ok = False
    return fixed if ok else call


def error_cause(err):
    """The part of a worker error that says what is wrong, on one line.

    SBCL reports a function that does not compile as "Execution of a form
    compiled with errors", then prints the whole form, and only then the
    cause. Cut to a line, the model saw the form and never the cause.
    """
    text = (err or "failed").split("--- backtrace ---")[0]
    if "Compile-time error:" in text:
        cause = text.split("Compile-time error:", 1)[1]
        cause = cause.replace("Use\n*BREAK-ON-SIGNALS* to intercept.", "").replace(
            "Use *BREAK-ON-SIGNALS* to intercept.", "")
        return "does not compile: " + " ".join(cause.split())
    return " ".join(text.split())


def unchanged_state(expect, call, name, state_at):
    """Mark an expected response whose ``:state`` equals the state passed IN.

    The contract lets a handler leave ``:state`` out when nothing changed, but
    models still write it into the expected value. ``:state S`` becomes
    ``:state-unchanged S``, which the checker accepts with or without the key.
    """
    try:
        want = s_expr.parse(expect)
        form = s_expr.parse(call)
    except s_expr.SExprError:
        return expect
    if not (isinstance(want, list) and want and want[0] == ":status" and ":state" in want
            and isinstance(form, list) and str(form[0]).lower() == name
            and len(form) > state_at + 1):
        return expect
    arg, at = form[state_at + 1], want.index(":state")
    given = arg[1] if isinstance(arg, list) and len(arg) == 2 and arg[0] == "quote" else None
    nil = lambda x: [] if isinstance(x, str) and not isinstance(x, s_expr.SString) \
        and x.lower() == "nil" else ([nil(y) for y in x] if isinstance(x, list) else x)
    if given is None or at + 1 >= len(want) or nil(want[at + 1]) != nil(given):
        return expect
    try:
        return webkit.data_source(want[:at] + [":state-unchanged"] + want[at + 1:])
    except ValueError:
        return expect


def trim_surplus_parens(text):
    """Drop extra ``)`` after the end of the one top-level form.

    ``(defun f (x) x))`` cannot be read at all, so the model only ever hears
    "unexpected ')'". Without the surplus the compiler reads the code and can
    name the real mistake. Anything other than stray ``)`` after the form is
    left for validation to report.
    """
    start = text.find("(")
    if start < 0:
        return text
    end = _form_end(text, start)
    rest = text[end + 1:] if end >= 0 else ""
    if end >= 0 and rest.strip() and not rest.replace(")", "").strip():
        return text[:end + 1]
    return text


def _usable_test(t, name):
    """A test the harness can run: one Lisp form that calls the tool NAME."""
    if not (isinstance(t, dict) and isinstance(t.get("call"), str)):
        return False
    try:
        form = s_expr.parse(t["call"])
    except s_expr.SExprError:
        return False
    return isinstance(form, list) and bool(form) and bool(re.search(
        r"(?<![^\s('])%s(?![^\s)])" % re.escape(name), t["call"], re.I))


def unescape_quotes(text):
    """An expected value whose every quote mark carries a backslash, without them.

    The model sometimes escapes a value twice, so its test expects the text
    (:output \\"Saved\\") with the backslashes in it. Lisp then reads no strings
    at all, the parentheses inside them count as code, and the value is rejected
    as unbalanced (three functions of live build ae7bcff4ac). When no quote mark
    is left unescaped the backslashes cannot have been meant.
    """
    if not isinstance(text, str) or '\\"' not in text:
        return text
    if '"' in text.replace('\\"', ""):
        return text                      # a real string is in there: leave it alone
    return text.replace('\\"', '"')


def normalize_plan(plan):
    """Balance and quote every call in a build/use plan, in place.

    ``plan["auto_fixes"]`` lists the repairs that changed something (for the
    session log; it tells us which model slips are common enough to matter).
    """
    fixes = []

    def step(name, fn, text):
        out = fn(text)
        if out != text and name not in fixes:
            fixes.append(name)
        return out

    if isinstance(plan.get("definition"), str):
        d = step("trimmed-surplus-paren", trim_surplus_parens, plan["definition"])
        d = step("completed-missing-paren", complete_parens, d)
        d = step("newline-escape-in-string", newline_escapes, d)
        d = step("css-rule-commas", lispstyle.fix_css_commas, d)
        # "width:100%%" is a habit from printf: here it reaches the page as it stands
        d = step("doubled-percent", lambda x: _STR_LIT.sub(
            lambda m: re.sub(r"(\d)%%", r"\1%", m.group(0)), x), d)
        d = step("flattened-setf", fix_setf, d)
        d = step("let-to-let-star", lispstyle.let_to_let_star, d)
        if plan.get("action") == "build":
            # every tool states its own interface, even when the model forgot
            d = step("added-docstring",
                     lambda x: lispstyle.ensure_docstring(x, plan.get("description")), d)
        plan["definition"] = d
    defn = plan.get("definition") if isinstance(plan.get("definition"), str) else ""

    parts = lispstyle.defun_parts(defn) if defn else None
    state_at = parts[1].index("state") if parts and "state" in parts[1] else None

    def fix_call(text):
        text = step("rebalanced-let-around-call", lambda x: balance_let_call(x, defn), text)
        text = step("restored-paren-in-call", lambda x: balance_call(x, defn), text)
        text = step("trimmed-surplus-paren-in-call", trim_surplus_parens, text)
        text = step("quoted-data-list", quote_literals, text)
        if state_at is not None:
            # the STATE argument is ONE list of (name rows) tables
            text = step("nested-state-data", lambda x: webkit.fix_state_args(
                x, parts[0], state_at, len(parts[1])), text)
        return text

    for t in plan.get("tests") or []:
        if isinstance(t, dict) and isinstance(t.get("expect"), str):
            e = step("unescaped-quotes-in-expected-value", unescape_quotes, t["expect"])
            e = step("quoted-bare-expected-string", quote_bare_string, e)
            e = step("newline-escape-in-expected-string", newline_escapes, e)
            e = step("trimmed-surplus-paren-in-expected-value", trim_surplus_parens, e)
            t["expect"] = step("completed-paren-in-expected-value", complete_parens, e)

    if isinstance(plan.get("call"), str):
        plan["call"] = fix_call(plan["call"])
    for t in plan.get("tests") or []:
        if isinstance(t, dict) and isinstance(t.get("call"), str):
            t["call"] = fix_call(t["call"])
            if state_at is not None and isinstance(t.get("expect"), str):
                t["expect"] = step("unchanged-state-in-expected-response",
                                   lambda x: unchanged_state(x, t["call"], parts[0], state_at),
                                   t["expect"])
    # Tests that are prose or call some other (often non-existent) function are
    # dropped when usable tests remain: one bad extra test must not cost a
    # whole repair round. With none left, validation reports the problem.
    if plan.get("action") == "build" and isinstance(plan.get("name"), str) and \
            isinstance(plan.get("tests"), list):
        usable = [t for t in plan["tests"] if _usable_test(t, plan["name"])]
        if usable and len(usable) < len(plan["tests"]):
            plan["dropped_tests"] = [t.get("call") if isinstance(t, dict) else str(t)
                                     for t in plan["tests"] if t not in usable]
            plan["tests"] = usable
            fixes.append("dropped-unusable-test")
    for item in plan.get("steps") or []:
        if isinstance(item, dict) and isinstance(item.get("spec"), str):
            item["spec"] = step("quoted-spec-example", _quote_spec_examples, item["spec"])
            sig = re.match(r"\s*\(\s*([^\s()]+)((?:\s+[^\s()]+)*)\s*\)", item["spec"])
            names = sig.group(2).split() if sig else []
            if "state" in names:
                item["spec"] = step(
                    "nested-state-data",
                    lambda x: webkit.fix_state_args(x, sig.group(1), names.index("state")),
                    item["spec"])
    if fixes:
        plan["auto_fixes"] = fixes
    return plan


class BudgetExhausted(RuntimeError):
    """The session reached a limit of its own: model calls, spend or time."""

    def __init__(self, message, limit=None):
        super().__init__(message)
        self.limit = limit              # plain words for the report, e.g. "the spend limit of $0.40"


class Cancelled(RuntimeError):
    """The user stopped the session."""


class BadReply(ValueError):
    """The model's reply was not usable JSON even after the retries."""


def _loads_tolerant(raw):
    """``json.loads`` plus repairs for the slips real models make.

    Tried in order: the text as is, then a closing quote the model forgot just
    before a ``}`` or ``]`` (it wrote ``"expect":"(1 2)}`` ). Only a result that
    parses to an object is accepted. A reply that was CUT OFF is not patched
    here: its content is incomplete, so it must be asked for again.
    """
    try:
        return json.loads(raw)
    except ValueError as exc:
        first = exc
    try:
        data = json.loads(raw, strict=False)     # literal newlines or tabs in a string
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    closers = [i for i, c in enumerate(raw) if c in "}]"]
    for p in reversed(closers[-80:]):
        try:
            data = json.loads(raw[:p] + '"' + raw[p:])
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    raise first


def extract_json(text):
    """Pull the first JSON object out of model text, repairing small slips."""
    if not isinstance(text, str):
        raise ValueError("empty model reply")
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    try:
        return _extract_balanced(text, start)
    except ValueError as exc:
        end = text.rfind("}")
        raw = text[start:end + 1] if end > start else text[start:]
        try:
            data = _loads_tolerant(raw.rstrip().rstrip("`").rstrip())
        except ValueError:
            raise exc
        if not isinstance(data, dict):
            raise exc
        return data


def _extract_balanced(text, start):
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise ValueError("unterminated JSON object")


# A plain call sampled above temperature 0 sometimes answers with NOTHING (one
# token, then stop): 17 times in the logs, every one at 0.4-0.8, never at 0. So
# only thinking calls and the "identical candidate" retry still sample. A retry
# after unreadable JSON gets a changed prompt, which changes the answer by
# itself, and an empty reply is simply asked again at 0.
JSON_RETRY_TEMPS = (0.0, 0.4)
MAX_DEFINITION_CHARS = 7000       # a longer function is cut off, slow and breaks JSON


def validate_build(plan, frozen=None):
    """Return an error string for a malformed build plan, else None."""
    name = plan.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return "name must be lowercase kebab-case"
    definition = plan.get("definition")
    if not isinstance(definition, str) or not definition.strip():
        return "definition missing"
    if len(definition) > MAX_DEFINITION_CHARS:
        return ("the definition is %d characters long: keep it under %d by moving parts into "
                "helper functions, or by shortening the CSS (fewer rules, no repeated values)"
                % (len(definition), MAX_DEFINITION_CHARS))
    for problem in lispstyle.purity_problems(definition):
        return "not a pure function: " + problem
    for problem in lispstyle.case_problems(definition):
        return problem
    for problem in lispstyle.escape_problems(definition):
        return "unescaped text in HTML: " + problem
    for problem in lispstyle.security_problems(name, plan.get("description"), definition):
        return "unsafe secret comparison: " + problem
    tests = plan.get("tests")
    if not isinstance(tests, list) or not tests:
        return "at least one test required"
    for t in tests:
        if not (isinstance(t, dict) and isinstance(t.get("call"), str)
                and isinstance(t.get("expect"), str)):
            return "each test needs string 'call' and 'expect'"
    seen = {}
    for t in tests:
        prev = seen.setdefault(t["call"], t["expect"])
        if prev != t["expect"]:
            return ("SPEC_INCONSISTENT: the same call %s has two different "
                    "expected values (%s and %s)" % (t["call"], prev, t["expect"]))
        if frozen and t["call"] in frozen and frozen[t["call"]] != t["expect"]:
            return ("SPEC_INCONSISTENT: the expected value for %s is frozen as "
                    "%s (verified earlier); do not change it"
                    % (t["call"], frozen[t["call"]]))
    for t in tests:
        if "#" in re.sub(r'"(?:[^"\\]|\\.)*"', '""', t["expect"]):
            return ("expected values cannot contain '#': write plain lists like "
                    "(0 0 -5), not #(0 0 -5) vectors or other reader syntax")
    for t in tests:
        bare = re.sub(r'"(?:[^"\\]|\\.)*"', '""', t["expect"])
        if bare.count("(") != bare.count(")"):
            return ("expected value %s has unbalanced parentheses (%d opening, %d "
                    "closing); write the whole printed result"
                    % (t["expect"], bare.count("("), bare.count(")")))
    for t in tests:
        if t["call"].count("(") != t["call"].count(")") and '"' not in \
                re.sub(r'"(?:[^"\\]|\\.)*"', "", t["call"]):
            bare = re.sub(r'"(?:[^"\\]|\\.)*"', "", t["call"])
            if bare.count("(") != bare.count(")"):
                return ("test call %s has unbalanced parentheses (%d opening, %d "
                        "closing); count them and resend every test call balanced"
                        % (t["call"], bare.count("("), bare.count(")")))
        try:
            call_form = s_expr.parse(t["call"])
        except s_expr.SExprError:
            call_form = None
        if not (isinstance(call_form, list) and call_form):
            return ("test call %s must be exactly one Lisp call such as (%s ...), "
                    "with no prose or second form" % (t["call"], name))
        if not re.search(r"(?<![^\s('])%s(?![^\s)])" % re.escape(name),
                         t["call"], re.I):
            return ("test call %s does not call the tool %s; every test must call "
                    "%s" % (t["call"], name, name))
    if not isinstance(plan.get("call"), str):
        return "call missing"
    try:
        form = s_expr.parse(definition)
    except s_expr.SExprError as exc:
        return "definition does not parse as one form: %s" % exc
    if not isinstance(form, list) or not form or form[0] != "defun":
        return "definition must be a single (defun ...) form"
    return None


def candidate_text(plan):
    return ("(candidate (:target %s) (:parent 0) (:definition (%s)))"
            % (plan["name"], plan["definition"]))


# -- capability gaps: what the pure-Lisp sandbox cannot do, read from the goal --
# (need, instead, pattern). Patterns are whole-word and case-insensitive; the
# misspellings listed are the ones seen in real prompts.
_CAPABILITY_RULES = [
    ("database",
     "the app's STATE value; the harness saves it in SQLite between requests "
     "when the project is mounted, and you choose what it holds",
     re.compile(r"\b(?:sqlite\d?|sql\s*-?\s*lite|sqllite|sqlight|postgres(?:ql)?|"
                r"mysql|mariadb|data ?bas\w*|databse|sql|persist\w*)\b", re.I)),
    ("command line",
     "a pure (handle-command args state now) function; the harness runs it for "
     "each command the user types (Run a command, or mount.py --shell)",
     re.compile(r"\b(?:cli|tui|command[- ]?line|terminal|console (?:app|tool|program)|"
                r"text (?:ui|interface|user interface)|shell (?:app|tool)|"
                r"interactive (?:prompt|menu))\b", re.I)),
    ("web server",
     "a pure (handle-request request state) function; the harness mounts it "
     "on a port (Run server) and calls it for every request",
     re.compile(r"\b(?:ssr|server[- ]side\w*|(?:web|http|api) ?servers?|http ?requests?|"
                r"(?:api|rest|http|web|server)\s+endpoints?|"
                r"endpoints?\s+(?:for|that|to)\s+(?:the\s+)?(?:api|web|site|server|browsers?|clients?|users?)|"
                r"(?:web|http|url|api)\s+routes?|websites?|web ?sites?|blogs?|"
                r"web ?apps?|web ?pages?|served\s+(?:to|in)\s+(?:a\s+|the\s+)?browsers?)\b", re.I)),
    ("login security",
     "no vetted password hashing in the sandbox, so the app is not safe for real accounts",
     re.compile(r"\b(?:log-?\s?ins?|sign-?\s?ins?|auth|authent\w*|authori[sz]\w*|"
                r"passwords?|passwd|credentials?|security|"
                r"sucurity|secuirty|securty|sercurity|sessions?|encrypt\w*|"
                r"decrypt\w*|cryptograph\w*|bcrypt|argon2|scrypt|pbkdf2)\b", re.I)),
    ("file system",
     "no file access in the sandbox",
     re.compile(r"\b(?:(?:read|reads|write|writes|save|saves|load|loads|open|opens|store|stores)"
                r"\s+(?:\w+\s+){0,3}?(?:files?|disk|folders?|director(?:y|ies))|"
                r"(?:to|on|from)\s+(?:a\s+|the\s+)?(?:disk|file|filesystem|file system))\b", re.I)),
    ("network connection",
     "no network access in the sandbox",
     re.compile(r"\b(?:networks?|networking|internet|downloads?|downloading|downloaded|"
                r"scrap(?:e|es|ed|ing)|web ?requests?|"
                r"fetch(?:es|ing)?\s+(?:from|over|data|(?:a|the)\s+(?:url|page|web|site|remote|api))|"
                r"(?:call|calls|calling|query|queries|querying)\s+(?:an?\s+|the\s+|external\s+|remote\s+)?"
                r"(?:api|apis|web ?services?)|api\s+calls?)\b", re.I)),
]


# What the model is told about an app has three separate parts, so that a result
# can say which of them it had (see Session.harness and autonomy experiments):
#   PLATFORM  the interface of the harness: what is called, with what, and what must
#             come back. Without it nothing can be mounted; it prescribes no design.
#   ADVICE    engineered guidance on how to build well. It was written by hand from
#             failed builds, so it is harness knowledge, not something the model learned.
#   KIT       helper functions the harness supplies ready-made (webkit.py).
# The request/response contract of a mounted app (kept in step with mount.py).
WEB_PLATFORM = (
    "WEB APP CONTRACT - the harness mounts the app on a port; you write only "
    "pure functions. The top-level tool MUST be (handle-request request state). "
    "REQUEST is a plist: (:method \"GET\" :path \"/notes\" :query ((\"k\" \"v\")) "
    ":form ((\"text\" \"Hello\")) :cookies ((\"seen\" \"abc\")) :now 1791560000 "
    ":nonce \"9f2c41aa\"). Read it with (getf request :path) and "
    "(second (assoc \"text\" (getf request :form) :test #'string=)). "
    "STATE is the app's whole data, a list of tables such as "
    "'((\"notes\" ((\"Hello\" \"text\"))) (\"tags\" ())); it is "
    "NIL on the very first request unless you also build a zero-argument tool "
    "initial-state. The harness saves the state you return in SQLite and "
    "passes it back on the next request. "
    "RETURN a plist: (:status 200 :headers ((\"Content-Type\" \"text/html\")) "
    ":body \"<html>...</html>\" :state new-state). Leave :state out when "
    "nothing changed. Redirect with :status 303 and a (\"Location\" \"/\") "
    "header; set a cookie with a (\"Set-Cookie\" \"seen=VALUE; HttpOnly; Path=/\") "
    "header. "
    "Stay pure: take the time from :now and randomness (for example a session "
    "id) from :nonce. "
    "TESTS and examples of pages never expect a whole page: "
    "give the expected response as a plist with only what matters, such as "
    "(page-fn request state) => (:status 200 :body \"...Hello...\") where "
    "... matches any text, or (:status 303 :headers ((\"Location\" "
    "\"/notes\"))). "
)
WEB_ADVICE = (
    "A page that lists items also "
    "shows the form to add one and links to the other pages; a POST handler "
    "refuses empty required fields; pages put what the stylesheet function returns in "
    "<head>: bare CSS goes inside a <style> tag, but a result that already holds "
    "tags (<style>, <script>, <link>) is inserted as it is, never wrapped again. "
    "Keep handle-request small: it only routes on method and path to other "
    "tools, each of which is (request state) -> response plist or a helper. "
)
WEB_ADVICE_KIT = (
    "Wrap EVERY piece of stored or submitted text in "
    "(html-escape ...) before it goes into HTML. "
)
WEB_ADVICE_NO_KIT = (
    "Escape every piece of stored or submitted text before it goes into HTML. "
)
# Login is advice as well, and it is said only when the goal or the project asks
# for login (see app_contract). The kit sentence names the kit's helpers.
WEB_LOGIN_KIT = (
    "Passwords are never stored or compared as plain text: a user is a "
    "(name salt hash) row made with hash-password and checked with "
    "password-matches-p, and initial-state seeds one user named demo whose "
    "password is demo so the app can be tried. "
)
WEB_LOGIN_NO_KIT = (
    "Passwords are never stored or compared as plain text, and initial-state "
    "seeds one user named demo whose password is demo so the app can be tried. "
)
NO_KIT_NOTE = ("No helper functions are supplied: every helper you call must be one "
               "you build as its own tool. ")


CLI_PLATFORM = (
    "COMMAND-LINE APP CONTRACT - the harness runs the app; you write only pure "
    "functions. The top-level tool MUST be (handle-command args state now). ARGS "
    "is the list of words the user typed, e.g. '(\"put\" \"blue kite\") or "
    "'(\"show\") or '(\"drop\" \"2\"); numbers arrive as strings and must be parsed: "
    "(parse-integer word :junk-allowed t) reads whole numbers only, so a value such as "
    "\"6.5\" needs a function that also reads the part after the point. "
    "STATE is the app's whole data, a list "
    "of (name rows) tables such as '((\"entries\" ((1 \"blue kite\" 1700000000)))); "
    "it is NIL on the first run unless you build a zero-argument "
    "tool initial-state. NOW is the current time in whole seconds, passed in by "
    "the harness: functions must never read the clock or random numbers "
    "themselves. RETURN a plist (:output \"text to show\" :state new-state); "
    "leave :state out when nothing changed. :output is everything the user "
    "sees, so format it as readable lines; an unknown command returns usage "
    "help. "
)
CLI_KIT = (
    "These tested tools are already in the REGISTRY, use them and do NOT "
    "rebuild them: (table-rows state \"entries\"), (with-table-rows state \"entries\" "
    "rows), (join-strings strings separator), (number-from-string text) which reads "
    "\"6.5\" as 6.5. "
)
CLI_STATE_NOTE = ("Test data for STATE always starts "
                  "with two opening parentheses. ")
CLI_ADVICE = (
    "COMMANDS: handle-command dispatches on (first args) and passes (rest args) "
    "to ONE tool per command, named cmd-<word>, with signature (cmd-<word> args "
    "state now) where ARGS holds only the words AFTER the command word, e.g. "
    "(cmd-put '(\"blue\" \"kite\") state now); cmd-put joins its words with "
    "(join-strings args \" \"). Each cmd tool returns the same RETURN plist. "
    "Keep handle-command small: it only dispatches."
)
CLI_ADVICE_NO_KIT = (
    "COMMANDS: handle-command dispatches on (first args) and passes (rest args) "
    "to ONE tool per command, named cmd-<word>, with signature (cmd-<word> args "
    "state now) where ARGS holds only the words AFTER the command word. Each cmd "
    "tool returns the same RETURN plist. Keep handle-command small: it only dispatches."
)
def app_contract(kind, kit=True, advice=True, login=False):
    """The text for a web ("web") or command-line ("cli") app with the given harness support.

    KIT adds the kit's helper list; ADVICE adds the hand-written guidance. LOGIN
    (web apps only; a command-line app has no login text) adds the password
    sentences, which are advice too, so they need ADVICE on as well. The
    handler example (USAGE_ADVICE) is advice and is dropped with ADVICE off.
    """
    if kind == "web":
        head = WEB_PLATFORM
        if advice:
            if login:
                head += WEB_LOGIN_KIT if kit else WEB_LOGIN_NO_KIT
            head += (WEB_ADVICE_KIT if kit else WEB_ADVICE_NO_KIT) + WEB_ADVICE
        if not kit:
            return (head + NO_KIT_NOTE).strip()
        tail = webkit.USAGE
        if advice:
            tail += webkit.USAGE_ADVICE + (webkit.USAGE_LOGIN if login else "")
        return (head + tail).strip()
    return (CLI_PLATFORM + (CLI_KIT if kit else NO_KIT_NOTE) + CLI_STATE_NOTE
            + ((CLI_ADVICE if kit else CLI_ADVICE_NO_KIT) if advice else "")).strip()


WEB_APP_CONTRACT = app_contract("web")                  # the default: no login text
WEB_APP_CONTRACT_LOGIN = app_contract("web", login=True)   # for a goal or project that asks for login
CLI_APP_CONTRACT = app_contract("cli")


def stale_tools(tools):
    """``{name: reason}`` for saved tools that no longer fit the project.

    A project keeps what earlier, abandoned plans saved. Such a tool poisons
    later runs: the model sees it in the registry, calls it, and inherits its
    old data layout. A tool is stale when it breaks a purity rule, when its code looks
    the app data up by keyword instead of as (name rows) tables, or when it
    calls a stale tool. The rule is deliberately narrow: a working app must
    never lose a function to a guess.
    """
    reasons = {}
    for t in tools:
        if t.get("kit"):
            continue
        problems = lispstyle.purity_problems(t.get("definition") or "")
        if problems:
            reasons[t["name"]] = "breaks a rule for pure functions: " + problems[0]
            continue
        # the definition itself looks app data up by KEYWORD: the layout of an
        # abandoned plan, incompatible with the project's (name rows) tables
        code = lispstyle.code_only(t.get("definition") or "")
        parts = lispstyle.defun_parts(t.get("definition") or "")
        if parts and "state" in parts[1] and re.search(
                r"\(\s*assoc\s+:[\w-]+\s+state(?![^\s)])", code, re.I) and "keywordp" not in code:
            reasons[t["name"]] = ("reads app data by keyword, a different layout than the "
                                  "project's list of (name rows) tables")
    changed = True
    while changed:                                # whatever calls a stale tool is stale too
        changed = False
        for t in tools:
            if t["name"] in reasons or t.get("kit"):
                continue
            code = lispstyle.code_only(t.get("definition") or "")
            hit = next((n for n in reasons if re.search(
                r"(?<![^\s('#])%s(?![^\s)])" % re.escape(n), code, re.I)), None)
            if hit:
                reasons[t["name"]] = "calls %s, which was retired" % hit
                changed = True
    return reasons


def capability_gaps(prompt):
    """Return [{"need", "instead"}] for each thing the goal asks for that the
    sandbox cannot do. Pure keyword matching: no model call, no I/O."""
    text = str(prompt or "")
    return [{"need": need, "instead": instead}
            for need, instead, pat in _CAPABILITY_RULES if pat.search(text)]


def capability_note(gaps, kit=True, advice=True, login=False):
    """Planner-prompt paragraph telling the model what to substitute. Empty
    when there are no gaps, so ordinary prompts are unchanged. A login gap
    counts as asking for login, so the password sentences follow it."""
    if not gaps:
        return ""
    lines = "; ".join("%s: %s" % (g["need"], g["instead"]) for g in gaps)
    text = ("CAPABILITY LIMITS: your code cannot itself provide: " + lines + ". "
            "Build what is named after each colon and never claim more than that.")
    login = login or any(g["need"] == "login security" for g in gaps)
    if any(g["need"] == "web server" for g in gaps):
        text += " " + app_contract("web", kit, advice, login)
    elif any(g["need"] == "command line" for g in gaps):
        text += " " + app_contract("cli", kit, advice, login)
    return text


class Session:
    """One prompt's lifecycle. Thread-safe event list for polling."""

    def __init__(self, prompt, generate, registry=None, worker_fn=None,
                 risk_fn=None, session_id=None, mode="demo", log_path=None,
                 arm="main", pair=None, expected=None, oracle=None,
                 lessons=None, postmortem_dir=None):
        self.id = session_id or uuid.uuid4().hex[:10]
        self.prompt = prompt
        self.generate = generate
        self.registry = (registry or ToolRegistry()).for_mode(mode)
        self.worker_fn = worker_fn or _worker_fn
        self.risk_fn = risk_fn or _risk_fn
        self.mode = mode
        self.arm = arm
        self.expected = expected
        self.oracle = oracle
        self.pair = pair
        self.compare = None  # None | 'running' | 'done' (main arm only)
        self._systems = set()             # system prompt ids already logged
        self._prerun = {}                 # test results computed side by side
        self._slips = []                  # known slips made in this run, in order
        self._warned = set()              # lessons already shown to the model in this run
        self._recurred = set()            # ...that happened again anyway (counted once)
        self._eval_ms = []                # timings of the latest rehearsal's tests
        self._features = []               # what the goal asks for (goalcheck.goal_features)
        self._app = False                 # building a web or command-line app
        self._cli = False                 # ...a command-line one
        self._max_steps = MAX_PLAN_STEPS
        self._drafts = {}                 # step name -> Future of a first draft
        self._later = set()               # plan steps still to be built after this one
        self._failed_steps = []           # app-plan steps that could not be built
        self.prior_goals = []             # earlier prompts of this project
        self.prior_missing = []           # what a review of the last build found still missing
        self.prior_unfinished = False     # the last build of this project did not end as done
        self.project = projects.BUILTIN   # which program this session works on
        self.project_note = ""            # one line of project context for the model
        self.events = []
        self.state = "running"
        self.model_calls = 0
        self.cost_usd = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self.max_calls = MAX_MODEL_CALLS
        self.max_usd = MAX_SESSION_USD
        self.max_seconds = MAX_SESSION_SECONDS
        # Which harness support this build gets. Results must say so: a function the
        # kit supplied, or a design the advice prescribed, is not the model's own.
        self.use_kit = True               # ready-made helper functions (webkit.py)
        self.use_advice = True            # hand-written guidance on how to build an app
        self._memory_at_start = 0         # saved functions of its own the build started with
        self._changes = {}                # function name -> what the harness changed in its replies
        self._recovering = False          # a recovery round is running: a failed step is noted, not fatal
        self._evidence = {}               # function name -> its last failing test, in plain words
        # What the user says the app must do, in the small language of requirements.py.
        # It is checked exactly as written against the finished app. Nothing in the
        # harness rewrites, relaxes or drops a line of it.
        self.requirements_text = ""
        # Integration tests of the project, in the same language. They are written by the
        # model once (see INTEGRATION_SYSTEM) and then kept; SAVE_INTEGRATION stores new ones.
        self.integration_text = ""
        self.write_integration = False    # ask the model for them when the project has none
        self.save_integration = None      # callable(text), set by whoever owns the project
        self._integ = None                # the last run: {"results", "summary"}
        # Checks kept back from the builder. A test that is shown in every prompt gets met;
        # whether the app is right shows on a check its builder never saw. One line in three of
        # the first set is put here (HOLD_OUT), never shown in a prompt, and run with the rest.
        self.hold_out = False
        self.held_out_text = ""
        self.save_held_out = None         # callable(text)
        self._held = None                 # the last run: {"results", "summary"}
        # At its spending limit an interactive build waits for the user; a build with
        # nobody to ask (a test, an experiment, the no-memory twin) stops there instead.
        self.pause_on_spend = False
        self.paused = None                # {"spent_usd", "limit_usd", "since"} while it waits
        self._resume = threading.Event()
        self._reqs = None                 # the last check: {"fingerprint", "results", "summary"}
        self._qual = None                 # the proofs of doneness of the last check (qualify.py)
        self._qual_said = None            # what the last announced qualification looked like
        self._web_state = None            # a web app's stored data after the visitor checks
        self._state_note = ""             # the app's real tables and rows, in a sentence
        self._real_rows = {}              # the same, as the qualifier read them
        self.connect_checks = True        # try each function of an app on the others as it is built
        self._connect_note = {}           # name -> why it does not fit, while it is being rebuilt
        self._reconnected = set()         # functions already rebuilt once to fit the others
        self._connections = {}            # name -> what its latest check found
        self._integ_covered = False       # the commands without an integration test were asked for
        self._plan_names = set()          # the functions of the plan the integration tests were written for
        self.goal_check = False           # review a build that is not an app against the user's words
        self._goal = None                 # what that review found: {"met", "missing", "rounds"}
        self._goal_missing = []           # what a round of work on the goal is about
        self._replay_seen = 0             # the most handler tests ever replayable in this build
        self._proving = False             # a round of fixes for failed proofs is being built
        self._deep_calls = 0
        self._built = []        # tools saved by this session: (name, tests)
        self._t0 = time.time()
        self._in_step = False
        self._shown = {}
        self.lessons = lessons
        self.postmortem_dir = postmortem_dir
        self._frozen = {}           # call -> expected value, verified or reference-derived
        self._seen_expect = {}      # call -> every expected value ever proposed
        self._fails = []            # one record per failed rehearsal
        self._lock = threading.Lock()
        self._tl = threading.local()      # what THIS thread's lane is working on
        self._turn = threading.Lock()     # one lane does harness work at a time
        self.parallel = PARALLEL_STEPS if generate is live_generate else 1
        self._calls_sem = None            # caps this session's model calls in flight
        self._in_flight = 0
        self._peak_calls = 0
        self._lanes = 0                   # plan steps built concurrently in this run
        self._lane_index = {}             # step name -> position in the plan
        self._lane_done = []              # one Event per plan step, set when it ends
        self._pending = set()             # plan steps not finished yet
        self._halt = False                # the lanes of a plan stop: it was cancelled or hit a limit
        self._step_fail = {}              # name -> how its last attempt in a plan failed
        self._think = {"calls": 0, "fallbacks": 0, "reasoning_tokens": 0}
        self._kept = []                   # planned changes the model declined to make
        self._cancel = False              # the user asked to stop
        self._ctx = {"prompt_chars": 0, "saved_chars": 0, "edits": 0, "edit_failures": 0,
                     "kept": 0, "warm_evals": 0}       # what compaction did in this run
        self._fixing = False              # building what a look at the screenshots asked for
        self._fix_failed = []             # ...and the changes of such a round that failed
        self._look_problems = []          # what the latest look found, for the fix steps
        self.visual = generate is live_generate   # check a finished web app with screenshots
        self.capture_fn = screenshot.capture_html
        self.shots_dir = AGENT_DIR / "shots" / self.id
        self._visual = {"checked": False, "rounds": 0, "done": None, "problems": [],
                        "shots": [], "skipped": None, "unfixed": [], "undefined_classes": []}
        self._style_gaps = {"undefined": [], "defined": [], "framework": False}
        self._plan_note = ""              # what the planner was told about this goal
        self._smoke_ok = False
        self._smoke_ran = False
        self._accept = None               # what trying the app like a visitor showed
        self._iface = []                  # mismatches between the saved functions
        self._behaviour_fixed = False
        self._incomplete = False          # the app answers but a planned function is missing
        self._log_path = Path(log_path) if log_path else \
            AGENT_DIR / "sessions" / ("%s.jsonl" % self.id)

    # -- events ---------------------------------------------------------
    def emit(self, kind, **data):
        if getattr(self._tl, "quiet", False):
            return None
        lane = getattr(self._tl, "lane", None)
        if lane and "lane" not in data:
            data["lane"] = lane       # which concurrently built function this is about
        with self._lock:              # the file too: lanes must not interleave lines
            ev = {"i": len(self.events), "t": round(time.time(), 3),
                  "kind": kind, **data}
            self.events.append(ev)
            try:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev) + "\n")
            except OSError:
                pass
        return ev

    def snapshot(self, since=0):
        with self._lock:
            return {"session_id": self.id, "state": self.state,
                    "mode": self.mode, "model_calls": self.model_calls,
                    "compare": self.compare, "arm": self.arm,
                    "cost_usd": round(self.cost_usd, 6),
                    "max_usd": round(self.max_usd, 4), "paused": self.paused,
                    "input_tokens": self.input_tokens,
                    "output_tokens": self.output_tokens,
                    "events": self.events[since:], "next": len(self.events)}

    # A lane's own view of how its build went (each lane is a thread).
    @property
    def _last_failure(self):
        return getattr(self._tl, "last_failure", {})

    @_last_failure.setter
    def _last_failure(self, value):
        self._tl.last_failure = value

    @property
    def _last_stuck(self):
        return getattr(self._tl, "last_stuck", False)

    @_last_stuck.setter
    def _last_stuck(self, value):
        self._tl.last_stuck = value

    def _context_of(self, user_text):
        """``{"chars", "saved", "level"}`` for the prompt this thread built last."""
        made = getattr(self._tl, "ctx", None) or {}
        self._tl.ctx = None
        saved = made.get("saved", 0) if made.get("text") == user_text else 0
        with self._lock:
            self._ctx["prompt_chars"] += len(user_text)
            self._ctx["saved_chars"] += saved
        return {"chars": len(user_text), "saved": saved,
                "level": made.get("level", 0) if saved else 0}

    def _wait_for_spend_ok(self):
        """Hold the build at its spending limit until the user allows more, or cancels.

        The limit is there so that money is not spent unseen. It is not a reason
        to throw away a build that is under way: the build waits, keeps what it
        has, and goes on when the user has acknowledged the figure. The time
        spent waiting does not count against the build's time limit.
        """
        with self._lock:
            first = self.paused is None
            if first:
                self.paused = {"spent_usd": round(self.cost_usd, 4), "limit_usd": round(self.max_usd, 4),
                               "since": round(time.time(), 3)}
                self._resume = threading.Event()
            gate, started = self._resume, time.time()
        if first:
            self.emit("spend_pause", spent_usd=self.paused["spent_usd"], limit_usd=self.paused["limit_usd"])
        while not gate.wait(0.2):
            self._check_cancel()
        with self._lock:
            self._t0 += time.time() - started

    def allow_more_spend(self, extra=None):
        """The user's acknowledgement: the paused build may spend EXTRA more. True if it was paused."""
        with self._lock:
            if self.paused is None:
                return False
            self.max_usd = max(self.max_usd, self.cost_usd) + (MAX_SESSION_USD if extra is None else float(extra))
            self.paused, gate = None, self._resume
        self.emit("spend_resumed", limit_usd=round(self.max_usd, 4))
        gate.set()
        return True

    def cancel(self):
        """Ask the session to stop. It ends as soon as the calls in flight return."""
        if self._cancel or self.state != "running":
            return False
        self._cancel = True
        self.emit("cancel_requested")
        return True

    def _check_cancel(self):
        if self._cancel:
            raise Cancelled("cancelled by the user")

    # -- model ----------------------------------------------------------
    def _generate(self, system, text):
        """The model call itself. A lane gives up its turn while it waits for the reply."""
        if not getattr(self._tl, "turn", False):
            return self.generate(system, text)
        self._turn.release()
        try:
            with self._calls_sem:
                with self._lock:
                    self._in_flight += 1
                    self._peak_calls = max(self._peak_calls, self._in_flight)
                try:
                    return self.generate(system, text)
                finally:
                    with self._lock:
                        self._in_flight -= 1
        finally:
            self._turn.acquire()

    def _ask(self, user_text, label, system=None, temperature=None, effort="low",
             deep=False, prefetched=None, think_tokens=None, images=None):
        """One model call. TEMPERATURE varies the answer at no extra cost; DEEP
        turns reasoning on (slow and expensive) and is rationed per session."""
        self._check_cancel()
        if self.model_calls >= self.max_calls:
            raise BudgetExhausted("model call budget (%d) exhausted"
                                  % self.max_calls)
        if self.cost_usd >= self.max_usd:
            if not self.pause_on_spend:
                raise BudgetExhausted("spend budget exhausted", limit=(
                    "the spend limit of $%.2f for one build" % self.max_usd))
            self._wait_for_spend_ok()
        if time.time() - self._t0 > self.max_seconds:
            raise BudgetExhausted("time budget exhausted", limit=(
                "the time limit of %d s for one build" % self.max_seconds))
        self.model_calls += 1
        if deep:
            if self._deep_calls >= MAX_DEEP_CALLS:
                deep = False
            else:
                self._deep_calls += 1
        self.emit("model_call", label=label, prompt=user_text,
                  system=self._system_id(system or SYSTEM_PROMPT),
                  temperature=BASE_TEMPERATURE if temperature is None else temperature,
                  deep=deep, effort=effort if deep else "none",
                  ahead=prefetched is not None, **({"images": len(images)} if images else {}),
                  context=self._context_of(user_text))
        _TEMP.images = images             # screenshots shown to the model with this call
        _TEMP.effort = effort
        _TEMP.value = temperature
        _TEMP.deep = deep
        _TEMP.think_tokens = think_tokens
        _TEMP.no_fallback = label == "rewrite"     # a repair that thought itself out is given up, not asked plainly
        _TEMP.notify = lambda msg, **kw: self.emit("model_wait", message=msg, **kw)
        try:
            # PREFETCHED: this reply was requested earlier, alongside other drafts
            res = prefetched or self._generate(system or SYSTEM_PROMPT, user_text)
        finally:
            _TEMP.notify = None
            _TEMP.value = None
            _TEMP.deep = False
            _TEMP.think_tokens = None
            _TEMP.no_fallback = False
            _TEMP.images = None
        self.cost_usd += res.get("cost_usd") or 0.0
        self.input_tokens += res.get("input_tokens") or 0
        self.output_tokens += res.get("output_tokens") or 0
        self._check_cancel()              # the reply was paid for and counted; nothing is built from it
        if res.get("thinking_exhausted"):
            self._think["calls"] += 1
            self._think["fallbacks"] += 1
            self._think["reasoning_tokens"] += res.get("reasoning_tokens") or 0
            self.emit("model_reply", text="", model=res.get("model"), input_tokens=res.get("input_tokens"),
                      output_tokens=res.get("output_tokens"), estimated=bool(res.get("estimated")),
                      cost_usd=res.get("cost_usd"), latency_ms=res.get("latency_ms"),
                      finish_reason="thinking ran out", thinking=None, thinking_fallback=True,
                      reasoning_tokens=res.get("reasoning_tokens"))
            raise BadReply("the model's reasoning ran out before it answered")
        think = {}
        if deep:
            self._think["calls"] += 1
            self._think["fallbacks"] += 1 if res.get("thinking_fallback") else 0
            self._think["reasoning_tokens"] += res.get("reasoning_tokens") or 0
            think = {"thinking": res.get("thinking"),
                     "thinking_fallback": bool(res.get("thinking_fallback")),
                     "reasoning_tokens": res.get("reasoning_tokens"),
                     "reasoning": (res.get("reasoning") or "")[:600]}
        self.emit("model_reply", text=res.get("text"),
                  model=res.get("model"),
                  input_tokens=res.get("input_tokens"),
                  output_tokens=res.get("output_tokens"),
                  estimated=bool(res.get("estimated")),
                  cost_usd=res.get("cost_usd"),
                  latency_ms=res.get("latency_ms"),
                  finish_reason=res.get("finish_reason"), **think)
        try:
            if res.get("finish_reason") == "length":
                # a tolerant parse would keep half a function and drop its tests
                raise ValueError("the reply was cut off at the token limit")
            return self._parsed(res.get("text"), label)
        except ValueError as exc:
            err = exc
        # Cut off or malformed JSON. Retry with a bigger budget and a HIGHER
        # temperature each time: at the same temperature the model repeats the
        # same broken reply word for word.
        for temp in JSON_RETRY_TEMPS:
            if self.model_calls >= self.max_calls:
                break
            self.emit("json_retry", reason=str(err))
            if self.lessons is not None:
                self.lessons.record_harness("invalid-json-reply")
            self.model_calls += 1
            empty = not (res.get("text") or "").strip()
            # An empty reply was not cut off, but asking the very same question again got the
            # very same silence (live build 5ddd668f84: three in a row, twice). 30 of 353
            # rewrite calls in the logs came back empty and none of 321 repair calls, which
            # end by naming the JSON to return: so the retry ends that way too.
            retry_text = (user_text + "\nYOUR PREVIOUS REPLY WAS EMPTY, which is never an answer. Reply "
                          "now with ONE complete JSON object of the form the system message describes, "
                          "starting with { and ending with }.") if empty else (
                user_text + "\nYOUR PREVIOUS REPLY WAS CUT OFF OR NOT VALID "
                "JSON (%s). Reply with ONE complete JSON object only. Close "
                "every string with a double quote before the next } or ], "
                "and keep the Lisp definition compact." % str(err)[:120])
            self.emit("model_call", label=label + (" (retry: empty reply)" if empty
                                                   else " (retry: invalid JSON)"),
                      prompt=retry_text,
                      system=self._system_id(system or SYSTEM_PROMPT),
                      temperature=temp, deep=False)
            _TEMP.max_tokens = REPLY_TOKENS_RETRY
            _TEMP.value = temp
            try:
                res = self._generate(system or SYSTEM_PROMPT, retry_text)
            finally:
                _TEMP.max_tokens = REPLY_TOKENS
                _TEMP.value = None
            self.cost_usd += res.get("cost_usd") or 0.0
            self.input_tokens += res.get("input_tokens") or 0
            self.output_tokens += res.get("output_tokens") or 0
            self.emit("model_reply", text=res.get("text"),
                      model=res.get("model"),
                      input_tokens=res.get("input_tokens"),
                      output_tokens=res.get("output_tokens"),
                      estimated=bool(res.get("estimated")),
                      cost_usd=res.get("cost_usd"),
                      latency_ms=res.get("latency_ms"),
                      finish_reason=res.get("finish_reason"))
            self._check_cancel()        # nothing is built from a reply that outlived the cancel
            try:
                if res.get("finish_reason") == "length":
                    raise ValueError("the reply was cut off at the token limit")
                return self._parsed(res.get("text"), label)
            except ValueError as exc:
                err = exc
        raise BadReply("the model's reply was not valid JSON: %s" % err)

    def _system_id(self, system):
        """Short id of a system prompt; its full text is logged once per session."""
        import hashlib
        sid = hashlib.sha1(system.encode("utf-8")).hexdigest()[:8]
        if sid not in self._systems:
            self._systems.add(sid)
            self.emit("system_prompt", id=sid, chars=len(system), text=system)
        return sid

    def _parsed(self, text, label):
        """The reply as a normalized plan; logs every automatic fix applied to it."""
        strict = True
        try:
            _extract_balanced(text, text.find("{")) if isinstance(text, str) and "{" in text \
                else None
        except ValueError:
            strict = False
        plan = normalize_plan(extract_json(text))
        fixes = plan.pop("auto_fixes", [])
        if not strict:
            fixes = ["repaired-json"] + fixes
        if fixes:
            self.emit("auto_fix", label=label, fixes=fixes,
                      dropped=plan.get("dropped_tests") or [])
            if self.lessons is not None:
                self.lessons.record_fixes(fixes)
            self._note_changes(plan.get("name"), fixes, dropped=plan.get("dropped_tests"))
        return plan

    def _note_changes(self, name, ids, dropped=None, replaced=None):
        """Remember what the harness changed in the replies for function NAME.

        The ids are the ones listed in repairkinds.py. They are saved with the
        function, so a later reader can tell a function the model got right
        from one that was repaired, and can see every test whose expectation
        was replaced or dropped instead of having it disappear silently.
        """
        if not isinstance(name, str) or not name:
            return
        with self._lock:
            entry = self._changes.setdefault(name, {"fixes": [], "relaxed": []})
            entry["fixes"] += [i for i in ids if i not in entry["fixes"]]
            for why, tests in (("dropped-unusable-test", dropped), (ids[0] if ids else "", replaced)):
                for test in tests or []:
                    call = test.get("call") if isinstance(test, dict) else test
                    if isinstance(call, str) and call:
                        entry["relaxed"].append({
                            "call": call, "why": why,
                            "expect": test.get("expect") if isinstance(test, dict) else None})

    def _user_prompt(self, extra="", goal=None, full=False):
        """The user message of a model call, compacted to the call's budget.

        ``full`` (the planner) sees every tool. Every other call gets a
        registry focused on what the call is about, the short web reminder,
        the two most frequent lessons and a one-sentence project note. What
        compaction saved is remembered for the call's log entry.
        """
        tools = self.registry.load()
        target = goal or self.prompt
        focus = None if full else "%s\n%s" % (target, extra)
        plain = registry_text(tools, focus)
        block, level = compact_registry(
            tools, focus, REGISTRY_BUDGET_PLAN if full else REGISTRY_BUDGET)
        saved = len(plain) - len(block)
        text = "REGISTRY:\n%s\nGOAL: %s\n%s" % (block, target, extra)
        if self.project_note:
            note = self.project_note
            if not full:
                # the planner got the whole note; a working call needs one rule of it
                m = re.match(r"PROJECT: (.*?)\. Its saved tools", note)
                short = ("PROJECT: %s. Change a saved tool by building it again under "
                         "the SAME name, keeping its argument shapes." % (m.group(1) if m else ""))
                if m and len(short) < len(note):
                    saved += len(note) - len(short)
                    note = short
            text = note + "\n" + text
        if not full and any(t.get("kit") for t in tools) and (
                self._cli or any(t["name"] == "handle-command" for t in tools)) and \
                not any(t["name"] == "handle-request" for t in tools):
            text += "\n" + (CLI_REMINDER.replace(
                "COMMAND-LINE APP: ", "COMMAND-LINE APP: " + CLI_REMINDER_ADVICE, 1)
                if self.use_advice else CLI_REMINDER)
        elif not full and any(t["name"] == "handle-request" or t.get("kit") for t in tools):
            text += "\n" + WEB_REMINDER
        if self.lessons is not None and not full:
            keys = self.lessons.select(self.project, self._slips, limit=2)
            advice = self.lessons.advice(limit=2, brief=True, project=self.project,
                                         session_keys=self._slips)
            if advice:
                text += "\n" + advice
                fresh = [k for k in keys if k not in self._warned]
                self.lessons.mark_shown(fresh)
                self._warned.update(fresh)
        self._tl.ctx = {"text": text, "saved": max(0, saved), "level": level}
        return text

    # -- REPL -----------------------------------------------------------
    def _session_repl(self):
        """The session's warm SBCL process, holding the checker and every saved tool; or None.

        One long-lived REPL per build instead of a new SBCL process per form:
        a form costs well under a millisecond there against about 120 ms cold.
        None for injected workers (tests) and when fast rehearsal is off.
        """
        if not FAST_REHEARSAL or self.worker_fn is not _worker_fn:
            return None
        base = "%s\n%s" % (GG_CHECK, self.registry.prelude())
        return lispserver.cached_server("rehearse:" + self.id, base, WORKER_TIMEOUT_S)

    @staticmethod
    def _repl_down(env):
        """True when the warm REPL itself failed (not the form): use a fresh process."""
        return bool(env.get("timed_out")) or (env.get("error") or "").startswith(
            ("the Lisp server", "sbcl executable", "failed to spawn", "the definitions failed"))

    def _repl(self, code, label, form=None):
        """Evaluate and log one form. FORM is the same thing without the prelude:
        when the warm REPL is available it runs there, else CODE runs in a fresh process."""
        env, warm = None, False
        server = self._session_repl() if form is not None else None
        if server is not None:
            env = server.eval(form)
            warm = not self._repl_down(env)
            if warm:
                self._ctx["warm_evals"] += 1
        if not warm:
            env = self.worker_fn(code)
        self.emit("repl", label=label, code=form if warm else code, ok=env.get("ok"),
                  value=env.get("return_value"), stdout=env.get("stdout"),
                  error=(env.get("error") or "")[:600],
                  elapsed_ms=env.get("elapsed_ms"), **({"warm": True} if warm else {}))
        return env

    # -- main -----------------------------------------------------------
    def run(self):
        try:
            self._run_guarded()
        finally:
            lispserver.drop("rehearse:" + self.id)     # this session's warm test process

    def _run_guarded(self):
        try:
            self._run()
            self._review_goal()
            self._check_cancel()        # asked for during the last check: still a cancel
        except Cancelled:
            # the user's decision, not a failure: what was saved stays saved
            self.state = "cancelled"
            self.emit("cancelled", saved=list(dict.fromkeys(n for n, _ in self._built)))
        except BudgetExhausted as exc:
            # not a crash: the work so far is saved and the next prompt builds on it
            names = list(dict.fromkeys(n for n, _ in self._built))
            if self.lessons is not None:
                self.lessons.record_harness("call-limit-reached")
            self.emit("gave_up", attempts=self.model_calls, detail=(
                "Stopped at %s. %s"
                % (getattr(exc, "limit", None) or "the limit of %d model calls" % self.max_calls,
                   "Saved so far: %s." % ", ".join(names) if names
                   else "No tool passed its tests yet.")),
                hint=("Send the same prompt again to continue from the saved tools."
                      if names else "Try a smaller, more specific prompt."))
            self.state = "failed"
        except Exception as exc:  # noqa: BLE001 - surface, never hang
            self.emit("error", message="%s: %s" % (type(exc).__name__, exc))
            self.state = "error"
        else:
            if self.state == "running":
                self.state = "done"
        if self.state != "done":
            try:
                self.registry.forget_prompt(self.prompt)     # only a build that ended as done is an answer
            except Exception:  # noqa: BLE001
                pass
        self.emit("summary", **self._summary())
        if self.state != "done" and self.postmortem_dir:
            try:
                orc.write_postmortem(self.postmortem_dir, self.id, self._postmortem())
            except OSError:
                pass
        self.emit("done", state=self.state, model_calls=self.model_calls,
                  input_tokens=self.input_tokens,
                  output_tokens=self.output_tokens,
                  cost_usd=round(self.cost_usd, 6))

    def _efficiency(self):
        """How much of the effort was repeated failure."""
        sigs = [f["sig"] for f in self._fails]
        wasted, prev = 0, 0
        for f in self._fails:
            if f["repeated"]:
                wasted += max(0, f["tokens"] - prev)   # the call that re-made the error
            prev = f["tokens"]
        return {"failed_attempts": len(self._fails),
                "unique_errors": len(set(sigs)),
                "repeated_errors": len(sigs) - len(set(sigs)),
                "wasted_tokens": wasted}

    def _postmortem(self):
        classes = [f["class"] for f in self._fails if f.get("class")]
        root = max(set(classes), key=classes.count) if classes else "UNKNOWN"
        orc_events = [{k: e[k] for k in ("kind", "call", "expected", "algo", "was", "got")
                       if k in e} for e in self.events
                      if e["kind"] in ("oracle_corrected", "oracle_reference")]
        drift = sorted(c for c, vals in self._seen_expect.items() if len(vals) > 1)
        fixes = []
        if "TEST_WRONG" in classes or drift:
            fixes.append("verify the expected values with an independent reference "
                         "or use property tests: " + ", ".join(drift[:3] or ["see failures"]))
        return {
            "prompt": self.prompt, "mode": self.mode, "outcome": self.state,
            "root_cause": root,
            "root_cause_meaning": orc.CLASS_LABELS.get(root, root),
            "failures": self._fails,
            "oracle_events": orc_events,
            "expected_value_drift": drift,
            "repeated_mistakes": [f["sig"] for f in self._fails if f["repeated"]],
            "lessons_counts": self.lessons.counts() if self.lessons else {},
            "tools_saved_before_stopping": [n for n, _ in self._built],
            "benchmark_fixes_required": fixes,
            "efficiency": self._efficiency()}

    def _summary(self):
        """Plain-data account of what this session did, for the UI card."""
        ev = list(self.events)
        count = lambda k: sum(1 for e in ev if e["kind"] == k)  # noqa: E731
        results = [e for e in ev if e["kind"] == "result"]
        last = results[-1] if results else None
        gave = [e for e in ev if e["kind"] == "gave_up"]
        errs = [e for e in ev if e["kind"] == "error"]
        decisions = [e.get("action") for e in ev if e["kind"] == "decision"]
        if "cache" in decisions:
            kind = "cache"
        elif "plan" in decisions:
            kind = "plan"
        elif "build" in decisions:
            kind = "build"
        elif "use" in decisions:
            kind = "reuse"
        else:
            kind = "other"
        planned = next((len(e["steps"]) for e in ev
                        if e["kind"] == "plan" and not e.get("sub")), 0)
        outcome = ("success" if self.state == "done" else
                   "error" if self.state == "error" else
                   "cancelled" if self.state == "cancelled" else "failed")
        m = re.match(r"\s*\(\s*(\S+)", (last or {}).get("call") or "")
        built = list({n: t for n, t in self._built}.items())    # last build of a name wins
        return {
            "outcome": outcome, "flow": kind,
            "built": [{"name": n, "tests": t} for n, t in built],
            "planned": planned,
            "tests_passed": sum(t for _, t in built),
            "repairs": count("repair"), "splits": count("replan"),
            "model_calls": self.model_calls,
            "tokens": self.input_tokens + self.output_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "seconds": round(time.time() - self._t0, 1),
            "answer": ({"call": last.get("call"), "value": last.get("value"),
                        "ok": last.get("ok"), "tool": m.group(1) if m else None}
                       if last else None),
            "efficiency": self._efficiency(),
            "oracle_fixes": count("oracle_corrected") + count("oracle_reference"),
            "stopped": ({"detail": gave[-1].get("detail"),
                         "hint": gave[-1].get("hint"), "app": bool(gave[-1].get("app"))} if gave else None),
            "error": errs[-1].get("message") if errs else None,
            "capability_gaps": next((e.get("gaps") for e in ev
                                     if e["kind"] == "capability_notice"), None) or [],
            "missing_features": self._missing_now(),
            "unused_functions": goalcheck.unused_functions(self.registry.load())
            if self._app else [],
            "smoke": next(({"call": e.get("call"), "ok": e.get("ok"),
                            "status": e.get("status"), "error": e.get("error")}
                           for e in reversed(ev) if e["kind"] == "smoke"), None),
            "concurrency": {
                "parallel": self._lanes > 1, "lanes": self._lanes,
                "peak": self._peak_calls,
                "limit": GATE.limit if self.generate is live_generate else self.parallel,
                "throttles": sum(1 for e in ev if e["kind"] == "model_wait"
                                 and e.get("rate_limited"))},
            "thinking": dict(self._think),
            "kept": list(self._kept),
            "visual": dict(self._visual),
            "compaction": dict(self._ctx),
            "verification": self._verification(),
            "harness": {"kit": bool(self.use_kit), "advice": bool(self.use_advice),
                        "lessons": self.lessons is not None,
                        "memory": self._memory_at_start},
            "provenance": self._provenance(),
            "qualification": self._qual,
            "recovery": {"rounds": count("recovery"),
                         "rebuilt": sorted({n for e in ev if e["kind"] == "recovery_done"
                                            for n in e.get("rebuilt") or []})},
        }

    def _provenance(self):
        """Who wrote what is saved: the model, or the harness (see provenance.py)."""
        import provenance                          # provenance imports this module
        try:
            audit = provenance.audit(self.registry.load())
        except Exception:  # noqa: BLE001 - a report must never fail a build
            return None
        return {"functions": audit["functions"], "agent_share": audit["agent_share"],
                "harness_calls": audit["harness_reach"]["calls"], "statement": audit["statement"]}

    def _relaxed(self):
        """Functions this build saved after the harness changed what one of their tests expects."""
        import repairkinds
        mine = {n for n, _ in self._built}
        out = []
        for tool in self.registry.load():
            if tool["name"] not in mine:
                continue
            ids = list(tool.get("harness_fixes") or []) + [t.get("why") for t in tool.get("relaxed_tests") or []]
            weak = repairkinds.classify([i for i in ids if i])["weakening"]
            if weak or tool.get("relaxed_tests"):
                out.append({"name": tool["name"], "why": sorted(set(weak)),
                            "tests": len(tool.get("relaxed_tests") or [])})
        return out

    def _verification(self):
        """What the harness itself checked, level by level; None where a level did not run."""
        facts = self._style_facts() if self._smoke_ran else None
        accept = self._accept
        return {
            "function_tests": sum(t for _, t in {n: t for n, t in self._built}.items()),
            "app_answers": bool(self._smoke_ok) if self._smoke_ran else None,
            "scenarios": ({k: accept[k] for k in ("passed", "failed", "skipped", "failed_labels")}
                          if accept else None),
            # a function nothing calls is waste, not a fault: it is listed as unused instead
            "interfaces": (len([p for p in self._iface if p.get("kind") != "unrouted-handler"])
                           if self._smoke_ran and self._smoke_ok else None),
            "style_missing": len(facts["missing"]) if facts else None,
            "screens": self._visual["done"] if self._visual["checked"] else None,
            "model_said_done": None,          # deliberately not counted
            # tests whose expectation the harness replaced or dropped on the way: the
            # functions passed, but against something weaker than was first written
            "tests_relaxed": self._relaxed(),
            # what the user asked for in their own words, judged by behaviour alone
            "requirements": (dict(self._reqs["summary"], fingerprint=self._reqs["fingerprint"])
                             if self._reqs else None),
            # the verdict of the qualifier: proven, unproven or disproven, and on what basis
            "integration": dict(self._integ["summary"]) if self._integ else None,
            "goal": dict(self._goal) if self._goal else None,
            "held_out": dict(self._held["summary"]) if self._held else None,
            "connections": ({"checked": len(self._connections),
                             "rebuilt": sum(1 for c in self._connections.values() if c["rebuilt"]),
                             "left": [n for n, c in self._connections.items() if c["faults"]][:8]}
                            if self._connections else None),
            "qualification": ({"verdict": self._qual["verdict"], "failed": self._qual["failed"],
                               "basis": self._qual["basis"],
                               "strength": self._qual.get("strength")} if self._qual else None),
        }

    def _missing_now(self):
        """Labels of goal features that no SAVED function provides."""
        if not self._features and not self._failed_steps and not self._unmet():
            return []
        texts = ["%s %s %s" % (t["name"], t.get("description", ""), t.get("definition", ""))
                 for t in self.registry.load() if not t.get("kit")]
        out = [f["label"] for f in goalcheck.missing(self._features, texts)] + [
            "the function %s (it kept failing its tests)" % n for n in self._failed_steps]
        for r in self._unmet():
            out.append("your requirement %s, %s: %s" % (
                r.get("id") or "", "not met" if r.get("ok") is False else "could not be checked",
                " ".join((r.get("text") or "").split())[:160]))
        if self._accept:
            # named in the code is not the same as working: trying the app decides
            shown = acceptance.feature_evidence(self._features, self._accept["results"])
            out += ["%s (the code has it, but trying the app showed it does not work)" % f["label"]
                    for f in self._features if shown.get(f["key"]) is False and f["label"] not in out]
        return out

    def _run(self):
        tools = self.registry.load()
        self.emit("goal", prompt=self.prompt, mode=self.mode, arm=self.arm,
                  pair=self.pair, expected=self.expected,
                  oracle=self.oracle, project=self.project)
        gaps = capability_gaps(self.prompt)
        if gaps:
            self.emit("capability_notice", gaps=gaps)
        needs = {g["need"] for g in gaps}
        names = {t["name"] for t in tools}
        # login text and password helpers only for a goal or project that asks for login
        login = ("login security" in needs
                 or any(f["key"] == "login" for f in goalcheck.goal_features(self.prompt))
                 or any(not t.get("kit") and ("login" in t["name"].split("-") or re.search(
                     r"\(\s*(?:hash-password|password-matches-p)(?=[\s)])",
                     lispstyle.code_only(t.get("definition") or ""), re.I)) for t in tools))
        if not self.use_kit:
            added = []                   # this build gets no ready-made helpers
        elif "web server" in needs or "handle-request" in names:
            added = webkit.seed(self.registry, login=login)
        elif needs & {"command line", "database"} or "handle-command" in names:
            added = webkit.seed(self.registry, webkit.STATE_NAMES, login=login)
        else:
            added = []
        self._memory_at_start = len([t for t in tools if not t.get("kit")])
        if added:
            self.emit("kit_seeded", tools=added)
            tools = self.registry.load()
        if needs or names & {"handle-request", "handle-command"}:
            # leftovers of abandoned plans must not steer this one
            reasons = stale_tools(tools)
            retired = self.registry.retire(reasons)
            if retired:
                self.emit("retired", tools=[{"name": n, "reason": reasons[n]} for n in retired])
                tools = self.registry.load()
        self.emit("registry", tools=[t["name"] for t in tools])
        # An app's answer is the app, not the call of one function that happened to be built
        # under the same prompt (live build a5a5e63eae answered "verify that the project is
        # complete" by calling cmd-amortize and reported it done at no cost).
        # ...and not after a build that did not end as done: "try again" sent a fifth time was
        # answered from the cache as a success, with the call of the fourth, failed build.
        cached = None if self._has_entry() or self.prior_unfinished \
            else self.registry.find_cached(self.prompt)
        if cached:
            self.emit("decision", action="cache", plan={
                "why": "this exact prompt was solved before by tool '%s': "
                       "re-running it with zero model tokens" % cached["name"],
                "call": cached["call"]})
            worked = self._finish_call(cached["call"], self.registry.prelude())
            if worked:
                self.registry.note_use(cached["name"], self.prompt, worked)
            return
        # A goal that asks for a whole app is never answered by one saved tool:
        # skip the reuse check and go straight to planning.
        hits = [] if gaps else retrieve(self.prompt, tools)
        if hits:
            lines = [tool_line(t) for t in hits]
            self.emit("retrieval", tools=[t["name"] for t in hits])
            quick = self._ask("%s\nGOAL: %s" % ("\n".join(lines), self.prompt),
                              "quick-reuse", system=SHORT_SYSTEM)
            if quick.get("action") == "use" and quick.get("call"):
                self.emit("decision", action="use", plan={
                    "why": "a saved tool matched; cheap reuse check hit",
                    "call": quick["call"]})
                worked = self._finish_call(quick["call"],
                                           self.registry.prelude())
                m = re.match(r"\s*\(\s*(\S+)", worked or "")
                if m:
                    self.registry.note_use(m.group(1), self.prompt, worked)
                return
            self.emit("retrieval_miss", tools=[t["name"] for t in hits])
        note = capability_note(gaps, self.use_kit, self.use_advice, login)
        if "WEB APP CONTRACT" not in note and \
                any(t["name"] == "handle-request" for t in tools):
            note = (note + " " + app_contract("web", self.use_kit, self.use_advice, login)).strip()   # follow-up on a web app
        elif "COMMAND-LINE APP CONTRACT" not in note and \
                any(t["name"] == "handle-command" for t in tools):
            note = (note + " " + app_contract("cli", self.use_kit, self.use_advice, login)).strip()
        earlier = [g for g in dict.fromkeys(self.prior_goals) if g and g != self.prompt][-3:]
        self._features = goalcheck.goal_features(" . ".join([self.prompt] + earlier))
        if earlier:
            note += (" EARLIER GOALS OF THIS PROJECT (still required): "
                     + " | ".join(g[:240] for g in earlier) + ".")
        self._app = bool(needs & {"web server", "command line"} or
                         names & {"handle-request", "handle-command"})
        self._cli = "handle-request" not in names and bool(
            "command line" in needs or "handle-command" in names)
        if self._app:
            self._max_steps = MAX_APP_STEPS
            note += (" This is an app: you may plan up to %d steps." % MAX_APP_STEPS)
        if self._features:
            note += (" THE GOAL ASKS FOR ALL OF THESE, and the plan must cover each: "
                     + "; ".join("%s (%s)" % (f["label"], f["hint"])
                                 for f in self._features) + ".")
        facts = self._style_facts()
        if facts and facts["used"]:
            note += (" STYLE FACTS, read from the saved code: the pages use the classes %s. The "
                     "stylesheet function %s defines %s.%s A styling request is met by keeping "
                     "the class names the pages already use and giving EACH of them a rule in "
                     "%s; a stylesheet rewritten with other class names leaves the pages unstyled."
                     % (", ".join(facts["used"][:60]), facts["sheet"],
                        ", ".join(facts["defined"][:60]) or "no classes",
                        " These %d used classes have NO rule and render unstyled now: %s."
                        % (len(facts["missing"]), ", ".join(facts["missing"][:40]))
                        if facts["missing"] else "", facts["sheet"]))
        if self._app and names & {"handle-request", "handle-command"}:
            facts = self._proof_facts()
            if facts:
                note += (" PROOF FACTS - the saved app was tried just now and fails these; a plan that "
                         "leaves them as they are is not done: " + " ".join(facts)[:1500])
        if self.prior_missing:
            note += (" THE LAST BUILD OF THIS PROJECT DID NOT END AS DONE. A review of it against the "
                     "user's words found this still missing, and this build has to deliver it: "
                     + "; ".join(self.prior_missing)[:1200] + ".")
        note += self._shared_facts()
        if self._app and self.use_advice:
            note += (" Every step that reads or writes stored data states the SAME row layout in its "
                     "spec, with one example row, so that all functions agree on it.")
        if (self.requirements_text or "").strip():
            lines = [" ".join(x.split()) for x in self.requirements_text.splitlines()
                     if x.strip() and not x.strip().startswith("#")]
            note += (" USER REQUIREMENTS - the finished app is checked against these exactly as "
                     "written, by sending the requests or typing the commands: " + " | ".join(lines)[:1800])
        if self._app and "handle-request" in names:
            faults = interfaces.check(tools)
            if faults:
                note += (" INTERFACE FACTS, read from the saved code (fix them as part of the "
                         "plan): " + " ".join(p["detail"] for p in faults[:6]))
        self._plan_note = note
        # the plan decides every later call: a large goal gets a thought-out one
        plan = self._ask(self._user_prompt(note, full=True), "plan", deep=(
            self._app or len(self.prompt.split()) > THINK_PLAN_WORDS))
        if self._app:
            self._ensure_integration(plan)
        if plan.get("action") == "plan":
            plan = self._trim_repeat(self._cover(plan, note))
            if self._repair_only(plan):
                self._look_problems = self._fixable()
                self._proving = True
                try:
                    self._guarded_fix(self._trim_fix(plan), "fixes")
                finally:
                    self._proving = False
            elif not self._run_steps(plan):
                return
            self._recover()                  # what failed is tried again, with the evidence
            if not self._app and self._failed_steps:
                # recovery could not build it either: now it is the user's turn
                left = list(dict.fromkeys(self._failed_steps))
                name = next((n for n in left if not (self._step_fail.get(n) or {}).get("skipped")), left[0])
                fail = self._step_fail.get(name) or {}
                self.state = "failed"
                # its last failure that says something, not "the same code as before"
                self.emit("gave_up", detail=self._evidence.get(name.lower()) or fail.get("detail", ""),
                          hint=fail.get("hint", ""),
                          attempts=fail.get("attempts", 0), step=True, name=name, left=left)
                return
            if self._app and self._failed_steps and not self._has_entry():
                # nothing to try the app through: the entry point itself could not be built
                self.state = "failed"
                self.emit("gave_up", attempts=0, app=True, detail=(
                    "The app has no entry point yet: %s could not be built."
                    % ", ".join(dict.fromkeys(self._failed_steps))),
                    hint="Continue builds on the functions that are saved.")
                return
            if self._app:
                self._cover_integration()    # every command the app now has is typed in a test
            if self._app and self._smoke():
                if self._smoke_ok:
                    self._finish_app()       # it answers: check it, style it, look at it
                return                       # the app answered its own check: done
            plan = self._ask(self._user_prompt(
                "All planned helper tools are built and saved. Now finish the "
                "original goal: reply with action use and a call of the "
                "top-level tool using literal data from the goal, or build "
                "one last small tool that composes them." + self._own_example()), "final")
        prelude = self.registry.prelude()
        action = plan.get("action")
        self.emit("decision", action=action, plan=plan)
        if action == "use":
            worked = self._finish_call(plan.get("call"), prelude)
            m = re.match(r"\s*\(\s*(\S+)", worked or "")
            if m:
                self.registry.note_use(m.group(1), self.prompt, worked)
            return
        if action != "build":
            raise ValueError("model returned unknown action %r" % (action,))
        built = self._build_loop(plan, prelude)
        if built and self._app and self.state == "running" and self._smoke() and self._smoke_ok:
            # one function was changed, not a plan: the app is checked all the same.
            # (Three "fix the styling" prompts in a row each rewrote the stylesheet
            # alone, with new class names, and nothing looked at the result.)
            self._finish_app()

    # -- planner: a big goal becomes a few small, individually tested tools ---
    # -- goal coverage ---------------------------------------------------
    def _plan_texts(self, plan):
        """What a plan plus the already saved tools say they provide."""
        texts = ["%s %s" % (x.get("name", ""), x.get("spec", ""))
                 for x in plan.get("steps") or [] if isinstance(x, dict)]
        return texts + ["%s %s" % (t["name"], t.get("description", ""))
                        for t in self.registry.load() if not t.get("kit")]

    def _cover(self, plan, note):
        """Check the plan against what the goal asks for; ask once for what is missing."""
        if not self._features or not isinstance(plan.get("steps"), list):
            return plan                     # a malformed plan is rejected by _run_steps
        gone = goalcheck.missing(self._features, self._plan_texts(plan))
        extended = False
        if gone and self.model_calls < self.max_calls:
            more = self._ask(self._user_prompt(
                note + " YOUR PLAN LEAVES OUT: " + "; ".join(
                    "%s (%s)" % (f["label"], f["hint"]) for f in gone)
                + ". Return the COMPLETE plan again (action plan): keep these steps: "
                + ", ".join(x.get("name", "") for x in plan.get("steps") or [])
                + ", and add steps for what is missing, at most %d steps in all, "
                  "the top-level function last." % self._max_steps, full=True),
                "extend-plan", deep=True)
            steps = more.get("steps") if more.get("action") == "plan" else None
            if isinstance(steps, list) and len(plan.get("steps") or []) <= len(steps) \
                    <= self._max_steps:
                plan, extended = more, True
                gone = goalcheck.missing(self._features, self._plan_texts(plan))
        state = goalcheck.covered(self._features, self._plan_texts(plan))
        self.emit("coverage", extended=extended,
                  features=[{"key": f["key"], "label": f["label"],
                             "covered": bool(state.get(f["key"]))} for f in self._features],
                  missing=[f["label"] for f in gone])
        return plan

    def _smoke(self):
        """Zero-token check that the finished app answers; replaces the 'final' model call.

        A web app gets ``GET /`` against its initial state, a command-line app
        gets ``help``. The state is a throwaway file. Returns True when the
        check was run (pass or fail), False when there is no app entry point.
        """
        import mount                               # mount imports this module
        names = {t["name"] for t in self.registry.load()}
        if not names & {"handle-request", "handle-command"}:
            return False
        folder = Path(tempfile.mkdtemp(prefix="gg-smoke-"))
        try:
            app = mount.MountedApp(self.registry, mount.StateStore(folder / "state.sqlite"),
                                   run_lisp=self.worker_fn)
            if "handle-request" in names:
                status, _, body = app.handle("GET", "/", {})
                call, ok = "GET /", 200 <= status < 400
                value, error = body, "" if ok else "status %d: %s" % (status, body[:300])
            else:
                out = app.run_command(["help"])
                call, ok, status = "help", bool(out["ok"]), 200 if out["ok"] else 500
                value, error = out["output"], out["error"]
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self._smoke_ok = bool(ok)
        self.emit("smoke", call=call, ok=ok, status=status, error=error[:400])
        self.emit("result", call=call, ok=ok, value=value[:4000], expected_ok=None,
                  error=error[:600])
        if ok and not self._failed_steps and self.state == "failed" and self._incomplete:
            self.state, self._incomplete = "running", False     # a later round built what was missing
        if ok and self._failed_steps:
            self.state, self._incomplete = "failed", True
            self.emit("gave_up", attempts=0, app=True, detail=(
                "The app answers, but %d planned function(s) could not be built: %s."
                % (len(self._failed_steps), ", ".join(self._failed_steps))),
                hint="Send the prompt again to continue from what is saved.")
        if not ok:
            self.state = "failed"
            self.emit("gave_up", detail="The app was built but failed its own check (%s): %s"
                      % (call, error[:300]), hint="Send the prompt again to repair it.",
                      attempts=0, app=True)
        self._smoke_ran = True
        if ok:
            self._check_app()
        return True

    def _take_shots(self, rnd):
        """Screenshots of the app's pages for look RND: ``[(page, png_path)]``."""
        import mount                               # mount imports this module
        from concurrent.futures import ThreadPoolExecutor
        folder = Path(tempfile.mkdtemp(prefix="gg-look-"))
        try:
            app = mount.MountedApp(self.registry, mount.StateStore(folder / "state.sqlite"),
                                   run_lisp=self.worker_fn)
            pages = visualcheck.collect_pages(app, limit=VISUAL_PAGES)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.emit("visual_start", round=rnd, pages=len(pages))
        gaps = visualcheck.style_gaps(pages)
        self._style_gaps = gaps
        if pages and not gaps["framework"]:
            self._visual["undefined_classes"] = gaps["undefined"][:40]
            self.emit("style_check", round=rnd, undefined=gaps["undefined"][:40],
                      defined=len(gaps["defined"]))
        if not pages:
            return []
        if PHONE_GOAL.search(" ".join([self.prompt] + list(self.prior_goals or []))):
            # the goal asks for a small-screen layout: the front page is also shown at phone width
            pages = pages + [dict(pages[0], label="%s at phone width (%d px)" % (pages[0]["label"], PHONE_SIZE[0]),
                                  size=PHONE_SIZE)]
        outs = [self.shots_dir / ("r%d-%d.png" % (rnd, n)) for n in range(1, len(pages) + 1)]

        def shoot(pair):
            page, out = pair
            if page.get("size"):
                return self.capture_fn(page["html"], out, width=page["size"][0], height=page["size"][1])
            return self.capture_fn(page["html"], out)
        with ThreadPoolExecutor(max_workers=len(pages)) as pool:    # one browser run each
            results = list(pool.map(shoot, zip(pages, outs)))
        shots = []
        for n, (page, out, res) in enumerate(zip(pages, outs, results), 1):
            ok = bool(res.get("ok"))
            url = "/api/agent/shots/%s/%s" % (self.id, out.name) if ok else None
            self.emit("screenshot", round=rnd, n=n, label=page["label"], path=page["path"],
                      status=page["status"], ok=ok, url=url,
                      error=(res.get("error") or "")[:300], ms=res.get("ms"))
            if ok:
                shots.append((page, out))
                self._visual["shots"].append({"label": page["label"], "url": url, "round": rnd})
        return shots

    def _visual_review(self, rnd=1):
        """Show the model screenshots of the finished web app; build what it still sees wrong.

        The harness can prove that the app answers. Only a look at the page says
        whether it is what was asked for: styled, complete, readable. One look,
        at most ``MAX_VISUAL_FIXES`` rounds of changes, then a last look whose
        verdict is reported as it is.
        """
        names = {t["name"] for t in self.registry.load()}
        if not self.visual or "handle-request" not in names:
            return
        self._check_cancel()
        before = len(self._visual["problems"]) if rnd > 1 else None
        skip = None
        if self.model_calls >= self.max_calls:
            skip = "the model call limit was reached"
        elif self.capture_fn is screenshot.capture_html and not screenshot.find_browser():
            skip = "no Edge or Chrome browser was found to take the pictures"
        shots = [] if skip else self._take_shots(rnd)
        if not skip and not shots:
            skip = "no page could be rendered"
        if skip:
            self._visual["skipped"] = self._visual["skipped"] or skip
            self.emit("visual_review", round=rnd, skipped=skip, done=None, problems=[], fix="")
            return
        goals = [g for g in dict.fromkeys(self.prior_goals) if g and g != self.prompt][-3:]
        text = "GOAL: %s\n%sPAGES SHOWN, in the order of the pictures:\n%s\nFUNCTIONS OF THE APP: %s" % (
            self.prompt,
            "EARLIER GOALS OF THIS PROJECT (still required): %s\n" % " | ".join(
                g[:240] for g in goals) if goals else "",
            "\n".join("%d. %s" % (n, page["label"]) for n, (page, _) in enumerate(shots, 1)),
            ", ".join(sorted(t["name"] for t in self.registry.load() if not t.get("kit"))))
        try:
            verdict = self._ask(text, "visual-review", system=VISUAL_SYSTEM,
                                images=[str(out) for _, out in shots])
        except BadReply as exc:
            self._visual["skipped"] = "the model's answer could not be read"
            self.emit("visual_review", round=rnd, skipped=self._visual["skipped"], done=None,
                      problems=[], fix="", reason=str(exc)[:200])
            return
        problems = [" ".join(str(p).split())[:300] for p in (verdict.get("problems") or [])
                    if str(p).strip()][:6] if isinstance(verdict.get("problems"), list) else []
        done = bool(verdict.get("done")) and not problems
        fix = " ".join(str(verdict.get("fix") or "").split())[:500]
        self._visual.update(checked=True, rounds=rnd, done=done, problems=problems)
        self.emit("visual_review", round=rnd, done=done, problems=problems, fix=fix,
                  shots=[s["url"] for s in self._visual["shots"] if s["round"] == rnd])
        if done or not problems or rnd > MAX_VISUAL_FIXES or self.model_calls >= self.max_calls:
            return
        if before is not None and len(problems) >= before:
            return               # the last round of changes did not help: more of the same will not
        self._look_problems = problems
        self.emit("visual_fix", round=rnd, problems=problems)
        plan = self._ask(self._user_prompt(
            self._plan_note + " SCREENSHOTS OF THE BUILT APP WERE CHECKED AGAINST THE GOAL "
            "AND SHOW THESE PROBLEMS: %s.%s Plan ONLY the changes that fix them (action "
            "plan, at most %d steps): name each saved function to change with its SAME "
            "name, add new ones only if needed, and include handle-request only if the "
            "routing changes.%s" % ("; ".join(problems), " Suggested fix: %s." % fix if fix else "",
                                    self._max_steps, self._gap_note()), full=True),
            "visual-fix", deep=True)
        if plan.get("action") == "build":       # one function is enough: treat it as a one-step plan
            plan = {"action": "plan", "steps": [{
                "name": plan.get("name", ""),
                "spec": "%s. Fixes: %s" % (plan.get("description") or plan.get("name") or "",
                                           "; ".join(problems))}]}
        if plan.get("action") != "plan":
            return
        snapshot = self.registry.snapshot()
        kept = self._guarded_fix(plan, "visual fixes")
        self._visual["unfixed"] = list(dict.fromkeys(self._fix_failed))
        if not kept or not self._smoke_ok:
            return
        seen = dict(self._visual, shots=list(self._visual["shots"]))
        self._visual_review(rnd + 1)
        if self._visual["checked"] and self._visual["rounds"] == rnd + 1 and \
                len(self._visual["problems"]) > len(problems):
            # the pictures got worse: the earlier version is the better one
            self._roll_back(snapshot, "the screenshots showed %d problem(s) after the fixes "
                            "and %d before" % (len(self._visual["problems"]), len(problems)))
            self._visual.update(done=seen["done"], problems=seen["problems"])

    def _gap_note(self):
        """One sentence for the fix planner when the pages use classes no stylesheet rule covers."""
        gaps = self._style_gaps
        if gaps["framework"] or not gaps["undefined"]:
            return ""
        return (" A CHECK OF THE PAGES' HTML FOUND THE LIKELY CAUSE OF UNSTYLED PARTS: the pages "
                "use these classes, and the stylesheet has no rule for them: %s. The stylesheet "
                "defines: %s. Either add rules for the missing classes to the stylesheet function, "
                "or change the pages to the classes it defines."
                % (", ".join(gaps["undefined"][:30]), ", ".join(gaps["defined"][:40]) or "none"))

    def _run_steps(self, plan):
        steps = plan.get("steps")
        ok = isinstance(steps, list) and 1 <= len(steps) <= self._max_steps and \
            all(isinstance(x, dict) and isinstance(x.get("spec"), str) for x in steps)
        if not ok:
            self.state = "failed"
            self.emit("gave_up", detail="the plan was malformed or had more "
                      "than %d steps" % self._max_steps, hint="", attempts=1)
            return False
        self.max_calls = MAX_MODEL_CALLS_PLAN
        # A value that passed is frozen so that a REPAIR cannot bend a test to fit wrong code. A
        # plan is a decision to change the function: what it returned before is no longer owed
        # (live build ac9b924383 could not extend a table because NIL had passed one round earlier).
        planned = {(x.get("name") or "").lower() for x in steps}
        for call in [c for c in self._frozen if (re.match(r"\s*\(\s*([^\s()]+)", c) or [None, ""])[1].lower()
                     in planned]:
            del self._frozen[call]
        self.emit("decision", action="plan", plan={
            "why": "this goal needs several functions: building %d small "
                   "tools, each with its own tests" % len(steps)})
        self.emit("plan", steps=[{"name": x.get("name", ""), "spec": x["spec"]}
                                 for x in steps])
        self._in_step = True
        names = [(x.get("name") or "").lower() for x in steps]
        if self.parallel > 1 and len(steps) > 1 and all(names) and \
                len(set(names)) == len(names):
            try:
                return self._run_lanes(steps)
            finally:
                self._in_step = False
                self._pending = set()
        pool = self._draft_ahead(steps)
        deps, failed_here = step_deps(steps), set()
        try:
            for i, step in enumerate(steps, 1):
                self.emit("step", i=i, n=len(steps), name=step.get("name", ""),
                          spec=step["spec"])
                self._later = {(x.get("name") or "").lower() for x in steps[i:]}
                blocked = [] if self._app else [names[j] for j in deps[i - 1] if names[j] in failed_here]
                if blocked or not self._build_step(step, 0):
                    # One part failing ends neither an app nor any other plan: it is noted, the
                    # parts that do not need it are built, and a recovery round takes it up
                    # with what was seen. (A plan that was not an app used to stop here and
                    # wait for the user.) A part that calls a failed one is not attempted: it
                    # could only fail on the missing function. A change asked for by the
                    # screenshot check simply stays unmade.
                    fail = ({"detail": "not built: it calls %s, which could not be built"
                             % ", ".join(blocked), "hint": "", "attempts": 0, "skipped": True}
                            if blocked else dict(getattr(self, "_last_failure", {}) or {}))
                    failed_here.add(names[i - 1])
                    self._step_fail[step.get("name", "")] = fail
                    (self._fix_failed if self._fixing else self._failed_steps).append(
                        step.get("name", ""))
                    self.emit("step_failed", name=step.get("name", ""),
                              detail=fail.get("detail", "")[:400])
                    continue
                self._connect(step)
        finally:
            self._in_step = False
            self._drafts = {}
            self._later = set()
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
        return True

    def _run_lanes(self, steps):
        """Build the plan's steps at the same time, each in its own lane (a thread).

        A lane first waits for the earlier steps its spec names, then builds
        its function exactly as the in-order path does. Lanes take turns at
        harness work (prompts, tests, the registry): ``_turn`` is held except
        while a lane waits for the model, which is where the time goes. So
        the model calls overlap and everything else still happens one at a time.
        """
        names = [x["name"] for x in steps]
        deps = step_deps(steps)
        done = [threading.Event() for _ in steps]
        out = [None] * len(steps)             # None: built; else why it was not
        errors = []
        self._lane_index = {n.lower(): i for i, n in enumerate(names)}
        self._lane_done = done
        self._pending = {n.lower() for n in names}
        self._halt = False
        self._lanes = len(steps)
        self._calls_sem = threading.BoundedSemaphore(max(1, self.parallel))
        self.emit("parallel", names=names, limit=min(
            self.parallel, GATE.limit if self.generate is live_generate else self.parallel))

        def lane(i):
            step, name, ok = steps[i], names[i], False
            try:
                waits = [names[j] for j in deps[i] if not done[j].is_set()]
                if waits:
                    self.emit("step_wait", name=name, on=waits, lane=name)
                for j in deps[i]:
                    done[j].wait()
                with self._turn:
                    self._tl.turn = True
                    try:
                        self._check_cancel()
                        if self._halt:
                            out[i] = {"skipped": True, "detail":
                                      "not built: an earlier step of the plan failed"}
                            return
                        blocked = [] if self._app else [names[j] for j in deps[i] if out[j] is not None]
                        if blocked:
                            out[i] = {"skipped": True, "hint": "", "attempts": 0, "detail":
                                      "not built: it calls %s, which could not be built"
                                      % ", ".join(blocked)}
                            return
                        self.emit("step", i=i + 1, n=len(steps), name=name,
                                  spec=step["spec"], lane=name)
                        ok = self._build_step(step, 0)
                        if ok:
                            self._connect(step)
                        if not ok:
                            out[i] = dict(self._last_failure or {})
                    finally:
                        self._tl.turn = False
            except BaseException as exc:  # noqa: BLE001 - re-raised by the coordinator
                errors.append(exc)
                out[i] = {"skipped": True, "detail": str(exc)}
                self._halt = True
            finally:
                self._pending.discard(name.lower())
                self.emit("step_done", name=name, ok=ok, lane=name)
                done[i].set()

        threads = [threading.Thread(target=lane, args=(i,), daemon=True,
                                    name="lane-%s" % names[i]) for i in range(len(steps))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            raise next((e for e in errors if isinstance(e, Cancelled)), None) or \
                next((e for e in errors if isinstance(e, BudgetExhausted)), errors[0])
        for i, fail in enumerate(out):
            if fail is None:
                continue
            # A part that failed is noted and reported at the end; the other lanes went on
            # regardless. A change asked for by the screenshot check leaves the saved version.
            self._step_fail[names[i]] = dict(fail)
            (self._fix_failed if self._fixing else self._failed_steps).append(names[i])
            self.emit("step_failed", name=names[i], detail=(fail.get("detail") or "")[:400])
        return True

    def _await_callees(self, step, plan):
        """Wait for planned functions this draft calls that are still being built.

        The spec did not name them, so the lane did not wait up front. Only
        EARLIER steps are waited for, so two lanes can never wait on each other.
        """
        me = self._lane_index.get((step.get("name") or "").lower())
        if me is None or not getattr(self._tl, "turn", False):
            return
        text = plan.get("definition") or ""
        waits = [(n, j) for n, j in self._lane_index.items()
                 if j < me and not self._lane_done[j].is_set() and re.search(
                     r"(?<![^\s('])%s(?![^\s)])" % re.escape(n), text, re.I)]
        if not waits:
            return
        self.emit("step_wait", name=step.get("name", ""), on=[n for n, _ in waits])
        self._turn.release()
        try:
            for _, j in waits:
                self._lane_done[j].wait()
        finally:
            self._turn.acquire()

    BUILD_STEP = ("BUILD exactly this one small tool now (action build). "
                  "Use LET* when a binding uses an earlier one. Vectors and "
                  "points are plain lists like '(0 0 -5), never #( ) arrays; "
                  "reuse the helper tools already in the registry.")

    def _draft_ahead(self, steps):
        """Start the first draft of every LEAF step at once (live model only).

        A leaf's spec names no other planned step, so its draft cannot depend
        on how the other steps turn out. The drafts are consumed in order by
        ``_build_step``; nothing about testing or repair changes.
        """
        if self.generate is not live_generate or len(steps) < 3:
            return None
        names = [(x.get("name") or "").lower() for x in steps]
        leaves = [x for x in steps if x.get("name") and not any(
            n and n != x["name"].lower() and re.search(
                r"(?<![^\s('\"#])%s(?![^\s)\".,;:])" % re.escape(n), x["spec"], re.I)
            for n in names)]
        if len(leaves) < 2:
            return None
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=min(4, len(leaves)))

        def draft(prompt):
            try:
                return self.generate(SYSTEM_PROMPT, prompt)
            except Exception:                   # the step simply asks again itself
                return None
        for x in leaves:
            prompt = self._step_prompt(x)
            self._drafts[x["name"]] = (prompt, pool.submit(draft, prompt))
        return pool

    def _build_step(self, step, depth):
        """Build one planned tool; in a lane, tag everything it emits with its name."""
        if not getattr(self._tl, "turn", False):
            return self._build_guarded(step, depth)
        outer, ok = getattr(self._tl, "lane", None), False
        self._tl.lane = step.get("name") or outer
        try:
            ok = self._build_guarded(step, depth)
            return ok
        finally:
            if depth:                      # a top-level lane reports its own end
                self.emit("step_done", name=step.get("name", ""), ok=bool(ok))
            self._tl.lane = outer

    def _build_guarded(self, step, depth):
        """``_build_one``, except that an unusable reply costs this function only.

        Live build ae7bcff4ac ended as an error with five functions saved and
        five more under way because the model answered one of them with nothing,
        three times. That is one failed function (which a recovery round tries
        again), not the end of the build.
        """
        try:
            return self._build_one(step, depth)
        except BadReply as exc:
            detail = "the model gave no usable reply for this function (%s)" % str(exc)[:160]
            self._last_failure = {"detail": detail, "hint": "", "attempts": 0}
            self.emit("bad_reply", name=step.get("name", ""), reason=str(exc)[:200])
            return False

    REPLACE_STEP = (" A tool named %s is ALREADY SAVED, and the user now asks: \"%s\". "
                    "This step CHANGES it: reply with action build and a new definition "
                    "under the SAME name that does what the step says. The saved version "
                    "does not do it yet, so action use is not an answer here.")

    def _saved(self, name):
        name = (name or "").lower()
        return bool(name) and any(t["name"].lower() == name for t in self.registry.load())

    def _step_prompt(self, step):
        """The first prompt of a planned step. A step named after a saved tool is a change to it.

        Without that the model sees a saved tool with the step's name, answers
        "use it", and the change the user asked for is silently skipped: in one
        logged run five of seven planned page changes were dropped that way.
        """
        extra = self.BUILD_STEP
        if self._saved(step.get("name")):
            extra += self.REPLACE_STEP % (step["name"], " ".join(self.prompt.split())[:300])
        if self._fixing and self._look_problems and self._proving:
            extra += (" THE APP WAS TRIED AND THESE CHECKS FAILED: %s. Fix what this function causes "
                      "and change nothing else about it." % "; ".join(self._problems_of(step))[:1800])
        elif self._fixing and self._look_problems:
            extra += (" SCREENSHOTS OF THE APP AS IT IS NOW SHOW THESE PROBLEMS: %s. Fix every "
                      "one of them that this function causes." % "; ".join(self._look_problems))
        extra += self._class_note(step)
        extra += self._shared_facts()
        if self._goal_missing:
            extra += (" A REVIEW OF WHAT WAS BUILT AGAINST THE USER'S WORDS FOUND THIS MISSING: %s. "
                      "This function does its part of that, and its tests show it."
                      % "; ".join(self._goal_missing)[:900])
        misfit = self._connect_note.get((step.get("name") or "").lower())
        if misfit:
            extra += (" THIS FUNCTION WAS BUILT AND PASSES ITS OWN TESTS, BUT IT DOES NOT FIT THE OTHER "
                      "FUNCTIONS OF THE APP: %s. Rebuild it, tests included, so that it works on the data the "
                      "other functions really produce. Change nothing else about what it does." % misfit)
        return self._user_prompt(extra, goal=step["spec"])

    def _shared_facts(self):
        """What every function of the app has to agree on: the stored data and the integration tests."""
        said = ""
        if self._state_note and "replay" not in ((self._qual or {}).get("failed") or ()):
            said += (" THE APP'S STORED DATA, read from the app itself: %s. Code and test data use exactly "
                     "these tables and row layouts; do not invent another." % self._state_note[:500])
        elif self._app and self.connect_checks:
            used = qualify.layout_note([t for t in self.registry.load() if not t.get("kit")])
            if used:
                said += (" ROW LAYOUTS THE FUNCTIONS BUILT SO FAR USE: %s. Code and test data use exactly "
                         "these tables and row layouts; do not invent another." % used[:500])
        lines = [x for x in (self.integration_text or "").splitlines() if x.strip()]
        if lines:
            said += (" THE FINISHED APP MUST PASS THESE INTEGRATION TESTS, which go through its entry "
                     "point: " + " | ".join(lines)[:900])
        return said

    def _style_facts(self, candidate=None):
        """How the saved pages and the stylesheet fit together: a dict, or None when not a web app.

        ``sheet`` is the stylesheet function's name, ``defined`` the classes it
        has a rule for, ``used`` the classes the page functions that are in
        use put into their HTML, ``missing`` the used ones without a rule.
        CANDIDATE, a build plan for the stylesheet, is judged in its place.
        Nothing is ``missing`` when the app loads a CSS framework.
        """
        if not self._app:
            return None
        tools = [t for t in self.registry.load() if not _is_kit(t)]
        sheet = self._stylesheet(tools)
        if sheet is None and candidate is not None:
            sheet = self._stylesheet([candidate])
        if sheet is None:
            return None
        dead = set(goalcheck.unused_functions(tools))
        used, framework = [], False
        for t in tools:
            if t["name"] == sheet["name"] or t["name"] in dead:
                continue
            framework = framework or any(w in t["definition"].lower() for w in visualcheck._FRAMEWORK)
            used += [c for c in visualcheck.html_classes(t["definition"]) if c not in used]
        source = candidate["definition"] if candidate and candidate.get("name") == sheet["name"] \
            else sheet["definition"]
        framework = framework or any(w in source.lower() for w in visualcheck._FRAMEWORK)
        defined = visualcheck.css_classes(source)
        return {"sheet": sheet["name"], "defined": defined, "used": used,
                "missing": [] if framework else [c for c in used if c not in defined]}

    def _style_problem(self, plan):
        """Why a candidate STYLESHEET cannot be saved: the pages use classes it has no rule for.

        This is what keeps the two sides from drifting apart: a stylesheet that
        is rewritten with new class names would pass its own tests and leave
        every page unstyled. Page functions are not held to it (a new page may
        need a new class); the stylesheet is brought up to date after them.
        """
        if not (isinstance(plan.get("definition"), str) and isinstance(plan.get("name"), str)):
            return None
        facts = self._style_facts(plan)
        if not facts or facts["sheet"] != plan["name"] or not facts["missing"]:
            return None
        return ("the stylesheet has no rule for %d class(es) that the saved pages use: %s. Add a "
                "rule for each under exactly these names (the pages are not changed here); an "
                "edit that adds the rules is enough"
                % (len(facts["missing"]), ", ".join(facts["missing"][:40])))

    ENTRY_POINTS = ("handle-request", "handle-command", "initial-state")

    def _is_repeat(self):
        """True when this exact prompt was already sent in this project (a Continue)."""
        mine = normalize_prompt(self.prompt)
        return any(normalize_prompt(g) == mine for g in self.prior_goals or [] if g)

    def _trim_repeat(self, plan):
        """On a prompt sent again, leave the functions that are already saved alone.

        Continue means "finish it". The planner, shown the same goal, plans the
        whole app again, and the build then spends its money rewriting helpers
        that worked (live build 9503ef3968: eight of ten planned steps were saved
        functions, and all ten failed). Steps for saved functions are dropped;
        the entry points stay, because they may have to call something new. A
        recovery round is not trimmed: fixing a saved helper is its purpose.
        """
        steps = plan.get("steps")
        if self._recovering or not isinstance(steps, list) or not self._is_repeat():
            return plan
        saved = {t["name"].lower() for t in self.registry.load() if not t.get("kit")}
        blamed = self._blamed()
        keep, dropped, entries = [], [], []
        for step in steps:
            name = (step.get("name") or "").lower() if isinstance(step, dict) else ""
            if name in self.ENTRY_POINTS and name in saved and name not in blamed:
                entries.append(step)         # rebuilt only when something new has to be wired in
            else:
                # a saved function the failed proofs point at is the work, not a repeat of it
                (dropped if name in saved and name not in blamed else keep).append(step)
        if any((x.get("name") or "").lower() not in saved for x in keep) or not blamed:
            keep += entries
        else:
            dropped += entries
        if not dropped or not keep:
            return plan                  # nothing saved was planned, or nothing would be left to do
        self.emit("plan_trimmed", kept_as_saved=[x.get("name") for x in dropped],
                  planned=[x.get("name") for x in keep if isinstance(x, dict)])
        return dict(plan, steps=keep)

    def _has_entry(self):
        return bool({t["name"] for t in self.registry.load()} & {"handle-request", "handle-command"})

    def _budget_left(self):
        """True while the build may still start a round of work of its own accord."""
        return (self.model_calls + RECOVERY_RESERVE_CALLS <= self.max_calls
                and self.cost_usd < 0.85 * self.max_usd
                and time.time() - self._t0 < 0.8 * self.max_seconds)

    def _recover(self):
        """Try the planned functions that failed again, within this build's limits.

        A build used to end at the first function it could not get right and
        wait for Continue, which starts over with no memory of what went wrong.
        Here the planner is shown each failed function with the values it
        returned and the values its tests expected, and is asked to decide what
        is really at fault before planning again: the test's hand-computed
        figures, a saved function it calls, or the approach. A round that
        builds none of the failed functions ends the recovery.
        """
        rounds = 0
        while self._failed_steps and rounds < MAX_RECOVERY_ROUNDS and self._budget_left():
            self._check_cancel()
            rounds += 1
            failed = list(dict.fromkeys(self._failed_steps))
            notes = {}
            for e in self.events:
                if e.get("kind") == "step_failed" and e.get("name") in failed:
                    notes[e["name"]] = " ".join((e.get("detail") or "").split())[:420]
            for n in failed:                 # its own last telling failure outranks the closing one
                if self._evidence.get(n.lower()):
                    notes[n] = self._evidence[n.lower()]
            self.emit("recovery", round=rounds, of=MAX_RECOVERY_ROUNDS, failed=failed)
            listed = "; ".join("%s: %s" % (n, notes.get(n) or "no test result recorded") for n in failed)
            plan = self._ask(self._user_prompt(
                self._plan_note + " RECOVERY - these planned functions could not be built, each "
                "with its last failing test: %s. For EACH one decide what is really wrong before "
                "you plan it again. (1) If the value the code returned is the plausible one and "
                "the expected value was worked out by hand (money, interest, averages, long "
                "decimals), plan the function again and say in its spec to test it with values "
                "you can verify exactly or with property tests. (2) If a SAVED function it calls "
                "returns something else than the code assumed (text where a number was needed, a "
                "whole number for \"6.5\", a fraction where a percentage was meant), first plan a "
                "step that FIXES that saved function under its SAME name with a test for this "
                "case, or say in the spec how to call it correctly. (3) Otherwise plan it with a "
                "simpler approach or in smaller parts. Reply with action plan, at most %d steps, "
                "functions that others call first." % (listed, self._max_steps), full=True),
                "recovery", deep=True)
            if plan.get("action") == "build":
                plan = {"action": "plan", "steps": [{
                    "name": plan.get("name", ""),
                    "spec": plan.get("description") or plan.get("name") or ""}]}
            if plan.get("action") != "plan":
                break
            built_before = len(self._built)
            self._failed_steps, self._recovering = [], True
            try:
                self._run_steps(plan)
            finally:
                self._recovering = False
            rebuilt = {n for n, _ in self._built[built_before:]}
            # a function that failed before stays failed unless this round saved it
            self._failed_steps = [n for n in failed if n not in rebuilt]
            self.emit("recovery_done", round=rounds, rebuilt=sorted(rebuilt & set(failed)),
                      still_failed=list(self._failed_steps))
            if not rebuilt & set(failed):
                break                        # no progress: another round would repeat this one
        if rounds and not self._failed_steps and self.state == "failed":
            self.state = "running"           # everything that failed was built after all

    def _fit_problem(self, plan):
        """Why a candidate may not run beside the saved functions, or does not fit them.

        It may not touch functions it does not own (the checker, the kit, the
        other saved tools all live in the same Lisp process), and a call of a
        saved function has to pass the number of arguments that function takes.
        """
        definition, name = plan.get("definition"), plan.get("name")
        if not isinstance(definition, str) or not isinstance(name, str):
            return None
        tools = self.registry.load()
        found = lispstyle.trust_problems(
            definition, reserved=[t["name"] for t in tools if t["name"] != name])
        if found:
            hint = (" To read a number out of text call (number-from-string text)."
                    if "read" in found[0] or "parse" in found[0] else "")
            return "not allowed beside the harness's own functions: " + found[0] + "." + hint
        wrong = interfaces.call_arity_problems(definition, tools)
        if wrong:
            return wrong[0]["detail"]
        return self._idle_tests(plan)

    def _idle_tests(self, plan):
        """Why the tests of an app handler prove nothing, or None.

        A function the app's entry point hands a request or a command to
        answers with text. Tests that only check that it answers at all (expect
        T from a type check) pass for a wrong answer as readily as for a right
        one. At least one test has to compare the answer with something.
        """
        if not self._proving:
            return None                      # asked for in a round on failed proofs; a first draft is judged by the qualifier
        made = qualify._defun(plan)
        tests = [t for t in plan.get("tests") or [] if isinstance(t, dict)]
        if not made or not tests:
            return None
        params = made[0]
        if not (params[-2:] == ["state", "now"] and len(params) == 3 or params == ["request", "state"]):
            return None
        name = plan["name"].lower()
        for t in tests:
            tree = qualify._parse(t.get("call"))
            if tree is not None and qualify._says_something(tree, name, t.get("expect")):
                return None
        key = ":output" if params[-1] == "now" else ":body"
        return ("every test of %s would pass whatever it answers: at least one test must compare the %s "
                "with concrete text, for example expect the whole plist, or use a property test such as "
                "(let ((r (%s ...))) (and (search \"Total\" (getf r %s)) t))"
                % (plan["name"], key, plan["name"], key))

    def _check_app(self):
        """Zero-token checks of the finished app as a whole.

        It is tried the way a visitor would use it (sign in, a wrong password,
        add something, follow the links), and its functions are compared with
        each other (routes, call arities, state tables). A function called
        handle-login proves nothing; a login that lets the demo user in and
        keeps a wrong password out does.
        """
        import mount                               # mount imports this module
        tools = self.registry.load()
        if any(t["name"] == "handle-request" for t in tools):
            folder = Path(tempfile.mkdtemp(prefix="gg-accept-"))
            try:
                app = mount.MountedApp(self.registry, mount.StateStore(folder / "state.sqlite"),
                                       run_lisp=self.worker_fn)
                results = acceptance.run_scenarios(app)
                try:
                    self._web_state = app._state()       # the data the app kept while it was visited
                except Exception:  # noqa: BLE001
                    self._web_state = None
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            self._accept = dict(acceptance.summarize(results), results=results)
            self.emit("acceptance", **self._accept)
        self._iface = interfaces.check(tools)
        self.emit("interface_check", problems=self._iface[:20])
        self._check_requirements()
        self._check_integration()
        self._qualify()

    # Proofs that decide whether a build ends as done (the others are reported only):
    # a look at screenshots is a model's opinion and never fails a build by itself.
    DECIDING_PROOFS = ("answers", "wired", "commands", "replay", "state", "integration", "heldout",
                       "visitor", "fit", "requirements", "goal")

    def _qualify(self, announce=True):
        """Collect the proofs of doneness for the app as it is saved now (see qualify.py)."""
        import mount                               # mount imports this module
        tools = self.registry.load()
        names = {t["name"] for t in tools}
        planned = {(x.get("name") or "").lower() for e in self.events
                   if e.get("kind") == "plan" and not e.get("sub") for x in e.get("steps") or []}
        built = list(dict.fromkeys(n for n, _ in self._built if n.lower() in planned))
        command = None
        if "handle-command" in names:
            folder = Path(tempfile.mkdtemp(prefix="gg-qual-"))
            try:
                app = mount.MountedApp(self.registry, mount.StateStore(folder / "state.sqlite"),
                                       run_lisp=self.worker_fn)
                command = qualify.command_proofs(tools, app.run_command, self.worker_fn,
                                                 self.registry.prelude(), GG_CHECK, read_state=app._state)
            except Exception as exc:  # noqa: BLE001 - a proof that cannot run proves nothing
                command = ([{"id": "commands", "label": "Every command the app offers is one it recognises",
                             "ok": None, "detail": "the commands could not be tried (%s)" % type(exc).__name__}], [])
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        self._qual = qualify.qualify(
            tools, planned_built=built,
            smoke_ok=bool(self._smoke_ok) if self._smoke_ran else None,
            accept=self._accept, iface=self._iface,
            reqs=self._reqs["summary"] if self._reqs else None,
            screens=self._visual["done"] if self._visual["checked"] else None,
            command=command, state=self._web_state,
            integ=self._integ["summary"] if self._integ else None,
            heldout=self._held["summary"] if self._held else None)
        self._state_note = (self._qual.get("counts") or {}).get("state_facts") or ""
        self._real_rows = self._qual.get("real_rows") or {}
        look = (self._qual["verdict"], [(p["id"], p["ok"], p["detail"]) for p in self._qual["proofs"]])
        if announce and look != self._qual_said:        # the same result is not announced twice
            self._qual_said = look
            self.emit("qualification", **self._qual)
        return self._qual

    def _proof_facts(self):
        """What the app as saved fails right now, found without a model call, for the planner."""
        try:
            self.emit("precheck")
            self._check_app()
        except Exception:  # noqa: BLE001 - facts are a help to the planner, never a reason to stop
            return []
        facts = [text.rstrip(".") + "." for i, text in self._disproven() if i != "wired"]
        self._behaviour_fixed = False
        return facts

    def _disproven(self):
        """The failed proofs that decide the build, as ``[(id, sentence)]``."""
        return [(p["id"], "%s: %s" % (p["label"], p["detail"]))
                for p in (self._qual or {}).get("proofs", [])
                if p["ok"] is False and p["id"] in self.DECIDING_PROOFS]

    def _seal(self):
        """A build is done only when no deciding proof failed; otherwise it says what is not shown."""
        if not self._smoke_ran or not self._smoke_ok:
            return
        self._retire_orphans()
        self._qualify()                            # with the last look at the screenshots in it
        self._reveal_held()
        failed = self._disproven()
        if failed and self.state == "running":
            self.state, self._incomplete = "failed", True
            self.emit("gave_up", attempts=0, app=True, detail=(
                "Built, but not proven done. " + " ".join(text for _, text in failed)[:900]),
                hint="Continue works on exactly these." + (
                    " If an integration test expects the wrong thing, change or delete it under "
                    "'Your requirements'." if any(i == "integration" for i, _ in failed) else ""))

    def _ask_review(self, only=None):
        """Ask whether what is saved does what the user asked: the list of what is missing, or None.

        ONLY holds the points an earlier review of this build found; the question
        is then which of THOSE are still open, and nothing new may be raised. In
        the first live builds every round met the point it was given and was
        handed a stricter one (give the capacity; then the voltage; then "a table
        cannot hold every battery"), so no build could end. What a build owes is
        what its first review found.
        """
        goals = [g for g in dict.fromkeys(list(self.prior_goals or []) + [self.prompt]) if g][-4:]
        lines = []
        for tool in [t for t in self.registry.load() if not t.get("kit")][-24:]:
            parts = lispstyle.defun_parts(tool.get("definition") or "")
            lines.append("TOOL %s (%s): %s" % (tool["name"], " ".join(parts[1]) if parts else "?",
                                              " ".join((tool.get("description") or "").split())[:160]))
            for test in (tool.get("tests") or [])[:3]:
                lines.append("   tested: %s => %s" % (" ".join(str(test.get("call")).split())[:220],
                                                      " ".join(str(test.get("expect")).split())[:120]))
        shown = next((e for e in reversed(self.events) if e["kind"] == "result"), None)
        answer = "%s => %s" % (shown.get("call"), shown.get("value") if shown.get("ok") else
                               "an error: %s" % str(shown.get("error"))[:160]) if shown else "nothing"
        again = ""
        if only:
            again = ("\nAN EARLIER REVIEW OF THIS BUILD FOUND THE POINTS BELOW MISSING, AND THEY WERE WORKED "
                     "ON SINCE. Check ONLY these points against what is built now. List the ones that "
                     "are still missing, in the same words, and raise nothing new; when none of them "
                     "is, \"met\" is true.\n%s" % "\n".join("- " + p for p in only))
        try:
            reply = self._ask("WHAT THE USER ASKED (latest last):\n%s\nWHAT WAS BUILT:\n%s\n"
                              "THE ANSWER SHOWN TO THE USER: %s%s" % (
                                  "\n".join("- " + " ".join(g.split())[:500] for g in goals),
                                  "\n".join(lines)[:6000], answer[:500], again),
                              "goal-review", system=GOAL_REVIEW_SYSTEM)
        except BadReply:
            return None
        missing = reply.get("missing") if isinstance(reply, dict) else None
        if not isinstance(missing, list):
            return None
        if reply.get("met") is True:
            return []                             # the reviewer's own verdict; its remarks are not demands
        found = [" ".join(str(x).split())[:300] for x in missing if str(x).strip()][:4]
        return found[:len(only)] if only else found

    def _own_example(self):
        """A sentence that hands the user's earlier words to the call that answers them."""
        earlier = [g for g in dict.fromkeys(self.prior_goals or []) if g and g != self.prompt][-3:]
        if not earlier:
            return ""
        return (" When the goal itself names no example, use the latest one in the user's earlier "
                "words, with their numbers: " + " | ".join(" ".join(g.split())[:240] for g in earlier))

    def _goal_round(self, missing):
        """Plan and build what a review found missing, then answer the user's question again."""
        self._goal_missing = list(missing)
        self._fixing = True                   # a part that fails is noted; what is saved stays
        try:
            plan = self._ask(self._user_prompt(
                self._plan_note + " A REVIEW OF WHAT WAS BUILT AGAINST THE USER'S WORDS FOUND THIS "
                "MISSING: %s. Plan ONLY the functions to add or change so that it is there (action "
                "plan, at most %d steps): change a saved function under its SAME name, and put the "
                "top-level function last." % ("; ".join(missing), self._max_steps), full=True),
                "goal-fix", deep=True)
            if plan.get("action") == "build":
                plan = {"action": "plan", "steps": [{
                    "name": plan.get("name", ""),
                    "spec": "%s. It must also: %s" % (plan.get("description") or plan.get("name") or "",
                                                      "; ".join(missing))}]}
            if plan.get("action") != "plan" or not self._run_steps(plan):
                return False
            final = self._ask(self._user_prompt(
                "The functions are built and saved. Now answer the user's goal: reply with action use "
                "and ONE call of the top-level tool on the user's own example or numbers."
                + self._own_example()), "final")
            if final.get("action") == "use" and final.get("call"):
                self._finish_call(final["call"], self.registry.prelude())
            return True
        finally:
            self._fixing, self._goal_missing = False, []

    def _review_goal(self):
        """For a build that is not an app: is it what the user asked for? If not, build what is missing.

        Three functions that each pass tests written by their own author are not
        yet the calculator the user described. Live build abba36314e was asked
        for one where "the user can give you any battery specs and you try to
        fill in the variables", built one that needs all four values spelled
        out, and ended as done in 3.4 seconds with nothing having read the goal
        again. Here a reviewer call reads the goal, the functions with their
        tests, and the answer shown. What it finds missing is planned and built
        (at most MAX_GOAL_ROUNDS times); what is still missing after that keeps
        the build from ending as done.
        """
        wants = bool((self.requirements_text or "").strip())
        if not (self.goal_check or wants) or self._app or not self._built or self.state != "running" \
                or self._has_entry():
            return
        self.max_calls = max(self.max_calls, MAX_MODEL_CALLS_PLAN)
        missing, unmet, rounds, asked, owed, reviewed = None, [], 0, 0, None, False
        while True:
            if wants:
                # the user's own lines (a line may call a function: call (f 1) gives 2) come first
                self._check_requirements()
                unmet = ["the user's requirement '%s' is not met (%s)" % (
                    " ".join(r["text"].split()), (r.get("detail") or "").rstrip("."))
                    for r in self._unmet() if r.get("ok") is False][:4]
            found = None
            if self.goal_check and self._budget_left():
                found = self._ask_review(only=owed)
                if found is not None:
                    reviewed = True
                    if owed is None:
                        owed = list(found)        # what this build owes; later reviews raise nothing new
                    missing, asked = found, asked + 1
                    self.emit("goal_review", met=not missing, missing=missing, round=asked,
                              fixing=bool(missing) and rounds < MAX_GOAL_ROUNDS and self._budget_left())
            todo = unmet + list(found or [])
            if not todo or rounds >= MAX_GOAL_ROUNDS or not self._budget_left():
                break
            rounds += 1
            if not self._goal_round(todo):
                break
        if not reviewed and not wants:
            return                                # no usable review and no requirements: nothing is concluded
        proofs = []
        if wants and self._reqs:
            counts = self._reqs["summary"]
            bad = counts["unmet"] + counts["unchecked"]
            proofs.append({"id": "requirements", "label": "The requirements you wrote are met", "ok": not bad,
                           "source": "user", "detail": (
                               "%d of %d not met%s" % (counts["unmet"], counts["total"], ", %d could not be "
                                                       "checked" % counts["unchecked"] if counts["unchecked"] else "")
                               if bad else "all %d met, checked as written" % counts["total"])})
        if reviewed:
            self._goal = {"met": not missing, "missing": missing, "rounds": rounds}
            proofs.append({"id": "goal", "label": "A review of what was built against your words finds nothing "
                           "missing", "ok": not missing, "source": "model", "detail": (
                               "; ".join(missing)[:600] if missing else
                               "the functions, their tests and the answer were read against what you asked")})
        failed = [x for x in proofs if x["ok"] is False]
        verdict = "disproven" if failed else "proven"
        self._qual = {"verdict": verdict, "proofs": proofs, "transcript": [],
                      "failed": [x["id"] for x in failed], "counts": {}, "implicated": [], "real_rows": {},
                      "strength": qualify.strength_of(proofs, verdict),
                      "basis": ("Not done: %s." % "; ".join(x["label"] for x in failed) if failed
                                else "Proven by: %s." % "; ".join(x["label"] for x in proofs))}
        self.emit("qualification", **self._qual)
        if failed:
            self.state, self._incomplete = "failed", True
            said = unmet + list(missing or [])
            self.emit("gave_up", attempts=0, app=True, detail=(
                "Built, but it does not yet do what you asked: " + "; ".join(said)[:900]),
                hint="Continue works on exactly these.")

    def _retire_orphans(self):
        """Put away the functions that nothing in the app reaches and that this build did not make.

        A step that fails after it was split leaves its parts saved; a round of
        fixes writes a second lookup beside the first. After seven builds the
        first live project held 82 functions of which the app reached 26; the
        rest filled every prompt and their tests were held against the app. A
        function a whole build did not wire in is dead code. It is retired, not
        deleted, and the app has to answer and score as before without it.
        """
        try:
            tools = self.registry.load()
            names = {t["name"].lower() for t in tools}
            if not (self._app and self._smoke_ok and names & {"handle-request", "handle-command"}):
                return
            reach = qualify.reachable(tools)
            mine = {n.lower() for n, _ in self._built}
            gone = {t["name"]: "nothing in the app calls it" for t in tools
                    if not t.get("kit") and t["name"].lower() not in reach and t["name"].lower() not in mine}
            if not gone or len(reach) < 2:
                return
            before, snapshot = self._app_score(), self.registry.snapshot()
            retired = self.registry.retire(gone)
            said = self._qual_said
            prev_quiet = getattr(self._tl, "quiet", False)
            self._tl.quiet = True          # a check of our own: not news
            try:
                self._smoke()
                after = self._app_score()
                if not (after[0] >= before[0] and after[1] <= before[1]):
                    self.registry.restore(snapshot)
                    self._smoke()
                    return
            finally:
                self._tl.quiet = prev_quiet
                self._qual_said = said
            if retired:
                self.emit("retired", orphans=True,
                          tools=[{"name": n, "reason": gone[n]} for n in retired][:80])
        except (Cancelled, BudgetExhausted):
            raise
        except Exception:  # noqa: BLE001 - tidying up is never a reason to stop a build
            return

    def _surface(self, plan=None):
        """What the app offers its user, in a few lines: the planned parts and what is saved."""
        lines = []
        for step in (plan or {}).get("steps") or []:
            if isinstance(step, dict) and step.get("spec"):
                lines.append("planned: " + " ".join(str(step["spec"]).split())[:240])
        tools = self.registry.load()
        words = sorted(qualify.dispatch_map(tools))
        if words:
            lines.append("commands the app has today: " + ", ".join(words))
        paths = sorted({p for _, p in (interfaces.routes(tools).get("handled") or []) if isinstance(p, str)})
        if paths:
            lines.append("pages the app has today: " + ", ".join(paths[:20]))
        return "\n".join(lines[:16])

    def _ensure_integration(self, plan=None):
        """Have the project's integration tests written, once, before the code is."""
        if not self.write_integration:
            return
        # an app is proven as a whole, so its build has a plan's budget of calls, also when
        # the planner answered with one function (the spend and time limits still hold)
        self.max_calls = max(self.max_calls, MAX_MODEL_CALLS_PLAN)
        if not self._budget_left():
            return
        have = [x.strip() for x in (self.integration_text or "").splitlines() if x.strip()]
        saved = {t["name"] for t in self.registry.load()}
        planned = {(x.get("name") or "") for x in (plan or {}).get("steps") or [] if isinstance(x, dict)}
        self._plan_names = {n.lower() for n in planned}
        room = MAX_INTEGRATION_TOTAL - len(have)
        if have and (not (planned - saved) or room < 1 or self._is_repeat()):
            return                               # nothing new is being added: the tests it has stand
        names = saved | planned
        kind = "command-line" if "handle-command" in names else "web"
        goals = [g for g in dict.fromkeys(list(self.prior_goals or []) + [self.prompt]) if g][-4:]
        message = "APP KIND: %s app\nGOAL: %s\nWHAT THE APP OFFERS:\n%s" % (
            kind, " | ".join(" ".join(g.split())[:300] for g in goals), self._surface(plan))
        if have:
            message = ("APP KIND: %s app\nTHE APP IS BEING EXTENDED. NEW GOAL: %s\nWHAT THE APP OFFERS:\n%s\n"
                       "THE APP ALREADY HAS THESE TESTS, which stay as they are:\n%s\n"
                       "Write only 1 to %d NEW lines, for what the new goal adds. Do not repeat a test." % (
                           kind, " ".join(self.prompt.split())[:400], self._surface(plan), "\n".join(have),
                           min(MAX_INTEGRATION_MORE, room)))
        self._take_integration(message, have, kind,
                               min(MAX_INTEGRATION_MORE, room) if have else MAX_INTEGRATION_TESTS)

    def _run_lines(self, text):
        """Run lines of the requirements language against the saved app: ``(results, errors)``."""
        import mount                               # mount imports this module
        import requirements
        reqs, errors = requirements.parse(text)
        folders = []

        def fresh_app():
            folder = Path(tempfile.mkdtemp(prefix="gg-req-"))
            folders.append(folder)
            return mount.MountedApp(self.registry, mount.StateStore(folder / "state.sqlite"),
                                    run_lisp=self.worker_fn)

        def fresh_command():
            app = fresh_app()

            def run_words(words):
                out = app.run_command(list(words))
                if not out.get("ok"):
                    raise RuntimeError(out.get("error") or "the command failed")
                return out.get("output") or ""
            return run_words
        prelude = self.registry.prelude()
        saved = {t["name"] for t in self.registry.load()}

        def fresh_call():
            def evaluate(form):
                problem = safe_call_check(form, saved)
                if problem:
                    raise RuntimeError("not a call of a saved function: %s" % problem)
                env = self.worker_fn("%s\n%s" % (prelude, form) if prelude else form)
                if not env.get("ok"):
                    raise RuntimeError(" ".join(str(env.get("error") or "the call failed").split())[:300])
                return str(env.get("return_value") or "")
            return evaluate
        names = {t["name"] for t in self.registry.load()}
        try:
            results = requirements.run(
                reqs, app=fresh_app if "handle-request" in names else None,
                command=fresh_command if "handle-command" in names else None,
                call=fresh_call if names else None)
        finally:
            for folder in folders:
                shutil.rmtree(folder, ignore_errors=True)
        return results, errors

    def _check_integration(self):
        """Run the project's integration tests against the finished app."""
        import requirements
        text = self.integration_text or ""
        if not text.strip():
            self._integ = None
            return
        results, _ = self._run_lines(text)
        self._integ = {"results": results, "summary": requirements.summarize(results)}
        self.emit("integration", results=results, **self._integ["summary"])
        self._check_held()

    def _check_held(self):
        """Run the checks the builder is never shown."""
        import requirements
        if not (self.held_out_text or "").strip():
            self._held = None
            return
        results, _ = self._run_lines(self.held_out_text)
        self._held = {"results": results, "summary": requirements.summarize(results)}
        self.emit("held_out", results=results, **self._held["summary"])

    def _reveal_held(self):
        """A held-out check that still fails at the end has done its work: it becomes a shown test.

        Kept back for good, it would hold the build at "not done" with nothing
        the builder could act on. From the next build on it is an integration
        test like the others; the checks that pass stay held out.
        """
        failing = [" ".join(r["text"].split()) for r in (self._held or {}).get("results", [])
                   if r.get("ok") is False]
        if not failing:
            return
        shown = [x.strip() for x in (self.integration_text or "").splitlines() if x.strip()]
        kept_back = [x.strip() for x in (self.held_out_text or "").splitlines()
                     if x.strip() and " ".join(x.split()) not in failing]
        self.integration_text = "\n".join(shown + [x for x in failing if x not in shown]) + "\n"
        self.held_out_text = "\n".join(kept_back) + ("\n" if kept_back else "")
        for saver, text in ((self.save_integration, self.integration_text),
                            (self.save_held_out, self.held_out_text)):
            if saver:
                try:
                    saver(text)
                except Exception:  # noqa: BLE001
                    pass
        self.emit("heldout_revealed", lines=failing)

    def _check_requirements(self):
        """Run the user's own requirements against the finished app, as written."""
        import requirements
        text = self.requirements_text or ""
        if not text.strip():
            self._reqs = None
            return
        results, errors = self._run_lines(text)
        self._reqs = {"fingerprint": requirements.fingerprint(text), "results": results,
                      "summary": requirements.summarize(results), "errors": errors[:10]}
        self.emit("requirements", fingerprint=self._reqs["fingerprint"], results=results,
                  errors=errors[:10], **self._reqs["summary"])

    def _unmet(self):
        """The user's requirements the last check found unmet or could not check."""
        return [r for r in (self._reqs or {}).get("results", []) if r.get("ok") is not True]

    def _app_score(self):
        """``(answers, failed visitor checks)``: what a round of fixes must not make worse."""
        return (bool(self._smoke_ok), (self._accept or {}).get("failed", 0)
                + len([r for r in self._unmet() if r.get("ok") is False])
                + int(((self._integ or {}).get("summary") or {}).get("unmet") or 0)
                + int(((self._held or {}).get("summary") or {}).get("unmet") or 0)
                + self._proof_debt())

    def _proof_debt(self):
        """How much the command proofs still owe: failing replays and commands that do not work.

        A dispatcher rewritten so that no test can be replayed any more has not
        fixed the failing replays, it has hidden them: they stay owed. ("wired"
        is not counted: rebuilding a function nothing called makes nothing worse.)
        """
        counts = (self._qual or {}).get("counts") or {}
        total = int(counts.get("replay_total") or 0)
        self._replay_seen = max(self._replay_seen, total)
        lost = self._replay_seen if self._replay_seen and not total else 0
        return int(counts.get("replay_failed") or 0) + int(counts.get("commands_bad") or 0) + lost

    def _guarded_fix(self, plan, why):
        """Build PLAN as a round of fixes and keep it only if the app did not get worse.

        The registry is put back as it was when the app stops answering or a
        visitor check that passed now fails. Returns True when the round was kept.
        """
        before, snapshot = self._app_score(), self.registry.snapshot()
        self._fixing = True
        try:
            built = self._run_steps(plan)
        except (BudgetExhausted, Cancelled):
            # cut short: what the round had already saved is judged like a finished round, or a
            # half-made change stays in the app unjudged (live build 71e6ca92e2 left an entry
            # point behind that no longer knew four of its commands)
            self._fixing = False
            try:
                self._smoke()
                after = self._app_score()
                if not (after[0] >= before[0] and after[1] <= before[1]):
                    self._roll_back(snapshot, "the round of fixes was cut short and had made the app worse")
            except Exception:  # noqa: BLE001 - the limit that was hit is what gets reported
                pass
            raise
        finally:
            self._fixing = False
        if not built:
            return False
        self._smoke()
        after = self._app_score()
        if after[0] >= before[0] and after[1] <= before[1]:
            return True
        reason = ("the app stopped answering" if not after[0] else
                  "%d check(s) that passed before the %s now fail: %s" % (
                      after[1] - before[1], why,
                      "; ".join((self._accept or {}).get("failed_labels", [])[:3])))
        self._roll_back(snapshot, reason)
        return False

    def _roll_back(self, snapshot, reason):
        restored = self.registry.restore(snapshot)
        self.emit("visual_rollback", reason=reason, restored=restored)
        self._visual["rolled_back"] = reason
        self._built = [(n, t) for n, t in self._built if n not in restored]
        self._smoke()                                # the checks describe the restored app again

    def _fixable(self):
        """What a round of fixes can act on right now, as sentences (empty when nothing)."""
        failed = [r for r in (self._accept or {}).get("results", []) if r.get("ok") is False]
        faults = [p for p in self._iface if p.get("kind") in ("dead-route", "method-mismatch", "arity", "missing-helper")]
        unmet = [r for r in self._unmet() if r.get("ok") is False]
        unproven = [text.rstrip(".") for i, text in self._disproven()
                    if i in ("wired", "commands", "replay", "state")]
        unproven += ["the integration test '%s' fails (%s)" % (
            " ".join(r["text"].split()), (r.get("detail") or "").rstrip("."))
            for r in (self._integ or {}).get("results", []) if r.get("ok") is False][:4]
        held = [r["text"] for r in (self._held or {}).get("results", []) if r.get("ok") is False]
        if held:
            words = sorted(qualify.typed_commands(held)) or sorted(
                {p for text in held for p in re.findall(r"(?:GET|POST)\s+(/\S*)", text, re.I)})
            unproven.append("%d check%s that the builder is not shown fail%s; %s what is typed there: %s"
                            % (len(held), "" if len(held) == 1 else "s", "s" if len(held) == 1 else "",
                               "this is" if len(words) == 1 else "these are", ", ".join(words) or "unknown"))
        idle = ((self._qual or {}).get("counts") or {}).get("uncovered") or []
        found = ["the user's requirement '%s' is not met (%s)" % (
                     " ".join(r["text"].split()), (r.get("detail") or "").rstrip(".")) for r in unmet[:5]] + \
            unproven[:5] + \
            ["%s (%s)" % (r["label"], r["detail"]) for r in failed[:4]] + \
            [p["detail"].rstrip(".") for p in faults[:4]]
        if idle and not found:
            # nothing fails, but nothing is shown either: the tests have to start saying something
            found.append("the tests of the functions behind these commands would pass whatever the command "
                         "printed: %s. Build each of those functions again under its SAME name, with the same "
                         "behaviour and with tests that compare what it prints with concrete text"
                         % ", ".join(idle[:6]))
        return found

    def _ready_lines(self, name, tools):
        """The integration tests that can be run now and that go through the function NAME."""
        lines = [x.strip() for x in (self.integration_text or "").splitlines() if x.strip()]
        names = {t["name"].lower() for t in tools}
        if not lines or not names & {"handle-command", "handle-request"}:
            return []
        if "handle-command" not in names:
            # a page is asked for by its path; only the whole set says something about one function
            paths = {p for _, p in (interfaces.routes(tools).get("handled") or []) if isinstance(p, str)}
            asked = lambda line: set(re.findall(r"(?:GET|POST)\s+(/\S*)", line, re.I))  # noqa: E731
            return [x for x in lines if name == "handle-request" and asked(x) and asked(x) <= paths]
        by_word = {w: (info.get("handler") or "").lower() for w, info in qualify.dispatch_map(tools).items()}
        out = []
        for line in lines:
            words = qualify.typed_commands([line])
            if not words or not words <= set(by_word):
                continue                         # it types a command the app does not have yet
            through = qualify.reachable(tools, tuple(by_word[w] for w in words if by_word[w]))
            if name == "handle-command" or name in through:
                out.append(line)
        return out

    def _connect(self, step, retry=True):
        """A quick check that the function just built fits the others; one rebuild if it does not.

        Every function passes its own tests on data those tests made up. The
        moment it is saved it is tried on what the others really produce: the
        rows its tests assume are compared with theirs, each handler is run on
        the state another handler really returns, and the integration tests
        that go through it are run if the app can already run them. No model
        call is made unless something does not fit.
        """
        name = (step.get("name") or "").lower()
        if not (self._app and self.connect_checks and name):
            return
        faults, chains, lines = [], [], []
        try:
            tools = self.registry.load()
            if not any(t["name"].lower() == name for t in tools):
                return
            if {t["name"].lower() for t in tools} & {"handle-request", "handle-command"}:
                reach = qualify.reachable(tools) | {n.lower() for n, _ in self._built} | {name}
                tools = [t for t in tools if t.get("kit") or t["name"].lower() in reach]
            faults += qualify.layout_faults(tools, name, self._real_rows)
            chains = qualify.chain_checks(tools, name)
            ran = qualify.run_chains(chains, self.registry.prelude(), self.worker_fn)
            faults += [detail for ok, detail in ran if ok is False]
            chains = [c for c, (ok, _) in zip(chains, ran) if ok is not None]
            lines = self._ready_lines(name, tools)
            if lines:
                results, _ = self._run_lines("\n".join(lines))
                failing = [r for r in results if r.get("ok") is False]
                if name not in ("handle-command", "handle-request") or not failing:
                    faults += ["the integration test '%s' fails (%s)" % (
                        " ".join(r["text"].split()), (r.get("detail") or "").rstrip(".")) for r in failing]
                else:
                    # the entry point only hands on: what fails behind it is told, and left to the
                    # proof at the end, which knows which handler each test goes through
                    self.emit("connection", name=name, chains=len(chains), lines=len(lines), entry=True,
                              faults=["%s (%s)" % (" ".join(r["text"].split()), (r.get("detail") or "")[:160])
                                      for r in failing][:6])
                    self._connections[name] = {"faults": 0, "rebuilt": False}   # the integration row tells it
                    return
        except (Cancelled, BudgetExhausted):
            raise
        except Exception:  # noqa: BLE001 - a check that cannot be made is no reason to stop a build
            return
        faults = list(dict.fromkeys(faults))
        again = bool(faults) and retry and not self._fixing and name not in self._reconnected \
            and self._budget_left()
        self.emit("connection", name=name, chains=len(chains), lines=len(lines), faults=faults[:6],
                  rebuilding=again, second=not retry)
        self._connections[name] = {"faults": len(faults), "rebuilt": not retry or bool(
            (self._connections.get(name) or {}).get("rebuilt"))}
        if not again:
            return
        self._reconnected.add(name)
        self._connect_note[name] = "; ".join(faults)[:900]
        try:
            rebuilt = self._build_step(step, 0)
        finally:
            self._connect_note.pop(name, None)
        if rebuilt:
            self._connect(step, retry=False)

    def _cover_integration(self):
        """Ask for integration tests for the commands that no test types yet (once per build)."""
        if not self.write_integration or self._integ_covered or not self._budget_left():
            return
        self._integ_covered = True
        tools = self.registry.load()
        have = [x.strip() for x in (self.integration_text or "").splitlines() if x.strip()]
        room = MAX_INTEGRATION_TOTAL - len(have)
        missing = sorted(set(qualify.dispatch_map(tools)) - qualify.typed_commands(have) - {"help"})
        if not have or not missing or room < 1:
            return                               # with none at all, the next build writes the first set
        said = {t["name"].lower(): " ".join((t.get("description") or "").split())[:120] for t in tools}
        by_word = {w: (info.get("handler") or "").lower() for w, info in qualify.dispatch_map(tools).items()}
        limit = min(MAX_INTEGRATION_MORE, room, len(missing))
        self._take_integration(
            "APP KIND: command-line app\nGOAL: %s\nWHAT THE APP OFFERS:\n%s\n"
            "THE APP ALREADY HAS THESE TESTS, which stay as they are:\n%s\n"
            "NO TEST TYPES THESE COMMANDS YET:\n%s\n"
            "Write 1 to %d NEW lines so that each of those commands is typed in a test, where possible "
            "chained after a command that stores what it shows. Do not repeat a test." % (
                " ".join(self.prompt.split())[:400], self._surface(), "\n".join(have),
                "\n".join("%s: %s" % (w, said.get(by_word.get(w) or "", "")) for w in missing[:8]), limit),
            have, "command-line", limit)

    def _grounded(self, line, step):
        """LINE as it may be kept: itself, or its "works" form when what it expects is a guess.

        The tests are written before the code, so their author has never seen
        what the app prints. In the first live project three of five expected a
        heading or a format of the author's own making ("Schedule", "Report",
        "150000,6.5,30"), the app printed its own words, and seven builds spent
        $1.75 trying to print the guess. Text that was typed in the same line
        has to come back; so does the name of a command in a help text, and a
        text the goal itself puts in quotes. Anything else is not known.
        """
        if step.get("kind") != "command" or step.get("expect") != "prints":
            return line
        want = " ".join(str(step.get("value") or "").split())
        # what was typed AFTER each command word: the word itself ("report") says nothing about the output
        typed = " ".join(list(step.get("words") or [])[1:] + list(step.get("then") or [])[1:])
        tools = self.registry.load()
        commands = set(qualify.dispatch_map(tools)) | {
            n[4:] for n in {t["name"].lower() for t in tools} | self._plan_names if n.startswith("cmd-")}
        goals = " ".join(list(self.prior_goals or []) + [self.prompt])
        asked = (list(step.get("then") or []) or list(step.get("words") or []) or [""])[0].lower()
        listed = asked == "help" and want.lower() in commands      # a help text names the commands
        if want and (want.lower() in typed.lower() or listed or '"%s"' % want in goals):
            return line
        return 'run "%s"%s works' % (" ".join(step["words"]), ' then run "%s"' % " ".join(step["then"])
                                     if step.get("then") else "")

    def _take_integration(self, message, have, kind, limit):
        """Ask for integration tests and keep the lines that can be run as written."""
        import requirements
        try:
            reply = self._ask(message, "integration-tests", system=INTEGRATION_SYSTEM)
        except BadReply:
            return
        lines = reply.get("lines") if isinstance(reply, dict) else None
        kept, eased = [], []
        for line in lines if isinstance(lines, list) else []:
            line = " ".join(str(line).split())
            if not line or line.lower().startswith("scenario"):
                continue
            parsed, _ = requirements.parse(line)
            wrong_kind = line.lower().startswith("run") != (kind == "command-line")
            if not (len(parsed) == 1 and parsed[0].get("steps") and not wrong_kind):
                continue                         # a line that does not parse is dropped, never guessed at
            sure = self._grounded(line, parsed[0]["steps"][0])
            if sure != line:
                eased.append(line)
            if sure not in kept + have:
                kept.append(sure)
        kept = kept[:limit]
        hidden = []
        if self.hold_out and not have and len(kept) >= 4 and not (self.held_out_text or "").strip():
            hidden = kept[2::3]
            kept = [x for x in kept if x not in hidden]
            self.held_out_text = "\n".join(hidden) + "\n"
            if self.save_held_out:
                try:
                    self.save_held_out(self.held_out_text)
                except Exception:  # noqa: BLE001 - they still count for this build
                    pass
        self.emit("integration_written", lines=kept, dropped=len(lines or []) - len(kept) - len(hidden),
                  added=bool(have), eased=eased[:8], held_out=len(hidden))
        if not kept:
            return
        self.integration_text = "\n".join(have + kept) + "\n"
        if self.save_integration:
            try:
                self.save_integration(self.integration_text)
            except Exception:  # noqa: BLE001 - they still count for this build
                pass

    def _integration_blame(self):
        """The handlers of the commands that failing integration tests type."""
        failing = [r["text"] for r in (self._integ or {}).get("results", []) if r.get("ok") is False] + \
            [r["text"] for r in (self._held or {}).get("results", []) if r.get("ok") is False]
        if not failing:
            return set()
        tools = self.registry.load()
        by_word = {w: info.get("handler") for w, info in qualify.dispatch_map(tools).items()}
        typed = {m.split()[0] for text in failing for m in re.findall(r'run\s+"([^"]+)"', text) if m.split()}
        return {by_word.get(w) for w in typed} - {None}

    def _trim_fix(self, plan):
        """Leave saved functions that no failed proof points at out of a round of fixes.

        Asked to fix one command, the planner planned four, three of which had
        just been rebuilt and worked; the round made the app worse and had to be
        undone (live build 71b6248694). New functions and the ones the proofs
        name stay; other saved functions are not this round's business.
        """
        steps = plan.get("steps")
        blamed = self._blamed()
        if not isinstance(steps, list) or not blamed:
            return plan
        saved = {t["name"].lower() for t in self.registry.load() if not t.get("kit")}
        text = " ".join(self._look_problems or []).lower()
        keep, dropped, entries = [], [], []
        for step in steps:
            name = (step.get("name") or "").lower() if isinstance(step, dict) else ""
            mentioned = bool(name) and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(name), text) is not None
            wanted = name not in saved or name in blamed or mentioned
            if name in self.ENTRY_POINTS and not wanted:
                entries.append(step)             # needed only if something new has to be wired in
            else:
                (keep if wanted else dropped).append(step)
        new = [x for x in keep if (x.get("name") or "").lower() not in saved]
        if not keep:
            return plan
        keep.sort(key=lambda x: (x.get("name") or "").lower() not in self.ENTRY_POINTS)
        # A round is judged as a whole and undone as a whole, so it is kept small: seven live
        # builds planned five to ten handlers per round, ran out of calls inside the round and
        # were never judged at all. What is left over is taken up by the next round.
        later = keep[MAX_FIX_STEPS:]
        keep = keep[:MAX_FIX_STEPS] + (entries if new else [])
        dropped += [] if new else entries
        if dropped or later:
            self.emit("plan_trimmed", kept_as_saved=[x.get("name") for x in dropped],
                      planned=[x.get("name") for x in keep if isinstance(x, dict)], fix=True,
                      later=[x.get("name") for x in later])
        return dict(plan, steps=keep)

    def _blamed(self):
        """The saved functions the failed proofs and the failing integration tests point at."""
        return {n.lower() for n in (self._qual or {}).get("implicated") or []} | \
            {n.lower() for n in self._integration_blame()}

    def _repair_only(self, plan):
        """True when PLAN only rebuilds saved functions of an app whose proofs fail."""
        steps = plan.get("steps")
        if not (self._app and isinstance(steps, list) and steps and self._has_entry() and self._disproven()):
            return False
        saved = {t["name"].lower() for t in self.registry.load()}
        return all(isinstance(x, dict) and (x.get("name") or "").lower() in saved for x in steps)

    def _problems_of(self, step):
        """The failed checks that name the function of STEP or a command it handles; else the first two."""
        name = (step.get("name") or "").lower()
        words = [w for w, info in qualify.dispatch_map(self.registry.load()).items()
                 if (info.get("handler") or "").lower() == name]
        mine = [p for p in self._look_problems or [] if any(
            re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(x), p.lower()) for x in [name] + words if x)]
        return mine or list(self._look_problems or [])[:2]

    def _behaviour_fix(self, round_no=1, stuck=False):
        """One round of fixes for what the zero-token checks found broken."""
        found = self._fixable()               # the user's own requirements come first, as written
        if self._behaviour_fixed or not found or self.model_calls >= self.max_calls:
            return
        self._behaviour_fixed = True
        self._look_problems = found
        self.emit("behaviour_fix", problems=found, round=round_no, stuck=bool(stuck))
        plan = self._ask(self._user_prompt(
            self._plan_note + (" THE LAST ROUND OF FIXES LEFT EXACTLY THESE FAILURES IN PLACE, so do not "
                               "plan it again: change the OTHER side of each mismatch, or write the "
                               "function at fault again from nothing." if stuck else "") +
            " THE FINISHED APP WAS TRIED AND THESE CHECKS FAILED: %s. Plan "
            "ONLY the changes that fix them (action plan, at most %d steps): name each saved "
            "function to change with its SAME name, add new ones only if needed, and include "
            "handle-request when a route is missing." % ("; ".join(found), self._max_steps),
            full=True), "behaviour-fix", deep=True)
        if plan.get("action") == "build":
            plan = {"action": "plan", "steps": [{
                "name": plan.get("name", ""),
                "spec": "%s. Fixes: %s" % (plan.get("description") or plan.get("name") or "",
                                           "; ".join(found))}]}
        if plan.get("action") == "plan":
            plan = self._trim_fix(plan)
            self._proving = True
            try:
                self._guarded_fix(plan, "fixes")
            finally:
                self._proving = False

    def _finish_app(self):
        """After the app answers: fix what the proofs found, style it, look at it, then seal it."""
        self.max_calls = max(self.max_calls, MAX_MODEL_CALLS_PLAN)
        last, same = None, 0
        for round_no in range(1, MAX_FIX_ROUNDS + 1):
            now = self._fixable()
            if not now or not self._budget_left():
                break
            same = same + 1 if now == last else 0
            if same >= 2:
                break                        # twice the same failures: more of the same will not help
            last = now
            self._behaviour_fixed = False
            self._behaviour_fix(round_no, stuck=same > 0)
        self._style_repair()
        self._visual_review()
        self._seal()

    def _style_repair(self):
        """After the app answers: give the stylesheet a rule for every class the pages use.

        One step, built like any other (so tested, and held to ``_style_problem``),
        and only when the saved code shows the gap. A failure leaves the build as it is.
        """
        facts = self._style_facts()
        if not facts or not facts["missing"] or self.model_calls >= self.max_calls:
            return False
        self.emit("style_repair", sheet=facts["sheet"], missing=facts["missing"][:40])
        self._fixing, was_in_step = True, self._in_step
        self._in_step = True
        try:
            if not self._build_step({"name": facts["sheet"], "spec": (
                "(%s) -> the app's stylesheet text. Keep what it has and ADD a rule for each "
                "of these classes, which the pages use and it does not style: %s"
                % (facts["sheet"], ", ".join(facts["missing"][:40])))}, 0):
                self._fix_failed.append(facts["sheet"])       # the saved stylesheet stays
                self.emit("step_failed", name=facts["sheet"], detail=(
                    (self._last_failure or {}).get("detail") or "")[:400])
        finally:
            self._fixing, self._in_step = False, was_in_step
        return True

    def _stylesheet(self, tools):
        """The saved function that returns the app's CSS, or None."""
        for t in tools:
            parts = lispstyle.defun_parts(t["definition"])
            if parts and not parts[1] and re.search(r"css|style", t["name"], re.I) and \
                    visualcheck.css_classes(t["definition"]):
                return t
        return None

    def _class_note(self, step):
        """What a step has to know so that pages and stylesheet use the SAME class names.

        A page step is told which classes the saved stylesheet defines; the
        stylesheet step is told which classes the saved pages use. Empty for
        anything that is not a web app, and before a stylesheet exists.
        """
        if not self._app:
            return ""
        tools = [t for t in self.registry.load() if not _is_kit(t)]
        sheet = self._stylesheet(tools)
        name = (step.get("name") or "").lower()
        if sheet is None:
            return ""
        if name == sheet["name"].lower():
            used = (self._style_facts() or {}).get("used") or []     # the pages in use, not dead ones
            return (" THE SAVED PAGES USE THESE CLASSES: %s. Keep a rule for every one of them "
                    "under exactly these names." % ", ".join(used[:70])) if used else ""
        if re.match(r"handle-|initial-state$", name):
            return ""
        have = visualcheck.css_classes(sheet["definition"])
        return (" THE STYLESHEET %s DEFINES ONLY THESE CLASSES: %s. Use these names: a class "
                "it does not define gets no styling." % (sheet["name"], ", ".join(have[:70]))) if have else ""

    def _build_one(self, step, depth):
        """Build one planned tool; on failure split it once into smaller tools."""
        spec = step["spec"]
        changing = depth == 0 and self._saved(step.get("name"))
        ahead = self._drafts.pop(step.get("name"), None) if depth == 0 else None
        if ahead and ahead[1].result() is not None:
            first = self._ask(ahead[0], "step", prefetched=ahead[1].result())
        else:
            first = self._ask(self._step_prompt(step) if depth == 0
                              else self._user_prompt(self.BUILD_STEP, goal=spec),
                              "step" if depth == 0 else "sub-step")
        self.emit("decision", action=first.get("action"), plan=first)
        if first.get("action") != "build":
            if changing:
                # asked to change a saved tool and the model kept it: say so
                self._kept.append(step["name"])
                self.emit("step_kept", name=step["name"],
                          why=str(first.get("why") or "")[:300])
            return True               # the model says it already exists
        if depth == 0:
            self._await_callees(step, first)
        if self._build_loop(first, self.registry.prelude(), goal=spec, quiet=True):
            return True
        if depth >= MAX_SPLIT_DEPTH:
            return False
        fail = self._last_failure
        self.emit("replan", spec=spec, detail=fail.get("detail", ""))
        sp = self._ask(self._user_prompt(
            "The tool for this step kept failing its tests: %s\nLast "
            "failures: %s\nSplit it into at most 3 SMALLER single-function "
            "tools that it can then call (reply with action plan and steps, "
            "each with name and spec, in dependency order)."
            % (spec, fail.get("detail", "")[:400]), goal=spec), "split",
            think_tokens=THINK_TOKENS_REPAIR, deep=fail.get("cls") in THINK_CLASSES)
        subs = sp.get("steps") if sp.get("action") == "plan" else None
        if isinstance(subs, list):
            # Other steps of the plan are other lanes' work. A split that plans them too
            # builds the same function twice at once (live build 5ddd668f84: the split of
            # handle-command re-planned cmd-simulate and cmd-compare, which were failing
            # in their own lanes at that very moment).
            own = (step.get("name") or "").lower()
            others = {n for n in self._lane_index if n != own}
            subs = [x for x in subs if not (isinstance(x, dict) and
                                            (x.get("name") or "").lower() in others)]
        if not (isinstance(subs, list) and 1 <= len(subs) <= 3 and all(
                isinstance(x, dict) and isinstance(x.get("spec"), str)
                for x in subs)):
            return False
        self.emit("plan", steps=[{"name": x.get("name", ""), "spec": x["spec"]}
                                 for x in subs], sub=True)
        for j, sub in enumerate(subs, 1):
            self.emit("step", i=j, n=len(subs), name=sub.get("name", ""),
                      spec=sub["spec"], sub=True,
                      **({"lane": sub["name"]} if sub.get("name") and
                         getattr(self._tl, "turn", False) else {}))
            if not self._build_step(sub, depth + 1):
                return False
        want = (step.get("name") or "").lower()
        if want and any((x.get("name") or "").lower() == want for x in subs) and \
                any(t["name"].lower() == want for t in self.registry.load()):
            return True          # the split's last tool IS this step, and it passed
        again = self._ask(self._user_prompt(
            "Now build the ORIGINAL step again, calling the new helper tools: "
            "%s" % spec, goal=spec), "retry step")
        self.emit("decision", action=again.get("action"), plan=again)
        if again.get("action") != "build":
            return True
        return self._build_loop(again, self.registry.prelude(), goal=spec,
                                quiet=True)

    @staticmethod
    def _failure_text(verdict):
        """Detail plus the full error text: what hints and lessons search."""
        return "%s %s" % (verdict.get("detail") or "", verdict.get("error_text") or "")

    def _note_failure(self, verdict, attempt):
        """Fingerprint a failed rehearsal and feed recurring slips to lessons."""
        detail = verdict.get("detail") or verdict.get("reason") or ""
        sig = orc.error_signature(detail)
        tokens = self.input_tokens + self.output_tokens
        self._fails.append({
            "attempt": attempt, "class": verdict.get("class"), "sig": sig,
            "tokens": tokens, "detail": detail[:300],
            "repeated": any(f["sig"] == sig for f in self._fails)})
        keys = [k for k, _ in orc.lisp_hints(self._failure_text(verdict))]
        if self.lessons is not None:
            self.lessons.record(keys, signature=sig, detail=detail, project=self.project,
                                warned=self._warned - self._recurred)
            self._recurred.update(k for k in keys if k in self._warned)
            if verdict.get("class") in ("REPEATED_CANDIDATE", "REGRESSION",
                                        "SPEC_INCONSISTENT", "TEST_CALL_INVALID"):
                self.lessons.record_harness(verdict["class"])
        for k in keys:                      # this run's own slips outrank old statistics
            if k not in self._slips:
                self._slips.append(k)

    def _build_loop(self, plan, prelude, goal=None, quiet=False):
        """Rehearse PLAN, repairing up to MAX_REPAIRS times. True if saved."""
        prev_got, defs_seen, rescued = {}, set(), False
        detour = None                     # the candidate to go back to after fixing a tool it calls
        self._last_stuck = False
        for attempt in range(MAX_REPAIRS + 1):
            problem = validate_build(plan, self._frozen) or self._style_problem(plan) \
                or self._fit_problem(plan)
            ndef = (orc.norm_definition(plan.get("definition")),
                    tuple((t.get("call"), t.get("expect"))
                          for t in (plan.get("tests") or [])
                          if isinstance(t, dict)))
            if problem:
                verdict = {"ok": False, "reason": problem, "stage": "schema",
                           "detail": problem, "got_map": {}, "error_text": problem,
                           "class": ("SPEC_INCONSISTENT"
                                     if problem.startswith("SPEC_INCONSISTENT")
                                     # the code was never the problem: fix only the tests
                                     else "TEST_CALL_INVALID"
                                     if problem.startswith("test call ") and
                                     isinstance(plan.get("definition"), str)
                                     else "SCHEMA")}
                self.emit("verdict", **verdict)
            elif ndef in defs_seen:
                # never re-run code that already failed: it would fail the same way
                verdict = {"ok": False, "stage": "repeat", "got_map": {},
                           "reason": "identical to an earlier failed attempt",
                           "detail": "the new definition is identical to a "
                                     "previous failed one",
                           "class": "REPEATED_CANDIDATE"}
                self.emit("repeat_candidate", name=plan.get("name"))
                self.emit("verdict", **verdict)
            else:
                defs_seen.add(ndef)
                verdict = self._rehearse(plan, self.registry.prelude())
            if verdict["ok"]:
                broken = self._regressions(plan)
                if not broken and detour is not None and \
                        (plan.get("name") or "").lower() != (detour.get("name") or "").lower():
                    # The repair fixed a tool the candidate CALLS. That tool is saved, and then the
                    # candidate gets its turn again. (Live build 8485f34590: asked how long a
                    # flashlight runs, the model had to teach normalize-current a unit; that
                    # helper was saved, the calculator's new tests were dropped, and the build
                    # answered the user with the helper's value, 200/3.)
                    was, self._in_step = self._in_step, True      # a helper's value is not the answer
                    try:
                        self._promote(plan)
                    finally:
                        self._in_step = was
                    self.emit("detour", fixed=plan.get("name"), back_to=detour.get("name"))
                    plan, detour = detour, None
                    verdict = self._rehearse(plan, self.registry.prelude())
                    broken = self._regressions(plan) if verdict["ok"] else []
                if verdict["ok"] and not broken:
                    return self._promote(plan)
            if verdict["ok"]:
                verdict = {"ok": False, "stage": "regression", "got_map": {},
                           "class": "REGRESSION",
                           "reason": "the new %s breaks %d existing test(s)"
                                     % (plan["name"], len(broken)),
                           "detail": "Changing %s broke tools that call it; keep "
                                     "their behaviour or give the new behaviour a "
                                     "NEW tool name. %s"
                                     % (plan["name"], "; ".join(broken[:3]))}
                self.emit("verdict", **verdict)
            self._note_failure(verdict, attempt)
            if verdict.get("class") not in ("REPEATED_CANDIDATE", "SCHEMA", "SPEC_INCONSISTENT") and                     isinstance(plan.get("name"), str):
                # the last failure that says something: what a recovery round is shown
                self._evidence[plan["name"].lower()] = " ".join(
                    (verdict.get("detail") or verdict.get("reason") or "").split())[:420]
            # identical code AND identical tests after a value mismatch: the
            # model is stuck defending an expectation, so blame the test
            repeat_stuck = verdict.get("class") == "REPEATED_CANDIDATE" and \
                bool(prev_got)
            crashed = any(i.get("got") is None for i in verdict.get("infos") or [])
            test_wrong = (verdict.get("class") == "TEST_WRONG" or
                          bool(verdict.get("drift")) or repeat_stuck) and not crashed
            if test_wrong:
                self._last_stuck = True
            if not rescued and not crashed and (test_wrong or (
                    attempt >= MAX_REPAIRS and self._last_stuck)):
                # The evidence points at the TEST, not the code: stop mutating the
                # code. Keep it as is and swap guessed values for property tests.
                rescued = True
                self.emit("rescue", reason=orc.CLASS_LABELS.get(
                    verdict.get("class"), "expected values look guessed"))
                saved = plan
                # the exact values the model first wrote are kept on record, not dropped
                self._note_changes(saved.get("name"), ["rescue-property-tests"], replaced=[
                    t for t in (saved.get("tests") or []) if isinstance(t, dict)
                    and str(t.get("expect", "")).strip().upper() not in ("T", "NIL")])
                plan = self._ask(self._user_prompt(
                    "Your code returned the same results across attempts, so "
                    "the exact expected values in your tests were probably "
                    "guesses. The definition stays EXACTLY as it is:\n%s\n"
                    "Return JSON {\"action\":\"build\",\"name\":\"%s\",\"tests\":[...]} "
                    "with ONLY the tests (do not send the definition): replace "
                    "every exact-value test you cannot verify by hand with "
                    "PROPERTY tests whose expect is T. A property test WRAPS the call in a "
                    "condition about its result, for example (let ((r (%s ...))) (and "
                    "(stringp (getf r :output)) (search \"Total\" (getf r :output)) t)) "
                    "for a function that answers with a plist, or (let ((v (%s ...))) "
                    "(and (numberp v) (< 0 v 1000))) for a number. A bare call such as "
                    "(%s ...) that expects T is NOT a property test: it is only right "
                    "for a function that returns T itself. Keep exact values only for "
                    "results you are certain of."
                    % (saved["definition"], saved.get("name", ""), saved.get("name", "f"),
                       saved.get("name", "f"), saved.get("name", "f")),
                    goal=goal), "property-tests")
                plan = compaction.merge_reply(saved, plan)
                for key in ("kept", "edited", "saved_chars", "base_sha"):
                    plan.pop(key, None) if isinstance(plan, dict) else None
                self.emit("decision", action=plan.get("action"), plan=plan)
                if plan.get("action") == "build" and \
                        plan.get("definition") == saved["definition"] and \
                        not validate_build(plan, self._frozen):
                    verdict = self._rehearse(plan, self.registry.prelude())
                    if verdict["ok"]:
                        return self._promote(plan)
                    self._note_failure(verdict, attempt)
            if verdict.get("class") not in ("REPEATED_CANDIDATE", "SCHEMA", "SPEC_INCONSISTENT") and                     isinstance(plan.get("name"), str):
                # the last failure that says something: what a recovery round is shown
                self._evidence[plan["name"].lower()] = " ".join(
                    (verdict.get("detail") or verdict.get("reason") or "").split())[:420]
            if attempt >= MAX_REPAIRS:
                self._last_failure = {
                    "detail": verdict.get("detail") or verdict.get("reason") or "",
                    "hint": (lisp_hint(self._failure_text(verdict)) or (
                        "the tests expected exact values the model could not "
                        "have computed (for example hash outputs), while the "
                        "code returned the same result every time. Ask for "
                        "property checks instead of exact values."
                        if self._last_stuck else "")),
                    "cls": verdict.get("class"),
                    "attempts": attempt + 1}
                if not quiet:
                    self.state = "failed"
                    self.emit("gave_up", step=bool(self._in_step),
                              **self._last_failure)
                return False
            self.emit("repair", attempt=attempt + 1, reason=verdict["reason"],
                      cls=verdict.get("class"))
            hint = lisp_hint(self._failure_text(verdict))
            stuck = [c for c, g in (verdict.get("got_map") or {}).items()
                     if prev_got.get(c) == g]
            prev_got = dict(verdict.get("got_map") or {})
            if stuck:
                hint = ((hint + " ") if hint else "") + (
                    "YOUR CODE RETURNED THE SAME VALUE FOR %s in two different "
                    "attempts, but the expected value never matched. That "
                    "strongly suggests the EXPECTED value is a guess you cannot "
                    "compute by hand (hashes, random, crypto). Replace those "
                    "exact-value tests with PROPERTY tests that evaluate to T "
                    "(determinism, type, range, length, different inputs give "
                    "different results), or delete them."
                    % ", ".join(stuck[:2]))
                self._last_stuck = True
            detail = verdict.get("detail") or ""
            head = ("PREVIOUS ATTEMPT FAILED (%s, %s): %s\n%s"
                    % (verdict.get("stage"), verdict.get("class") or "?", verdict["reason"],
                       # the validator's message IS the detail: say it once
                       "" if not detail or detail == verdict["reason"]
                       else "Failing tests: %s\n" % detail))
            temp = None
            deep_now = False            # the last rewrite of code that is wrong thinks first
            offered = False             # this prompt invites an edit or a partial reply
            kept = plan                 # the rehearsed plan; its definition is reused
            if verdict.get("class") == "TEST_CALL_INVALID":
                # the definition is right: only the test calls are not valid Lisp
                self.emit("test_call_repair", reason=(
                    verdict.get("detail") or verdict.get("reason") or "")[:160])
                self._note_changes(kept.get("name"), ["test-call-repair"])
                frozen = ["%s = %s" % (t["call"], self._frozen[t["call"]])
                          for t in kept["tests"]
                          if isinstance(t, dict) and t.get("call") in self._frozen]
                body = ("A TEST CALL is not valid Lisp. The definition is correct "
                        "and is kept EXACTLY as it is. Fix ONLY the test calls, "
                        "and keep their expected values.\n"
                        "Rules: a data list passed as an argument must be quoted "
                        "with a single leading quote, e.g. '(1 \"alice\" \"pw\"), "
                        "never a bare (1 \"alice\") list; no quote marks nested "
                        "inside quoted data; every call is exactly ONE Lisp form; "
                        "only call functions that exist (the definition's function "
                        "or a saved tool in the REGISTRY). If the tool returns a "
                        "response plist, call it directly and expect a plist with "
                        "only what matters, e.g. (:status 303 :headers "
                        "((\"Location\" \"/\"))) or (:status 200 :body "
                        "\"...text...\") where ... matches anything, instead "
                        "of wrapping the call in LET.\n"
                        "The worker said: %s\n"
                        "%sCurrent definition (it is kept exactly; do NOT send it "
                        "back):\n%s\n"
                        "Return JSON {\"action\":\"build\",\"name\":\"%s\",\"tests\":[...]} "
                        "with ONLY the corrected tests."
                        % (" ".join((verdict.get("error_text") or "n/a").split())[:400],
                           ("Verified expected values that must NOT change: %s\n"
                            % "; ".join(frozen)) if frozen else "",
                           kept["definition"], kept["name"]))
            elif verdict.get("class") == "COMPILER_ERROR":
                # syntax first: a narrow repair, not a rewrite of the algorithm
                body = ("The code does not COMPILE. Fix ONLY the compile "
                        "error(s) shown: keep the algorithm and the tests "
                        "exactly as they are and change as little as "
                        "possible.\n%sPrevious JSON: %s\n%s"
                        % (hint + "\n" if hint else "", json.dumps(plan),
                           EDIT_OFFER % plan.get("name", "")))
                offered = True
            elif verdict.get("class") == "REPEATED_CANDIDATE":
                body = ("Your last candidate was IDENTICAL to an earlier failed "
                        "one. Change the approach: restructure the code and "
                        "re-derive the formula before answering.\n%sReturn "
                        "build JSON." % (hint + "\n" if hint else ""))
                temp = REWRITE_TEMPERATURE
            elif attempt == 0 and verdict.get("class") in ("SCHEMA", "RUNTIME_ERROR"):
                # nothing to trace: the message names the problem
                body = ("%s\n%sPrevious JSON: %s\n%s" % (
                    "Fix exactly what the message above says and change nothing else."
                    if verdict.get("class") == "SCHEMA" else
                    "The code CRASHED. Fix the form that raises this error; keep the "
                    "tests unless a test call itself is wrong.",
                    hint + "\n" if hint else "", json.dumps(plan),
                    EDIT_OFFER % plan.get("name", "")))
                offered = True
            elif attempt == 0:
                offered = True
                body = ("Either the code or the expected value may be wrong. "
                        "Trace the FIRST failing test through your code by "
                        "hand, line by line, find the line whose result "
                        "differs from what the test expects, and fix that "
                        "line. Numbers compare with a small tolerance, so 0.6 "
                        "equals 3/5. Do not change the expected value of a "
                        "test unless you can prove it wrong by hand. Never "
                        "delete a feature or a call to a saved tool just to "
                        "make a test pass: if the code does what the spec "
                        "says, the expected value is what is wrong; for long "
                        "text or HTML replace it with a property test "
                        "(search for the important part, expect T).\n"
                        "%sPrevious JSON: %s\n%s"
                        % (hint + "\n" if hint else "", json.dumps(plan),
                           EDIT_OFFER % plan.get("name", "")))
            else:
                think = attempt >= MAX_REPAIRS - 1 and \
                    verdict.get("class") in THINK_CLASSES and \
                    self._deep_calls < MAX_DEEP_CALLS
                # Only a thinking call is told to derive and trace first. Asked of
                # a plain call, that wording made the model answer with nothing at
                # all (13 empty replies in the logs, every one on this prompt).
                body = ("Your previous attempts failed the same way, so do "
                        "NOT patch them. Write the tool again from scratch with "
                        "a different structure. %sKeep it small; helper tools "
                        "in the registry may be used.\n%sReturn build JSON."
                        % ("First re-derive the algorithm and any formula from "
                           "its definition (check signs and operator order), "
                           "then hand-trace the first failing test through the "
                           "NEW code before answering. " if think else "",
                           hint + "\n" if hint else ""))
                # a thinking rewrite samples as before; a plain one at a temperature
                # above 0 sometimes answers with nothing, and its prompt already differs
                temp = REWRITE_TEMPERATURE if think else None
                deep_now = think
            test_call = verdict.get("class") == "TEST_CALL_INVALID"
            try:
                plan = self._ask(self._user_prompt(head + body, goal=goal),
                                 "test-calls" if test_call else
                                 ("repair" if attempt == 0 else "rewrite"),
                                 system=TEST_SYSTEM if test_call else None,
                                 temperature=temp, effort="low",
                                 think_tokens=THINK_TOKENS_REPAIR,
                                 deep=deep_now)
            except BadReply as exc:
                # unusable reply: this attempt is lost, the step is not
                self.emit("bad_reply", reason=str(exc)[:200])
                continue
            if test_call and plan.get("action") == "build":
                # keep the definition the tests were run against; take only the tests
                plan = dict(kept, tests=plan.get("tests"),
                            call=plan.get("call") or kept.get("call"))
            elif offered:
                try:
                    plan = self._expand(kept, plan, self._user_prompt(head + body, goal=goal))
                except BadReply as exc:
                    self.emit("bad_reply", reason=str(exc)[:200])
                    continue
            if detour is None and plan.get("action") == "build" and isinstance(plan.get("name"), str) \
                    and isinstance(kept.get("name"), str) and plan["name"].lower() != kept["name"].lower() \
                    and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(plan["name"].lower()),
                                  str(kept.get("definition") or "").lower()):
                detour = kept                 # the reply changes a tool the candidate calls
            self.emit("decision", action=plan.get("action"), plan=plan)
            if plan.get("action") != "build":
                self._last_failure = {"detail": "the model stopped building",
                                      "hint": "", "attempts": attempt + 1}
                if not quiet:
                    self.state = "failed"
                return False
        return False

    def _expand(self, kept, reply, prompt):
        """The full candidate meant by a repair REPLY that may be an edit or leave parts out.

        An edit that cannot be applied is asked for again once, as the whole
        function, so a clumsy edit costs one call and never a lost attempt.
        """
        try:
            plan = compaction.merge_reply(kept, reply, expect_sha=compaction.definition_sha(
                kept.get("definition")))
        except compaction.EditFailed as exc:
            self._ctx["edit_failures"] += 1
            self.emit("edit_failed", name=kept.get("name", ""), reason=str(exc)[:240])
            again = self._ask(prompt + "\nYOUR EDIT COULD NOT BE APPLIED: %s. Reply with the "
                              "complete build JSON instead." % str(exc)[:200], "repair")
            if again.get("action") == "edit":
                raise BadReply("the model sent another edit instead of the function")
            plan = compaction.merge_reply(kept, again)
        if not isinstance(plan, dict):
            return plan
        plan.pop("base_sha", None)
        edited, kept_fields = plan.pop("edited", 0), plan.pop("kept", [])
        saved = plan.pop("saved_chars", 0)
        if edited:
            self._ctx["edits"] += 1
            self.emit("edit", name=plan.get("name", ""), edits=edited, saved_chars=saved)
            plan = normalize_plan(plan)          # the edited text gets the same repairs as any reply
            plan.pop("auto_fixes", None)
        elif "tests" in kept_fields or "definition" in kept_fields:
            self._ctx["kept"] += 1
            self.emit("tests_kept", name=plan.get("name", ""),
                      tests=len(plan.get("tests") or []), kept=kept_fields)
        return plan

    def _regressions(self, plan):
        """Failing tests of OTHER saved tools if PLAN replaces a tool they call.

        Empty when the name is new, the code is unchanged, or nothing depends
        on it. This is what makes a follow-up prompt safe: a refinement may
        change a tool only if everything built on it still passes.
        """
        tools = self.registry.load()
        old = next((t for t in tools if t["name"] == plan["name"]), None)
        if not old or orc.norm_definition(old["definition"]) == \
                orc.norm_definition(plan["definition"]):
            return []
        uses = re.compile(r"(?<![^\s('])%s(?![^\s)])" % re.escape(plan["name"]), re.I)
        prelude = "%s\n%s" % (self.registry.prelude(), plan["definition"])
        broken = []
        # In the warm REPL the candidate replaces the saved version for the
        # checks and the saved version goes back afterwards, whatever happens.
        server = self._session_repl()
        swapped = server is not None and bool(
            server.eval(plan["definition"], restore=[plan["name"]]).get("ok"))
        try:
            for dep in tools:
                if dep["name"] == plan["name"] or not uses.search(dep["definition"]):
                    continue
                if dep["name"].lower() in (self._later | self._pending):
                    continue             # this plan rebuilds the caller next: its old
                                         # tests describe the behaviour being replaced
                for t in dep.get("tests") or []:
                    check = "(gg-check %s '%s)" % (t["call"], t["expect"])
                    env = self._repl("%s\n%s\n%s" % (GG_CHECK, prelude, check), "regression",
                                     form=check if swapped else None)
                    if not (env.get("ok") and
                            (env.get("return_value") or "").strip().upper() == "T"):
                        broken.append("%s no longer gives %s" % (t["call"], t["expect"]))
        finally:
            if swapped:
                server.eval(old["definition"], restore=[plan["name"]])
        return broken

    def _promote(self, plan):
        """Save a tool whose tests passed and, at top level, answer with it."""
        tests = []
        for t in plan["tests"]:
            tests.append({
                "call": t["call"], "expect": t["expect"],
                "confidence": orc.oracle_confidence(t["call"], t["expect"]),
                "source": t.get("source") or (
                    "property test (model-written)"
                    if t["expect"].strip().upper() == "T"
                    else "model-written, matched by the code")})
        with self._lock:
            changes = self._changes.pop(plan["name"], None) or {"fixes": [], "relaxed": []}
        self.registry.add({
            "name": plan["name"],
            "description": plan.get("description", ""),
            "definition": plan["definition"],
            "tests": tests, "session": self.id,
            # what the harness changed on the way: repairs to the reply, and every
            # test expectation it replaced or dropped (see repairkinds.py)
            "harness_fixes": changes["fixes"],
            "relaxed_tests": changes["relaxed"][:20],
            "harness": {"kit": bool(self.use_kit), "advice": bool(self.use_advice)},
            "prompts": ([] if self._in_step
                        else [normalize_prompt(self.prompt)]),
            "call": plan["call"],
            "eval_ms": (round(sorted(self._eval_ms)[len(self._eval_ms) // 2], 2)
                        if self._eval_ms else None),
            "created": round(time.time(), 3)})
        for dep in self.registry.load():
            if dep["name"] != plan["name"] and re.search(
                    r"[\s(']%s[\s)]" % re.escape(dep["name"]),
                    plan["definition"]):
                self.registry.note_use(dep["name"], "", "")
        self._built.append((plan["name"], len(plan.get("tests") or [])))
        if plan["name"] in self._failed_steps:        # built after all (a later round)
            self._failed_steps.remove(plan["name"])
        self.emit("promoted", name=plan["name"],
                  tools=[t["name"] for t in self.registry.load()])
        if not self._in_step:
            self._finish_call(plan["call"], self.registry.prelude())
        return True

    def _rehearse(self, plan, prelude):
        """Run the tests; then let an independent reference overrule bad vectors."""
        out = self._rehearse_once(plan, prelude)
        if not out["ok"]:
            fixes = self._reference_pass(plan, out)
            if fixes["corrected"]:
                out = self._rehearse_once(plan, prelude)   # same code, true vectors
            if fixes["reference"]:
                note = "; ".join(
                    "the independent %s reference says %s for %s" % (a, v, c)
                    for c, v, a in fixes["reference"])
                out["detail"] = (out["detail"] + "; " if out["detail"] else "") + note
            out["oracle"] = {"corrected": [c for c, _, _ in fixes["corrected"]],
                             "reference": [c for c, _, _ in fixes["reference"]]}
        public = {k: v for k, v in out.items() if k not in ("infos", "error_text")}
        self.emit("verdict", **public)
        return out

    def _reference_pass(self, plan, out):
        """Replace guessed hash/checksum vectors by Python's reference values."""
        res = {"corrected": [], "reference": []}
        algo = orc.detect_algo(plan.get("name"), plan.get("description"), self.prompt)
        if not algo:
            return res
        for info in out.get("infos", []):
            idx = info["index"]
            if not (isinstance(idx, int) and 0 <= idx < len(plan["tests"])):
                continue
            t = plan["tests"][idx]
            arg = orc.single_string_arg(t["call"])
            if arg is None or info.get("got") is None:
                continue
            ref = orc.reference_value(algo, arg)
            refs = orc.format_reference(ref)
            if t["expect"].strip() == refs:
                continue
            was = t["expect"]
            t["expect"] = refs
            t["source"] = "independent reference: %s" % algo
            self._note_changes(plan.get("name"), ["oracle-reference-value"],
                               replaced=[{"call": t["call"], "expect": was}])
            self._frozen[t["call"]] = refs
            if orc.matches_reference(info["got"], ref):
                res["corrected"].append((t["call"], refs, algo))
                self.emit("oracle_corrected", call=t["call"], expected=refs,
                          algo=algo, was=was)
            else:
                res["reference"].append((t["call"], refs, algo))
                self.emit("oracle_reference", call=t["call"], expected=refs,
                          algo=algo, got=info["got"])
        return res

    def _rehearse_once(self, plan, prelude):
        direct = []
        for t in plan["tests"]:
            self._seen_expect.setdefault(t["call"], set()).add(t["expect"])
            code = "%s\n%s\n%s\n%s" % (
                GG_CHECK, prelude, plan["definition"], check_form(plan.get("name"), t["call"], t["expect"]))
            self._shown[code] = "%s   ;; expect %s" % (t["call"], t["expect"])
            direct.append({"code": code, "expect": "T"})
        self._eval_ms = []
        self._prerun = self._run_warm(plan, prelude, direct) or \
            self._run_side_by_side([d["code"] for d in direct])
        res = pipeline.run_candidate(
            candidate_text(plan), tests={"direct": direct},
            worker_fn=self._recording_worker(plan, prelude),
            risk_fn=self.risk_fn)
        self._prerun = {}
        stage_names = [(s["name"], s["status"]) for s in res.get("stages", [])]
        v = res.get("verdict", {})
        items = ((res.get("evidence") or {}).get("direct") or {}).get("items") or []
        infos, detail, got_map = [], [], {}
        for item in items:
            if not isinstance(item, dict):
                continue
            idx = item.get("index")
            ok_idx = isinstance(idx, int) and 0 <= idx < len(plan["tests"])
            if item.get("pass", True):
                # passed: a FACT (number, boolean, list) is verified and frozen; a
                # string literal is the model's own formatting, which may change
                if ok_idx and '"' not in plan["tests"][idx]["expect"]:
                    self._frozen.setdefault(plan["tests"][idx]["call"],
                                            plan["tests"][idx]["expect"])
                continue
            t = plan["tests"][idx] if ok_idx else {"call": "?", "expect": ""}
            rv = one_line(item.get("return_value") or "")
            got = rv[6:-1] if rv.upper().startswith("(:GOT ") and ok_idx else None
            err = (item.get("error") or "")
            infos.append({"index": idx, "call": t["call"], "expected": t["expect"],
                          "got": got, "error": err,
                          "confidence": orc.oracle_confidence(t["call"], t["expect"])})
            if got is not None:
                got_map[t["call"]] = got
                bare = (t["expect"].strip().upper() == "T" and got.strip().upper() not in ("NIL", "T")
                        and "is-t" in check_form(plan.get("name"), t["call"], t["expect"]))
                detail.append("%s: got %s, expected %s%s" % (
                    t["call"], got, t["expect"],
                    " (this call returns that value, not T: compare the result with something, "
                    "or give the value itself as the expected one)" if bare else ""))
            else:
                detail.append("%s: %s" % (t["call"], error_cause(err)[:260]))
        drift = [i["call"] for i in infos
                 if len(self._seen_expect.get(i["call"], ())) > 1]
        ok = bool(res.get("ok"))
        return {"ok": ok, "reason": v.get("reason"), "got_map": got_map,
                "detail": "; ".join(detail[:4]), "tests": len(plan["tests"]),
                "stage": v.get("failed_stage"),
                "risk": (res.get("risk") or {}).get("level"),
                "stages": stage_names, "infos": infos, "drift": drift,
                "error_text": " ".join(" ".join((i["error"] or "").split())
                                       for i in infos)[:2500],
                "class": None if ok else orc.failure_class(
                    infos, drift, definition=plan["definition"],
                    calls=[t["call"] for t in plan["tests"]] + [
                        x["call"] for tool in self.registry.load()
                        for x in (tool.get("tests") or [])
                        if isinstance(x, dict) and x.get("call")])}

    def _run_warm(self, plan, prelude, direct):
        """``{code: result}`` for a tool's tests, run in ONE warm SBCL process.

        The process already holds the checker and every saved tool, so a test
        costs a few milliseconds instead of a fresh process (about 110 ms).
        Only the real worker takes this path. Afterwards the candidate is taken
        out again, so a failed attempt can never leak into later tests.
        Returns {} to fall back to fresh processes (injected workers, server
        trouble, or a timeout, where a clean process gives the clearer verdict).
        """
        if not FAST_REHEARSAL or self.worker_fn is not _worker_fn:
            return {}
        # One process for the whole session: a newly saved tool is added to it,
        # so the process is not started again after every promotion.
        base = "%s\n%s" % (GG_CHECK, prelude)
        server = lispserver.cached_server("rehearse:" + self.id, base, WORKER_TIMEOUT_S)
        out, own, tampered = {}, [plan["name"]], None
        try:
            for d, t in zip(direct, plan["tests"]):
                env = server.eval("(progn %s\n%s)" % (
                    plan["definition"], check_form(plan.get("name"), t["call"], t["expect"])), restore=own)
                if env.get("timed_out") or (env.get("error") or "").startswith(
                        ("the Lisp server", "sbcl executable", "failed to spawn",
                         "the definitions failed")):
                    return {}
                out[d["code"]] = env
        finally:
            saved = next((x for x in self.registry.load() if x["name"] == plan["name"]), None)
            server.eval(saved["definition"] if saved
                        else "(fmakunbound '%s)" % plan["name"], restore=own)
            # The candidate ran in the process that holds the checker, the kit and
            # every saved tool. If it changed any of them, nothing it "passed" counts
            # and the process starts again from the saved definitions.
            state = server.intact()
            if not state.get("ok"):
                tampered = [n for n in (state.get("changed") or ["?"])
                            if n.lower() != plan["name"].lower()] or None
                server.restart()
        if tampered:
            self.emit("tamper", name=plan["name"], changed=tampered)
            why = ("the candidate changed a function it does not own (%s): a tool may only "
                   "define itself" % ", ".join(tampered))
            return {d["code"]: {"ok": False, "stdout": "", "return_value": "", "error": why,
                                "timed_out": False, "elapsed_ms": 0.0} for d in direct}
        return out

    def _run_side_by_side(self, codes):
        """``{code: result}`` for CODES, evaluated concurrently.

        Each evaluation is its own sandboxed SBCL process, so they are
        independent. Only the real worker is parallelised; injected test
        workers keep their strict one-at-a-time order.
        """
        codes = list(dict.fromkeys(codes))
        if self.worker_fn is not _worker_fn or len(codes) < 2:
            return {}
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(codes))) as pool:
            return dict(zip(codes, pool.map(self.worker_fn, codes)))

    def _recording_worker(self, plan, prelude):
        """Worker wrapper that logs each rehearsal eval as a REPL line."""
        def run(code):
            env = self._prerun.pop(code, None) or self.worker_fn(code)
            if env.get("candidate_ms") is not None or env.get("elapsed_ms") is not None:
                self._eval_ms.append(env.get("candidate_ms")
                                     if env.get("candidate_ms") is not None
                                     else env.get("elapsed_ms"))
            shown = self._shown.get(code) or code
            if prelude and shown.startswith(prelude):
                shown = shown[len(prelude):].lstrip("\n")
            self.emit("repl", label="rehearse", code=shown, ok=env.get("ok"),
                      value=env.get("return_value"),
                      stdout=env.get("stdout"),
                      error=(env.get("error") or "")[:600],
                      elapsed_ms=env.get("elapsed_ms"))
            return env
        return run

    def _finish_call(self, call, prelude, retry=True):
        if not isinstance(call, str) or not call.strip():
            raise ValueError("no call to evaluate")
        head = re.match(r"\s*\(\s*([^\s()]+)", call)
        tool = next((t for t in self.registry.load()
                     if head and t["name"].lower() == head.group(1).lower()), None)
        call = quote_literals(balance_call(call, tool["definition"]) if tool else call)
        parts = lispstyle.defun_parts(tool["definition"]) if tool else None
        if parts and "state" in parts[1]:
            call = webkit.fix_state_args(call, parts[0], parts[1].index("state"),
                                         len(parts[1]))
        names = {t["name"] for t in self.registry.load()}
        problem = safe_call_check(call, names)
        if problem:
            env = {"ok": False, "return_value": "", "stdout": "",
                   "error": "not a call of a saved tool: %s" % problem,
                   "elapsed_ms": 0}
            self.emit("repl", label="answer", code=call, ok=False, value="",
                      stdout="", error=env["error"], elapsed_ms=0)
        else:
            env = self._repl("%s\n%s" % (prelude, call) if prelude else call,
                             "answer", form=call)
        self.emit("result", call=call, ok=env.get("ok"),
                  value=env.get("return_value"),
                  expected_ok=(None if self.expected is None or self._in_step
                               else env.get("return_value") == self.expected),
                  error=(env.get("error") or "")[:600])
        if env.get("ok"):
            return call
        if retry and self.model_calls < self.max_calls:
            reason = (env.get("error") or "call failed").split("\n")[0]
            self.emit("repair", attempt=1, reason="answer call failed: %s"
                      % reason[:160])
            head = re.match(r"\s*\(\s*(\S+)", call)
            shown = ""
            if head:
                tool = next((t for t in self.registry.load()
                             if t["name"].lower() == head.group(1).lower()), None)
                if tool:
                    passed = [x["call"] for x in (tool.get("tests") or [])
                              if isinstance(x, dict) and x.get("call")][:3]
                    if passed:
                        shown = ("Calls of %s that PASSED their tests (imitate "
                                 "their argument shapes exactly): %s\n"
                                 % (tool["name"], " | ".join(c[:120] for c in passed)))
            plan = self._ask(self._user_prompt(
                "YOUR CALL FAILED: %s\nCall was: %s\n%sReturn JSON "
                '{"action":"use","call":"..."} with a corrected call '
                "(literal data from the goal, quoted lists)."
                % (reason[:200], call, shown)), "repair-call")
            fixed = plan.get("call")
            if isinstance(fixed, str) and fixed.strip():
                return self._finish_call(fixed, prelude, retry=False)
        self.state = "failed"


def _heldout_all():
    """Prompts that are NOT in the guided demo, with answers computed by
    independent Python (not the model, not the demo script)."""
    import math
    digits, word, rev = "98765", "education", "stressed"
    sentence = "the quick brown fox jumps"
    triangular = 20 * 21 // 2
    nums = [7, 3, 9, 4]
    evens = [1, 2, 3, 4, 5, 6]
    prod = 1
    for v in (2, 3, 4, 5):
        prod *= v
    divisors = sum(1 for d in range(1, 37) if 36 % d == 0)
    return [
        {"prompt": "write a function that returns the sum of the digits of a "
                   "number, then compute it for %s" % digits,
         "expected": str(sum(int(d) for d in digits)),
         "oracle": "python: sum of decimal digits"},
        {"prompt": "write a function that counts the vowels in a string, then "
                   "count them in the word %s" % word,
         "expected": str(sum(1 for ch in word if ch in "aeiou")),
         "oracle": "python: vowel count"},
        {"prompt": "write a function that returns the greatest common divisor "
                   "of two numbers, then compute it for 84 and 36",
         "expected": str(math.gcd(84, 36)),
         "oracle": "python: math.gcd"},
        {"prompt": "write a function that reverses a string, then reverse the "
                   "word %s" % rev,
         "expected": '"%s"' % rev[::-1],
         "oracle": "python: string slice [::-1]"},
        {"prompt": "write a function that returns the number of divisors of a "
                   "number, then compute it for 36",
         "expected": str(divisors),
         "oracle": "python: divisor count"},
        {"prompt": "write a function that returns the product of the numbers "
                   "in a list, then use it on (2 3 4 5)",
         "expected": str(prod),
         "oracle": "python: product"},
        {"prompt": "write a function that returns the second largest number "
                   "in a list, then use it on (%s)" % " ".join(map(str, nums)),
         "expected": str(sorted(nums)[-2]),
         "oracle": "python: sorted()[-2]"},
        {"prompt": "write a function that returns the n-th triangular number, "
                   "then compute it for n = 20",
         "expected": str(triangular),
         "oracle": "python: n(n+1)/2"},
        {"prompt": "write a function that counts the words in a sentence, "
                   "then count them in: %s" % sentence,
         "expected": str(len(sentence.split())),
         "oracle": "python: str.split"},
        {"prompt": "write a function that returns the sum of the even numbers "
                   "in a list, then use it on (%s)" % " ".join(map(str, evens)),
         "expected": str(sum(v for v in evens if v % 2 == 0)),
         "oracle": "python: filtered sum"},
    ] + _harder_heldout()


def _harder_heldout():
    """Ten more held-out prompts, every answer computed by independent Python."""
    def is_prime(n):
        return n > 1 and all(n % d for d in range(2, int(n ** 0.5) + 1))

    def roman(n):
        out = ""
        for v, sym in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
                       (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
                       (5, "V"), (4, "IV"), (1, "I")):
            while n >= v:
                out += sym
                n -= v
        return out

    def fib(n):
        a, b = 0, 1
        for _ in range(n):
            a, b = b, a + b
        return a

    import math
    dedupe, seen = [], set()
    for v in (3, 1, 3, 2, 1):
        if v not in seen:
            seen.add(v)
            dedupe.append(v)
    zeros = sum(100 // 5 ** k for k in range(1, 4))
    med = sorted((7, 1, 5, 3, 9))[2]
    return [
        {"prompt": "write a function that counts the prime numbers up to n, then "
                   "count them up to 50",
         "expected": str(sum(is_prime(n) for n in range(2, 51))),
         "oracle": "python: trial-division prime count"},
        {"prompt": "write a function that converts a non-negative integer to a "
                   "binary string, then convert 37",
         "expected": '"%s"' % format(37, "b"),
         "oracle": "python: format(n, 'b')"},
        {"prompt": "write a function for the least common multiple of two "
                   "numbers, then compute it for 12 and 18",
         "expected": str(12 * 18 // math.gcd(12, 18)),
         "oracle": "python: lcm via gcd"},
        {"prompt": "write a function that converts an integer to a Roman "
                   "numeral string, then convert 1994",
         "expected": '"%s"' % roman(1994),
         "oracle": "python: greedy roman numerals"},
        {"prompt": "write a function that checks whether two words are "
                   "anagrams, then check listen and silent",
         "expected": "T" if sorted("listen") == sorted("silent") else "NIL",
         "oracle": "python: sorted letters"},
        {"prompt": "write a function for the sum of the first n square "
                   "numbers, then compute it for n = 10",
         "expected": str(sum(k * k for k in range(1, 11))),
         "oracle": "python: sum of squares"},
        {"prompt": "write a function that counts the trailing zeros of n "
                   "factorial, then compute it for n = 100",
         "expected": str(zeros),
         "oracle": "python: Legendre formula"},
        {"prompt": "write a function for the n-th Fibonacci number "
                   "(0-indexed), then compute it for n = 15",
         "expected": str(fib(15)),
         "oracle": "python: iterative Fibonacci"},
        {"prompt": "write a function that removes duplicates from a list "
                   "keeping first occurrences, then use it on (3 1 3 2 1)",
         "expected": "(%s)" % " ".join(map(str, dedupe)),
         "oracle": "python: ordered dedupe"},
        {"prompt": "write a function for the median of a list of an odd "
                   "number of numbers, then use it on (7 1 5 3 9)",
         "expected": str(med),
         "oracle": "python: sorted()[len//2]"},
    ]


def heldout_tasks(n=10):
    """The first N held-out prompts (default 10, at most 20), oracle-checked."""
    tasks = _heldout_all()
    return tasks[:max(1, min(int(n), len(tasks)))]


_CALL_OK_HEADS = {"quote", "list", "+", "-", "*", "/", "length", "reverse"}


def safe_call_check(text, tool_names):
    """Return an error string if TEXT is not a plain call of a saved tool.

    Allowed: numbers, strings, nil/t, quoted data, a small arithmetic and
    list vocabulary, and calls of saved tools. Nothing else is evaluated.
    """
    if not isinstance(text, str) or not text.strip() or len(text) > 400:
        return "enter one call such as (square 7)"
    try:
        form = s_expr.parse(text)
    except s_expr.SExprError as exc:
        return "could not parse: %s" % exc
    if not isinstance(form, list) or not form:
        return "enter one call such as (square 7)"
    if form[0] not in tool_names:
        return "the call must start with a saved tool: %s" % (
            ", ".join(sorted(tool_names)) or "none saved yet")
    allowed = set(tool_names) | _CALL_OK_HEADS | {"nil", "t"}

    def walk(node):
        if isinstance(node, list):
            for child in node:
                bad = walk(child)
                if bad:
                    return bad
            return None
        if isinstance(node, bool):
            return None
        if isinstance(node, (int, float, s_expr.SString)):
            return None
        if isinstance(node, str):
            if node.startswith(":") or node.lower() in allowed:
                return None
            return "symbol %r is not allowed here" % node
        return "unsupported value"

    return walk(form)


def row_from_log(path):
    """Summarize one session JSONL log into a history row (or None)."""
    row = {"session_id": Path(path).stem, "prompt": "", "action": None,
           "model_calls": 0, "cost_usd": 0.0, "promoted": None,
           "input_tokens": 0, "output_tokens": 0, "estimated": False,
           "tests_passed": 0, "tests_failed": 0, "arm": "main",
           "pair": None, "state": "running", "result": None, "repairs": 0,
           "model_ms": 0.0, "wall_s": None}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        k = ev.get("kind")
        if k == "goal":
            row["prompt"] = ev.get("prompt", "")
            row["t"] = ev.get("t", 0)
            row["arm"] = ev.get("arm", "main")
            row["pair"] = ev.get("pair")
            row["expected"] = ev.get("expected")
            row["oracle"] = ev.get("oracle")
            row["mode"] = ev.get("mode")
            row["project"] = ev.get("project") or projects.BUILTIN
        elif k == "model_call":
            row["model_calls"] += 1
        elif k == "model_reply":
            row["cost_usd"] += ev.get("cost_usd") or 0.0
            row["model_ms"] += ev.get("latency_ms") or 0.0
            row["input_tokens"] += ev.get("input_tokens") or 0
            row["output_tokens"] += ev.get("output_tokens") or 0
            row["estimated"] = row["estimated"] or bool(ev.get("estimated"))
        elif k == "decision" and row["action"] is None:
            row["action"] = ev.get("action")
        elif k == "verdict" and ev.get("tests"):
            row["tests_passed" if ev.get("ok") else "tests_failed"] += ev["tests"]
        elif k == "repair":
            row["repairs"] += 1
        elif k == "promoted":
            row["promoted"] = ev.get("name")
        elif k == "result":
            row["call"] = ev.get("call")
            m = re.match(r"\s*\(\s*(\S+)", ev.get("call") or "")
            row["tool"] = m.group(1) if m else None
            row["result"] = ev.get("value")
            row["expected_ok"] = ev.get("expected_ok")
        elif k == "done":
            row["state"] = ev.get("state")
            if row.get("t") and ev.get("t"):
                row["wall_s"] = round(ev["t"] - row["t"], 2)   # prompt sent -> answer shown
    row["model_ms"] = round(row["model_ms"], 1)
    return row


# --------------------------------------------------------------------------
# Safe typed REPL: a strict allow-list over what a user may evaluate.
# Not an OS sandbox: it narrows WHAT can run (pure data transformation plus the
# saved tools); the worker's timeout and memory limits still bound HOW MUCH.
# --------------------------------------------------------------------------
_REPL_FUNCS = {
    # numbers
    "+", "-", "*", "/", "1+", "1-", "mod", "rem", "abs", "min", "max", "floor",
    "ceiling", "round", "truncate", "sqrt", "isqrt", "expt", "exp", "log", "sin",
    "cos", "tan", "gcd", "lcm", "evenp", "oddp", "zerop", "plusp", "minusp",
    "numberp", "integerp", "rationalp", "float", "=", "/=", "<", ">", "<=", ">=",
    "logand", "logior", "logxor", "ash",
    # lists and sequences
    "list", "cons", "car", "cdr", "cadr", "cddr", "caddr", "first", "second",
    "third", "rest", "last", "nth", "nthcdr", "append", "reverse", "length",
    "member", "assoc", "subseq", "remove", "remove-if", "remove-if-not",
    "remove-duplicates", "mapcar", "mapc", "reduce", "count", "count-if", "find",
    "find-if", "position", "position-if", "some", "every", "sort", "null",
    "listp", "consp", "atom", "iota", "make-list", "copy-list", "butlast",
    # strings and characters
    "string=", "string<", "string>", "string-upcase", "string-downcase",
    "char", "char-code", "code-char", "stringp", "concatenate", "string",
    "princ-to-string", "prin1-to-string", "parse-integer", "char=", "upper-case-p",
    "lower-case-p", "alpha-char-p", "digit-char-p",
    # logic and comparison
    "equal", "eql", "equalp", "not", "identity",
}
_REPL_SPECIAL = {"quote", "function", "lambda", "let", "let*", "if", "when",
                 "unless", "cond", "and", "or", "progn", "dolist", "dotimes"}
#: higher-order functions: which argument is the function designator
_REPL_HOF = {"mapcar": 0, "mapc": 0, "reduce": 0, "remove-if": 0,
             "remove-if-not": 0, "count-if": 0, "find-if": 0, "position-if": 0,
             "some": 0, "every": 0, "sort": 1}
_REPL_KEYWORDS = {":key", ":test", ":initial-value", ":from-end", ":start", ":end"}
_REPL_VARS = {"t", "nil", "pi"}


def safe_expr_check(text, tool_names):
    """Return an error string if TEXT is outside the safe typed-REPL subset.

    Allowed: numbers, strings, quoted data, the vocabulary above, lambda, LET,
    IF/COND/AND/OR, DOLIST/DOTIMES and calls of saved tools. Everything that
    does I/O, reads or evals, builds symbols, reaches into packages, or could
    call a function by name is rejected, and a function passed to a
    higher-order operation must be a LAMBDA or (FUNCTION allowed-name), never a
    quoted symbol (``(mapcar 'run-program ...)`` would otherwise slip through).
    """
    if not isinstance(text, str) or not text.strip() or len(text) > 600:
        return "type one Lisp expression (up to 600 characters)"
    text = re.sub(r"#'([^\s()'#]+)", r"(function \1)", text)
    if "#" in text or "|" in text or "\\" in text or "`" in text or "," in text:
        return "reader syntax is not allowed here (#, |, backslash, backquote, comma)"
    try:
        form = s_expr.parse(text)
    except s_expr.SExprError as exc:
        return "could not parse: %s" % exc
    funcs = _REPL_FUNCS | {n.lower() for n in tool_names}

    def err(msg):
        return msg

    def designator(node):
        if isinstance(node, list) and len(node) == 2 and isinstance(node[0], str) \
                and node[0].lower() == "function" and isinstance(node[1], str):
            return None if node[1].lower() in funcs else \
                "function %s is not allowed" % node[1]
        if isinstance(node, list) and node and isinstance(node[0], str) \
                and node[0].lower() == "lambda":
            return None
        return ("pass a function as a lambda or #'name of an allowed function, "
                "not a quoted symbol")

    def walk(node, scope, depth):
        if depth > 40:
            return err("expression is nested too deeply")
        if isinstance(node, bool) or isinstance(node, (int, float, s_expr.SString)):
            return None
        if isinstance(node, str):
            low = node.lower()
            if low.startswith(":"):
                return None if low in _REPL_KEYWORDS else \
                    "keyword %s is not allowed" % node
            if ":" in low:
                return "package-qualified symbols are not allowed (%s)" % node
            if low in scope or low in _REPL_VARS:
                return None
            return "variable or function %s is not available" % node
        if not isinstance(node, list):
            return "unsupported value"
        if not node:
            return None
        head = node[0]
        if not isinstance(head, str) or isinstance(head, s_expr.SString):
            return "the first element of a form must be a function name"
        h = head.lower()
        rest = node[1:]
        if h == "quote":
            return None if len(rest) == 1 else "quote takes one argument"
        if h == "function":
            return designator(node)
        if h == "lambda":
            if not rest or not isinstance(rest[0], list) or \
                    not all(isinstance(p, str) and ":" not in p for p in rest[0]):
                return "lambda needs a plain parameter list"
            inner = scope | {p.lower() for p in rest[0]}
            for body in rest[1:]:
                bad = walk(body, inner, depth + 1)
                if bad:
                    return bad
            return None
        if h in ("let", "let*"):
            if not rest or not isinstance(rest[0], list):
                return "let needs a binding list"
            inner = set(scope)
            for b in rest[0]:
                if isinstance(b, str):
                    inner.add(b.lower())
                    continue
                if not (isinstance(b, list) and len(b) == 2 and isinstance(b[0], str)):
                    return "let bindings must look like (name value)"
                bad = walk(b[1], inner if h == "let*" else scope, depth + 1)
                if bad:
                    return bad
                inner.add(b[0].lower())
            for body in rest[1:]:
                bad = walk(body, inner, depth + 1)
                if bad:
                    return bad
            return None
        if h in ("dolist", "dotimes"):
            if not rest or not isinstance(rest[0], list) or len(rest[0]) < 2 \
                    or not isinstance(rest[0][0], str):
                return "%s needs (var form)" % h
            bad = walk(rest[0][1], scope, depth + 1)
            if bad:
                return bad
            inner = scope | {rest[0][0].lower()}
            for body in rest[0][2:] + rest[1:]:
                bad = walk(body, inner, depth + 1)
                if bad:
                    return bad
            return None
        if h == "cond":
            for clause in rest:
                if not isinstance(clause, list):
                    return "cond clauses must be lists"
                for part in clause:
                    if isinstance(part, str) and part.lower() == "t":
                        continue
                    bad = walk(part, scope, depth + 1)
                    if bad:
                        return bad
            return None
        if h in _REPL_SPECIAL:                # if when unless and or progn
            for part in rest:
                bad = walk(part, scope, depth + 1)
                if bad:
                    return bad
            return None
        if h not in funcs:
            return "function %s is not allowed in the typed REPL" % head
        hof = _REPL_HOF.get(h)
        for i, part in enumerate(rest):
            if hof is not None and i == hof:
                bad = designator(part)
                if bad is None and isinstance(part, list) and part and \
                        part[0].lower() == "lambda":
                    bad = walk(part, scope, depth + 1)
                if bad:
                    return bad
                continue
            bad = walk(part, scope, depth + 1)
            if bad:
                return bad
        return None

    return walk(form, set(), 0)


class SessionManager:
    """Runs sessions on background threads; one at a time."""

    def __init__(self, registry=None, generators=None):
        self.registry = registry or ToolRegistry()
        self.generators = generators or {"demo": demo_generate,
                                         "live": live_generate}
        self._sessions = {}
        self._twin = None               # the no-memory comparison build, while it runs
        self._busy = False
        self.lessons = orc.LessonStore(AGENT_DIR / "lessons.json")
        self.live_spend = 0.0
        self.live_cap = LIVE_SPEND_CAP_USD      # raised only by the user (allow_spend)
        self._lock = threading.Lock()
        self.projects = projects.ProjectStore(self.registry.path.parent)
        self._registries = {}

    def busy(self):
        """True while a session is running."""
        return self._busy

    def acknowledge_spend(self):
        """Let the build that is waiting at its spending limit go on. ``(resumed, status)``.

        The build gets one more build's worth, and the limit of the server run is
        raised as far as that needs, so the two never contradict each other.
        """
        with self._lock:
            waiting = [x for x in self._sessions.values() if x.state == "running" and x.paused]
        if not waiting:
            return False, self.spend_status()
        sess = waiting[0]
        need = self.live_spend + sess.cost_usd + MAX_SESSION_USD
        with self._lock:
            self.live_cap = round(max(self.live_cap, need), 2)
        return sess.allow_more_spend(), self.spend_status()

    def spend_status(self):
        """Live spending of this server run: finished builds plus the one under way."""
        with self._lock:
            running = [x for x in self._sessions.values() if x.state == "running" and x.mode == "live"]
            twin = self._twin if self._twin is not None and self._twin.mode == "live" else None
        current = sum(x.cost_usd for x in running) + (twin.cost_usd if twin is not None else 0.0)
        return {"spent_usd": round(self.live_spend + current, 5), "cap_usd": self.live_cap,
                "session_usd": round(sum(x.cost_usd for x in running), 5),
                "paused": bool([x for x in running if x.paused])}

    def allow_spend(self, amount=LIVE_SPEND_CAP_USD):
        """Raise this server run's live spending limit by AMOUNT; the user's acknowledgement.

        The limit never ends anything by itself: it pauses spending until the
        user has seen the figure and allows more. Returns the new limit.
        """
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            amount = 0.0
        with self._lock:
            if 0 < amount <= LIVE_SPEND_CAP_USD:
                self.live_cap = round(self.live_cap + amount, 2)
            return self.live_cap

    def registry_for(self, project=None):
        """The tool registry of PROJECT (the built-in one when unknown)."""
        pid = self.projects.resolve(project)
        if pid == projects.BUILTIN:
            return self.registry
        if pid not in self._registries:
            self._registries[pid] = ToolRegistry(self.projects.tools_path(pid))
        return self._registries[pid]

    def project_note(self, project=None):
        """One line telling the model which program it is extending, and how."""
        meta = self.projects.get(self.projects.resolve(project))
        if not meta or meta["builtin"]:
            return ""
        return ("PROJECT: %s%s. Its saved tools are in the REGISTRY below. To ADD a "
                "feature, build new tools that call the existing ones. To CHANGE a "
                "tool, build it again under the SAME name: it replaces the old "
                "version only if the tools that call it still pass their tests. "
                "Keep every argument shape used by the existing tools. Never add a "
                "renamed copy of a saved tool (render-x next to x-html): the copy is "
                "left unused and the page keeps showing the old one."
                % (meta["name"], " - " + meta["description"] if meta["description"] else ""))

    def start(self, prompt, mode="demo", compare=False, expected=None,
              oracle=None, project=None, visual=True, advice=True):
        """Returns (session_id, None) or (None, error).

        ``compare`` also runs the same prompt against an empty, throwaway
        registry afterwards (the no-memory arm) so savings and answer
        agreement are measured rather than estimated.
        """
        if not isinstance(prompt, str) or not prompt.strip():
            return None, "empty prompt"
        if len(prompt) > 2000:
            return None, "prompt too long"
        if mode not in self.generators:
            return None, "unknown mode"
        if self.generators[mode] is demo_generate and \
                self.projects.resolve(project) != projects.BUILTIN:
            # The scripted model only knows its example prompts (a square, a ray
            # tracer). Run inside a real project it files those under the project.
            return None, ("the demo model only works in Scratchpad; choose the Live "
                          "model to build in this project")
        if mode == "live" and self.live_cap - self.live_spend < MIN_BUILD_USD:
            # Starting anyway gave builds a two-cent budget that ended them after one
            # call (live build 9503ef3968). Refuse, and say how to go on.
            return None, ("live spending limit reached: $%.2f of the $%.2f allowed for this "
                          "server run is spent. Allow more to go on."
                          % (self.live_spend, self.live_cap))
        with self._lock:
            if self._busy:
                return None, "busy"
            self._busy = True
            sess = Session(prompt.strip(), self.generators[mode],
                           registry=self.registry_for(project), mode=mode,
                           expected=expected, oracle=oracle,
                           lessons=self.lessons,
                           postmortem_dir=AGENT_DIR / "postmortems")
            sess.project = self.projects.resolve(project)
            sess.project_note = self.project_note(project)
            sess.visual = sess.visual and bool(visual)
            sess.requirements_text = self.projects.requirements(sess.project)
            sess.integration_text = self.projects.integration(sess.project)
            sess.held_out_text = self.projects.held_out(sess.project)
            # Guidance on how to structure an app (one function per command or page). Without
            # it the model chooses the structure itself; the proofs do not depend on either.
            sess.use_advice = bool(advice) and os.environ.get("GRAYGOO_ADVICE", "1").strip().lower() \
                not in ("0", "off", "false", "no")
            if mode == "live":
                sess.hold_out = True
                sess.save_held_out = (lambda text, pid=sess.project:
                                      self.projects.set_held_out(pid, text))
                sess.goal_check = True
                sess.write_integration = True
                sess.save_integration = (lambda text, pid=sess.project:
                                         self.projects.set_integration(pid, text))
            if mode == "live":          # never more than what is left of the process cap
                sess.max_usd = min(MAX_SESSION_USD, self.live_cap - self.live_spend)
                sess.pause_on_spend = True       # at the limit it waits for the user
            if sess.project != projects.BUILTIN:
                sess.prior_goals = [r.get("prompt") for r in self.history(60, sess.project)
                                    if r.get("mode") == mode and r.get("arm") == "main"]
                last = self._last_summary(sess.project, mode)
                if last is not None:
                    sess.prior_unfinished = last.get("outcome") != "success"
                    goal = (last.get("verification") or {}).get("goal") or {}
                    sess.prior_missing = [str(x) for x in goal.get("missing") or []][:4]
            sess.compare = "running" if compare else None
            self._sessions[sess.id] = sess
        threading.Thread(target=self._chain, args=(sess, compare),
                         daemon=True).start()
        return sess.id, None

    def cancel(self, session_id=None):
        """Stop the running session (or SESSION_ID). ``(cancelled, session_id)``."""
        with self._lock:
            running = [x for x in self._sessions.values() if x.state == "running"
                       and (session_id is None or x.id == session_id)]
            twin = self._twin
            if twin is not None and twin.state == "running" and session_id in (None, twin.id, twin.pair):
                running.append(twin)
        hit = [x.id for x in running if x.cancel()]
        return bool(hit), (hit[0] if hit else None)

    def _chain(self, sess, compare):
        try:
            sess.run()
            self.projects.touch(sess.project)
            if sess.mode == "live":
                self.live_spend += sess.cost_usd
            if compare and sess.state == "cancelled":
                sess.compare = None          # nothing to compare a stopped build with
            if compare and sess.state != "cancelled":
                scratch = tempfile.mkdtemp(prefix="gg-nomem-")
                try:
                    twin = Session(
                        sess.prompt, sess.generate,
                        registry=ToolRegistry(Path(scratch) / "tools.json"),
                        mode=sess.mode, arm="nomem", pair=sess.id,
                        expected=sess.expected, oracle=sess.oracle,
                        lessons=self.lessons,
                        postmortem_dir=AGENT_DIR / "postmortems")
                    twin.project = sess.project
                    twin.visual = False
                    with self._lock:
                        self._twin = twin
                    twin.run()
                    self.live_spend += twin.cost_usd if sess.mode == "live" else 0.0
                finally:
                    with self._lock:
                        self._twin = None
                    shutil.rmtree(scratch, ignore_errors=True)
                # a stopped comparison is no comparison
                sess.compare = None if twin.state == "cancelled" else "done"
        finally:
            with self._lock:
                self._busy = False

    # -- evidence snapshots -------------------------------------------
    def snapshots(self):
        """Shipped recordings (dashboard/evidence) plus user pins."""
        out = []
        for folder, kind in ((ROOT / "dashboard" / "evidence", "recorded"),
                             (AGENT_DIR / "snapshots", "pinned")):
            for path in sorted(folder.glob("*.json")):
                try:
                    snap = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(snap, dict) and isinstance(snap.get("rows"), list):
                    snap["id"] = "%s:%s" % (kind, path.stem)
                    snap["kind"] = kind
                    out.append(snap)
        return out

    def pin(self, label):
        """Save the current (post-reset) history as a named snapshot."""
        label = (label or "").strip()[:80] or "pinned run"
        rows = self.history(500)
        if not rows:
            return None, "nothing to pin yet"
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "run"
        folder = AGENT_DIR / "snapshots"
        folder.mkdir(parents=True, exist_ok=True)
        modes = {r.get("mode") for r in rows}
        snap = {"label": label, "created": round(time.time(), 3),
                "mode": "live" if "live" in modes else "demo",
                "estimated": any(r.get("estimated") for r in rows),
                "rows": rows}
        (folder / ("%s.json" % slug)).write_text(json.dumps(snap, indent=1),
                                                 encoding="utf-8")
        return slug, None

    def get(self, session_id, since=0):
        sess = self._sessions.get(session_id)
        return sess.snapshot(since) if sess else None

    def call_tool(self, text, mode=None, project=None):
        """Run one allow-listed call of a saved tool. Zero model tokens."""
        base = self.registry_for(project)
        reg = base.for_mode(mode) if mode else base
        names = {t["name"] for t in reg.load()}
        text = quote_literals(text) if isinstance(text, str) else text
        problem = safe_expr_check(text, names)
        if problem:
            out = {"ok": False, "error": problem, "tokens": 0}
            self._log_call(str(text)[:600], mode, project, dict(out, value="", error="refused: " + problem))
            return out
        prelude = reg.prelude()
        text = re.sub(r"#'([^\s()'#]+)", r"(function \1)", text)
        env = _worker_fn("%s\n%s" % (prelude, text))
        out = {"ok": bool(env.get("ok")), "value": env.get("return_value"),
               "error": (env.get("error") or "")[:300],
               "elapsed_ms": env.get("elapsed_ms"), "tokens": 0}
        self._log_call(text, mode, project, out)
        return out

    def _log_call(self, text, mode, project, out):
        """Append one typed-REPL call to ``calls.jsonl`` beside the registry."""
        try:
            path = self.registry.path.parent / "calls.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "t": round(time.time(), 3), "project": self.projects.resolve(project),
                    "mode": mode, "call": text, "ok": out["ok"],
                    "value": (out.get("value") or "")[:2000], "error": out.get("error"),
                    "elapsed_ms": out.get("elapsed_ms")}) + "\n")
        except OSError:
            pass

    def _last_summary(self, project, mode):
        """The summary of the newest main build of PROJECT in MODE, or None."""
        rows = [r for r in self.history(60, project) if r.get("mode") == mode and r.get("arm") == "main"]
        if not rows:
            return None
        found = None
        try:
            text = (AGENT_DIR / "sessions" / (rows[-1]["session_id"] + ".jsonl")).read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            if '"summary"' in line:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("kind") == "summary":
                    found = ev
        return found

    def history(self, limit=40, project=None):
        """Per-session summaries from the JSONL logs, oldest first.

        With PROJECT given, only that project's sessions (newest LIMIT of them).
        """
        out = []
        pid = self.projects.resolve(project) if project else None
        epoch = self.registry_for(pid).epoch()
        files = sorted((AGENT_DIR / "sessions").glob("*.jsonl"),
                       key=lambda p: p.stat().st_mtime)
        for path in (files if pid else files[-limit:]):
            row = row_from_log(path)
            if row and row.get("t", 0) >= epoch and \
                    (pid is None or row.get("project", projects.BUILTIN) == pid):
                out.append(row)
        return out[-limit:]

    def tools(self, mode=None, project=None):
        base = self.registry_for(project)
        reg = base.for_mode(mode) if mode else base
        loaded = reg.load()
        meta = toolmeta.describe_all(loaded)
        for name in goalcheck.unused_functions(loaded):
            if name in meta:
                meta[name]["unused"] = True
        return [{"name": t.get("name"), "description": t.get("description"),
                 "definition": t.get("definition"), "session": t.get("session"),
                 "created": t.get("created"), "uses": t.get("uses", 0),
                 "tests": t.get("tests", []),
                 "prompts": len(t.get("prompts", [])),
                 "mode": t.get("mode") or "demo",
                 "meta": meta.get(t.get("name"))}
                for t in loaded]

    def active(self):
        """The run in progress, if any: ``{session_id, prompt, project, mode}``."""
        with self._lock:
            running = [s for s in self._sessions.values()
                       if s.state == "running" and s.arm == "main"]
        if not (self._busy and running):
            return {"session_id": None}
        sess = running[-1]
        return {"session_id": sess.id, "prompt": sess.prompt,
                "project": sess.project, "mode": sess.mode}
