# Thesis (Sharpened & Evidence-Grounded)

## Core hypothesis (plan.md §2, refined by empirical results)

> Repeated LLM reasoning can be permanently replaced by **independently
> verified, sandboxed executable capabilities** — cutting model calls and
> tokens on related and composite tasks without sacrificing correctness —
> **only when the harness, not the model, owns applicability gating,
> verification, provenance, and promotion.**

## North-star principle (plan.md §93)

The optimization target is not "how much code can the model generate" but:

> How much model reasoning can the system permanently replace with safe,
> reusable computation?

Expected lifecycle of a mature domain:

```text
early life:    LLM reasoning dominates
middle life:   LLM synthesis + verified capabilities cooperate
mature domain: verified capabilities & compositions dominate; LLM handles novelty only
```

## Four empirically sharpened pillars

1. **Executable reuse beats prompt memory.**
   - Prompt-injected text/lesson memory on novel transfer (Family A, 16 held-out tasks) moved only **1/16 tasks** at **+65% to +135% token cost** ([core-experiment-gate.md](core-experiment-gate.md)).
   - Distilled executable capabilities + deterministic composition (Family W + Family R, 21 held-out tasks) solved **15/21 tasks with 0 LLM calls** (**3.6×–5.8× fewer calls**, **2.1×–5.6× fewer tokens**, **0 harmful reuse**; [decisive-experiment.md](decisive-experiment.md)).
2. **Applicability precision is load-bearing.**
   - Ungated reuse immediately causes negative transfer (`matched-rerun.md`, Arm C composite misfires).
   - Combining structural preconditions (`applies`), concept-aware signature matching (`execaps.py`), and literal veto-word precedence (`distill.mine_vetoes`, 3/3 adversarial traps blocked in [beyond-cache.md](beyond-cache.md)) lets paraphrased tasks reuse safely while near-match traps abstain cleanly.
3. **Green-stop: the harness declares doneness, never the model.**
   - Model self-reports are never trusted. `qualify.py`, `acceptance.py`, `oracle.py`, `requirements.py`, and `interfaces.py` enforce graded proofs (`user` > `independent` > `self`), held-out integration checks, state row-shape agreement, guarded rollback on regression, and explicit provenance accounting (`provenance.py`, `repairkinds.py`) separating engineered repair rules from learned behavior.
4. **Fail-closed isolation with candid limits.**
   - Untrusted synthesis runs inside isolated OS-sandboxed children (`ossandbox.py` Win32 Job Objects + Low Integrity + explicit Handle Lists, allowlisted env, read-all-before-compile SBCL workers, `StringIO`-only Python AST/runtime gate in `distill.py`), while explicitly recording what is *not* enforced (`ossandbox.NOT_ENFORCED`: outbound network, Medium-integrity reads, Linux OS sandboxing).

## What counts as true learning (plan.md §§4.4, 67)

- **Transfer required:** A one-off fix is a patch; it earns skill status only after independent reuse without severe regressions and with positive success or token delta (`transfer.py`, `src/memory/transfer.lisp`).
- **Sublinear library growth (still open):** Rising capability count alone is memorization. `distill.discover_sibling_pairs()` now automates candidate detection for parameterized sibling collapse (`distill.generalize_pair`), while proving live sublinear compression across unseen families remains an active research milestone.

## Desired long-term trends

```text
capability reuse             ↑   (proven on Family R/W & guided prompts)
held-out task success        ↑   (proven on Family W 9/9 vs 6/9, R 11/12 vs 10/12)
LLM calls / tokens per task  ↓   (proven 3.6×–5.8× fewer calls on R/W; open on unrelated novel apps)
harmful reuse / regressions  → 0 (enforced by preconditions, veto mining, guarded rollback)
capability library growth    sublinear (automated candidate discovery implemented; live proof open)
```
