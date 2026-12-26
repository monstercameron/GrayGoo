# Roadmap & Current Status

Tracks build phases from `plan.md` §§78–79, `memory.md` §35, and verified
repository milestones. CI (`.github/workflows/ci.yml`) is the executable
source of truth for offline gates.

## Completed Milestones (Verified)

- **Core Lisp ASDF kernel & worker substrate:** `graygoo.asd` (25 `evo.*` packages), synchronized copy-on-write epoch dispatch (`src/kernel/dispatch.lisp`), write-once hashed capability registry (`src/capability/registry.lisp`), delta-enforcing transfer gate (`src/memory/transfer.lisp`), SBCL regression probes (`tests/lisp/`).
- **Phase I — Prompt-Memory Baselines (honest null result):** Family A (43 tasks) baselines A/B/C/D, transfer-2 expansion, matched-rerun fast-path, repeat-stream caching/churn, and L1–L6 lesson experiments recorded (`documents/core-experiment-gate.md`, `documents/lesson-key-experiment.md`). Proved prompt-only memory does not flip novel-procedure transfer.
- **Phase II — Executable Reuse, Composition & Precision:** Distilled Python capability engine (`execaps.py`, `distill.py`, `benchmarks/run_abcd.py`) proved **15/21** held-out tasks solved at **0 LLM calls** (3.6×–5.8× fewer calls, 2.1×–5.6× fewer tokens, 0 harmful reuse) across Family W & R (`documents/decisive-experiment.md`), veto-word precision blocked 3/3 adversarial traps (`documents/beyond-cache.md`), extended with concept-aware paraphrase matching and automatic sibling-pair discovery (`distill.discover_sibling_pairs`).
- **Phase III — Interactive Agent, Proof-of-Doneness & Dashboard:** Autonomous Lisp tool & Web/CLI app builder (`agent_session.py`, `dashboard/`), warm tamper-evident SBCL server (`lispserver.py`), zero-token qualification (`qualify.py`), visitor checks (`acceptance.py`), independent Python oracles (`oracle.py`), user/held-out requirements (`requirements.py`), guarded rollback, provenance/repair auditing (`provenance.py`, `repairkinds.py`), and 2,400+ offline unit tests.
- **Security & Trust-Boundary Hardening:**
  - Fail-closed Win32 OS sandbox (`ossandbox.py`: Job Object + Low Integrity + Handle List) wired into `workers.py`, `lispserver.py`, `pool.py`, and `distill.py`.
  - `distill.py` `io` restricted to `StringIO`-only proxy + allowlisted rehearsal env.
  - `lispserver.py` lexically isolated wire stream + `*terminal-io*` redirection + `serious-condition` handling; `lispstyle.py` rejects host stream references.
  - `s_expr.py` closes CL escaped-symbol (`|...|`, `\x`) and dispatch reader-macro (`#.`, `#|`, `#+`/`#-`, `#1=`) differentials against SBCL (#73).
  - `promotion.py` enforces evaluator policy floors, thread-safe atomic commits, and monotonic rollback epochs.
  - `qualify.py` `real_rows` preservation and `ToolRegistry` per-prompt call caching fixed and regression-tested.

## Active Open Milestones (Next High-Leverage Work)

1. **Unify the Lisp runtime & executable-reuse engine:** Port `execaps.py` / `distill.py`'s verified reuse + composition + veto loop onto SBCL capabilities persisted via `promotion.py` / `src/capability/` so the Lisp runtime itself carries the decisive benchmark win.
2. **Prove live sublinear library growth (`growth_sublinear`):** Wire `distill.discover_sibling_pairs()` → `distill.generalize_pair()` into automatic consolidation and verify shrinking capability-per-procedure ratio on expanding families.
3. **Run prepared live experiments (requires API budget):**
   - `autonomy_experiment.py` (5-arm kit/advice ablation across 4 unseen app domains).
   - `app_economics.py` (Latin-square warm vs. cold cost trajectory to test whether $/function falls over time).
   - Paraphrased live transfer benchmark confirming zero-LLM reuse outside verbatim prompt templates.
4. **Close remaining OS sandbox & architecture gaps:**
   - Outbound network containment (Win32 AppContainer) and Linux OS sandbox (`seccomp`/namespaces) so `ossandbox.py` enforces cross-platform isolation.
   - Separate OS account / host isolation for `evaluator/hidden_cases.json`.
   - Decompose `agent_session.py` (~6.3k lines) and `dashboard/agent.js` (~4.1k lines) into focused, independently tested modules and archive or wire remaining unused legacy modules.

## Post-v1 (Gated on Core Unification & Live Economics)

Shadow traffic execution, canary rollouts, versioned schema migrations, macro synthesis, policy self-improvement, and distributed rehearsal workers.
