# Architecture Overview

Aligns the original specification (`plan.md` §§5–7, 10, 19–28) with the
implemented repository layout so docs and code stay in sync.

## Actual Runtime Topology (Three Cooperating Layers)

GrayGoo started as a Common Lisp runtime specification and evolved into a
**Python control plane driving sandboxed SBCL workers**, alongside a
**pure-Python executable-distillation benchmark engine** and a **Common Lisp
ASDF reference kernel**:

1. **Interactive Agent & Local Dashboard (Python → Sandboxed SBCL)**
   - Control plane: `agent_session.py`, `dashboard/server.py`, `dashboard/agent.js` (zero-XSS DOM rendering, `127.0.0.1` loopback, secret redaction).
   - Static & semantic gates: `s_expr.py` (rejects CL reader escapes `|...|`, `\x`, `#.`, `#|`, `#+`/`#-`, `#1=`), `risk.py` (R0–R6), `lispstyle.py` (purity, case, escaping, host-stream & trust lints), `oracle.py` (independent Python reference oracles, failure classes, near-miss detection).
   - Sandboxed SBCL execution: `lispserver.py` (warm hex-framed SBCL with lexically captured wire stream, `*terminal-io*` redirection, randomized-package tamper detection, `serious-condition` catching) and `workers.py` (fresh read-all-before-compile SBCL workers), both started behind `ossandbox.py` with allowlisted env.
   - Proof-of-doneness & app mounting: `qualify.py` (wiring, replay, state row shapes, evidence strength), `acceptance.py` (zero-token visitor/auth/CRUD checks), `interfaces.py`, `requirements.py` (user requirements + held-out integration tests), `mount.py` (SQLite-backed local app server), `webkit.py`, `provenance.py`, `repairkinds.py`.

2. **Executable Capability Distillation & Composition Engine (Python)**
   - `execaps.py` + `distill.py` + `benchmarks/run_abcd.py`: the engine behind GrayGoo's decisive A/B/C/D empirical results (Family R & Family W).
   - Synthesizes pure Python `solve`/`applies` capabilities gated by AST validation (`StringIO`-only `io` proxy, no file/process/eval primitives) and rehearsed in `ossandbox.popen` with `-I` isolation and allowlisted env.
   - Performs deterministic `SEQ`/`MAP` composition search, concept-aware paraphrase matching with literal veto-word precedence, and automatic sibling-pair discovery (`distill.discover_sibling_pairs`).

3. **Core Research Pipeline, External Evaluator & Common Lisp Reference Kernel**
   - `pipeline.py`, `promotion.py` (fail-closed policy floors, thread-safe atomic version/epoch persistence, monotonic rollback epochs), `evaluator/service.py` (separate subprocess hidden-case & metamorphic evaluator), `pool.py` (hardened persistent SBCL pool), `transfer.py`, `events.py`, `fingerprint.py`, `manifest.py`.
   - `graygoo.asd` + `src/` (25 `evo.*` packages): `src/worker/worker.lisp` and `src/rehearsal/rehearsal.lisp` are loaded by Python workers; `src/kernel/dispatch.lisp` (synchronized versioned epoch dispatch with copy-on-write snapshots), `src/capability/registry.lisp` (locked write-once FNV-1a hashed persistence), and `src/memory/transfer.lisp` (delta-enforcing transfer gate) serve as the Lisp reference kernel verified by `tests/lisp/*.lisp`.

## Trust Domains (plan.md §6)

| Domain | Name | Contents | Mutable by agent? |
|---|---|---|---|
| A | Trusted Kernel | Dispatch, workers, OS sandbox, ledger, promotion, credentials, rollback | No — external release only |
| B | Active Application | Promoted capabilities, tools, mounted app handlers | Yes — only after verification gates |
| C | Speculative Workers | Disposable/warm SBCL or Python `-I` children behind `ossandbox.py` | N/A — never touches canonical state |
| D | Evaluator & Oracles | Hidden suite (`evaluator/`), independent Python oracles (`oracle.py`), held-out checks | No — read-only / hidden from builder |

## OS Sandbox Posture (`ossandbox.py` & `manifest.py`)

- **Enforced on Windows (default `GRAYGOO_OS_SANDBOX=strict`, fail-closed):**
  - Win32 Job Object (`KILL_ON_JOB_CLOSE`, `ActiveProcessLimit=1`, `ProcessMemoryLimit`, UI restrictions)
  - Low Integrity token (`S-1-16-4096`) with Low-labelled `TEMP`/`TMP`
  - Explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` (stdio only) + allowlisted child environment
- **Explicitly NOT enforced (`ossandbox.NOT_ENFORCED`):**
  - Outbound network blocking (requires AppContainer / firewall rule)
  - Reads of Medium-integrity user files (e.g. `.env` / `hidden_cases.json` on same OS account)
  - Linux OS sandboxing (CI sets `GRAYGOO_OS_SANDBOX=permissive` on `ubuntu-latest`)

## Mutation Risk Levels (plan.md §7)

| Level | Scope | Key extra gates |
|---|---|---|
| R0 | Pure function | Isolated compile, unit + property + perf |
| R1 | Local mutable state | State-diff, replay |
| R2 | Shared canonical state | Forked state, invariants |
| R3 | Schema/API contract | Migration, compat, coexistence |
| R4 | External effects | Virtualization, dry-run, approval |
| R5 | Agent policy | Offline benchmark, control group, hidden suite |
| R6 | Kernel/evaluator | Promotion-forbidden in-process |
