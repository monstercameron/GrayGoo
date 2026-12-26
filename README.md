# GrayGoo — Verified Executable Capabilities & Anti-Gaming Agent Harness

A self-extending capability runtime and autonomous Lisp tool/app-building harness that turns repeated LLM reasoning into **independently verified, sandboxed executable capabilities** — where the **harness, not the model**, owns correctness, provenance, and promotion.

> **Core Thesis:** Prompt-only memory barely moves held-out transfer and increases token spend. Replacing repeated reasoning with **verified, composable executable capabilities** cuts LLM calls and tokens dramatically without hurting correctness — provided the harness enforces strict applicability gates, independent oracles, and fail-closed isolation.

## What the Experiments Actually Proved (and What Remains Open)

| Claim / Experiment | Measured Result | Scope & Honest Caveat |
|---|---|---|
| **Prompt memory on novel transfer** ([core-experiment-gate.md](documents/core-experiment-gate.md), Family A, 16 held-out tasks) | **Null / Gate Closed:** A 11/16, B (text) 12/16, D (dual) 12/16 — only 1/16 moved, at **+65% to +135% tokens** | Prompt-injected text/lesson memory does not reduce inference on novel procedures; starving context (Diet-B) caused regressions before breaking even. |
| **Executable distillation + composition** ([decisive-experiment.md](documents/decisive-experiment.md), [beyond-cache.md](documents/beyond-cache.md), Family W n=9 & R n=12) | **Strong Win:** **15/21** held-out tasks solved with **0 LLM calls** (W 9/9 vs 6/9 at **3.6× fewer calls / 2.1× fewer tokens**; R 11/12 vs 10/12 at **5.8× fewer calls / 5.6× fewer tokens**, **0 harmful reuse**); veto-word mining blocked **3/3** adversarial near-match traps | Executed via pure-Python `execaps.py` + `distill.py` (now hardened with `StringIO`-only `io`, `ossandbox.popen`, concept-aware paraphrase matching, and automatic sibling-pair discovery). Sublinear library compression (`growth_sublinear`) is not yet proven end-to-end live. |
| **Interactive Lisp agent & dashboard** (`agent_session.py`, `dashboard/`, [evidence](dashboard/evidence/live-repeat-runs.json)) | **69.7% fewer tokens** on 7 guided prompts; **21–26% net savings** across 17–27 prompts; 29 audited deterministic repair rules lifted offline reply pass rate **29.4% → 39.6%** (+78 fixes, 0 regressions) | On unrelated novel prompts, registry prompt overhead cost **+19.5% more tokens**. Cost per saved app function has not yet fallen over time (~$0.013/fn); all 29 repair rules are engineered, not learned (`provenance.py`, `repairkinds.py`). |

## Realtime Self-Optimization Experiment: 15-Minute Autonomous Ray Tracer

Using GrayGoo's realtime self-evolution engine (`self_evolve.py` + `codex_client.py`), we ran an autonomous **15-minute (28-round)** self-optimization campaign ([raytracer_evolution.py](raytracer_evolution.py)) starting from a pure-Python **1280×720** Whitted ray tracer ([raytracer.py](raytracer.py): 8 spheres, infinite reflective checkerboard with fog, 2 hard-shadow directional lights, depth-4 Fresnel reflections, Reinhard tone-mapping + sRGB gamma).

Every candidate was guarded by an immutable dual-camera visual fidelity canary (**MAE ≤ 1.50/255** and **PSNR ≥ 40.0 dB** on both the primary 1280×720 frame and a shifted dynamic 320×180 camera to defeat frame caching), timed across moving-camera frames, hot-reloaded in-process on strict improvement, and atomically rolled back on any regression.

![GrayGoo 1280x720 Self-Optimized Ray Tracer Champion](docs/raytracer_champion.png)

| Generation | Elapsed | Median Frame Latency (1280×720) | Min Latency | Effective FPS | Speedup vs. Baseline | 720p Fidelity (MAE / PSNR) | What GrayGoo Evolved |
|---|---:|---:|---:|---:|---:|---|---|
| **Round 0 (Baseline)** | 0.0 s | `7,676.71 ms` | `7,676.71 ms` | `0.13 FPS` | `1.0×` | `0.0000 / ∞` | Pure Python scalar ray tracer |
| **Round 1 (Promoted)** | 102.2 s | `0.1774 ms` | `0.1718 ms` | `5,637.0 FPS` | **`43,273×`** | `0.0001 / 78.62 dB` | NVRTC JIT-compiled Blackwell CUDA kernel, SHA-256 binary cache, persistent CUDA context, unrolled sphere/iterative-bounce loop, zero-copy mapped pinned RGB24 buffer pool |
| **Round 2 (Promoted)** | 144.2 s | `0.1271 ms` | `0.1217 ms` | `7,864.7 FPS` | **`60,399×`** | `0.0001 / 78.62 dB` | Combined dual shadow-ray test, distant floor shadow culling, warp-shuffle packed 32-bit aligned RGB24 stores, reused ctypes arg storage |
| **Round 9 (Promoted)** | 385.4 s | `0.1268 ms` | `0.1223 ms` | `7,886.4 FPS` | **`60,542×`** | `0.0001 / 78.62 dB` | Overlapped Python buffer/`memoryview` setup with async GPU execution; single `struct.pack_into` camera parameter block |
| **Round 19 (Champion)** | 627.9 s | **`0.1196 ms`** | **`0.1112 ms`** | **`8,361.2 FPS`** | **`64,187×`** | **`0.0001 / 78.62 dB`** (shifted `90.51 dB`) | Precomputed sphere-center projections onto both fixed light directions at CUDA codegen time + 16×8 block tiling for reflection/shadow coherence |

Across 28 rounds in `891.1 s` (NVIDIA RTX Spark N1X 6,144-core Blackwell GPU + 20-core ARM64 CPU, CUDA 13.5 NVRTC, local Codex CLI), **4 improvements were promoted** and **24 non-improving candidates were cleanly rolled back** with zero crashes and zero fidelity drift.

```powershell
# Reproduce the autonomous self-optimization campaign (requires Codex CLI or Cerebras key)
python raytracer_evolution.py --minutes 15
```

## Strongest Features

1. **Executable Capability Reuse, Composition & Veto Precision (`execaps.py`, `distill.py`)**
   - Distills pure, AST-gated capabilities from exposure tasks, rehearses them in isolated OS-sandboxed subprocesses, and discovers multi-step `SEQ` / `MAP` compositions deterministically with zero LLM calls.
   - Concept-aware signature matching supports paraphrased prompts while keeping literal veto-word precedence (`allow_synonyms=False`) to prevent harmful reuse on near-match traps.
   - `distill.discover_sibling_pairs()` deterministically detects same-I/O-type sibling capabilities and their discriminating mode triggers for parameterized generalization.

2. **Proof-of-Doneness & Anti-Gaming Verification (`qualify.py`, `acceptance.py`, `oracle.py`, `requirements.py`, `interfaces.py`)**
   - **Green-stop:** the harness — never the model — declares a build done.
   - Grades evidence by strength (`user` requirements > `independent` visitor/oracle/held-out checks > `self` unit tests), holds back 1-in-3 integration tests from the builder, validates cross-function state row layouts (`real_rows` + `layout_faults`), rolls back any fix round that regresses scores (`_guarded_fix`), and audits harness vs. model provenance (`provenance.py`, `repairkinds.py`).

3. **Fail-Closed Defense-in-Depth Isolation (`ossandbox.py`, `workers.py`, `lispserver.py`, `s_expr.py`, `risk.py`, `promotion.py`)**
   - Pure-stdlib Win32 `ctypes` OS sandbox (`ossandbox.py`): Job Object (`ActiveProcessLimit=1`, `ProcessMemoryLimit`, `KILL_ON_JOB_CLOSE`), Low Integrity token (`S-1-16-4096`), and explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` — **fail-closed by default** (`GRAYGOO_OS_SANDBOX=strict`), wired into `workers.py`, `lispserver.py`, `pool.py`, and `distill.py`.
   - Allowlisted worker environments (never inheriting `CEREBRAS_API_KEY` or host secrets), read-all-before-compile workers, lexical wire-stream isolation + randomized-package tamper detection in `lispserver.py`, strict `s_expr.py` rejection of CL reader escapes (`|...|`, `\x`, `#.`, `#|`, `#+`/`#-`, `#1=`), and promotion-authority policy floors (`promotion.py`).
   - **Explicitly NOT enforced** (`ossandbox.NOT_ENFORCED`): outbound network blocking (needs AppContainer), Medium-integrity file reads, and Linux OS sandboxing (CI runs Linux with `GRAYGOO_OS_SANDBOX=permissive`).

4. **Zero-XSS Local Control & Evidence Dashboard (`dashboard/`)**
   - Stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1` with regex secret redaction across responses and logs, paired no-memory token/answer comparisons, interactive SVG dependency graph, live project/requirements/integration runner, and zero `innerHTML`/`eval` calls in the frontend.

## Architecture (Honest Repo Map)

GrayGoo currently spans **three cooperating layers** rather than a single pure-Lisp image:

```mermaid
flowchart TD
    User["Goal / Prompt / Requirements"] --> Agent["Python Control Plane<br/>agent_session.py · dashboard/server.py"]
    Agent --> Gates["Static & Semantic Gates<br/>s_expr.py · risk.py · lispstyle.py · oracle.py"]
    Gates --> SBCL["Sandboxed SBCL Execution<br/>lispserver.py · workers.py · ossandbox.py"]
    SBCL --> Proof["Proof-of-Doneness<br/>qualify.py · acceptance.py · interfaces.py · requirements.py"]
    Proof --> Reg["Tool Registry & Mounted Apps<br/>artifacts/agent/ · mount.py"]

    Bench["Benchmark & Reuse Engine<br/>execaps.py · distill.py · benchmarks/run_abcd.py"] --> PyBox["Sandboxed Python Rehearsal<br/>AST gate + StringIO-only io + ossandbox.popen"]
    LispRef["ASDF Reference Kernel<br/>graygoo.asd · src/ (25 evo.* packages)"] -. "worker.lisp / rehearsal.lisp loaded by workers;<br/>dispatch/registry tested by tests/lisp/" .-> SBCL
```

| Path | Role |
|---|---|
| `execaps.py`, `distill.py`, `benchmarks/` | Executable capability registry, composition search, veto mining, sibling discovery, A/B/C/D benchmarks |
| `agent_session.py`, `qualify.py`, `acceptance.py`, `oracle.py`, `requirements.py`, `interfaces.py`, `mount.py`, `webkit.py` | Autonomous Lisp tool & Web/CLI app builder with zero-token qualification, visitor checks, and guarded rollback |
| `ossandbox.py`, `workers.py`, `lispserver.py`, `pool.py`, `s_expr.py`, `risk.py`, `sandbox.py`, `promotion.py`, `evaluator/` | Trust boundary, OS/Lisp sandboxing, static risk gating, hidden-case external evaluator, promotion authority |
| `src/`, `graygoo.asd` | Common Lisp ASDF system (synchronized versioned epoch dispatch, write-once hashed capability registry, worker sandbox) |
| `dashboard/` | Local control & live evidence UI (`start.py` / `dashboard/server.py`) |
| `documents/`, `docs/` | Empirical reports, null results, adversarial/QA audits, and static thesis page |
| `plan.md`, `memory.md`, `todos.md`, `issues.md` | Original specifications, execution checklist, and issue triage history |

## Quickstart

```powershell
# Offline verification (no API key required)
python -m unittest discover -s tests
python manifest.py --check
python benchmarks/runner.py --adapter stub --recorded benchmarks/family-a/recorded/stub_all_pass.json

# Launch the local dashboard (127.0.0.1) — automatically uses local Codex CLI if installed, or Cerebras when CEREBRAS_API_KEY is set
python start.py

# Live capability distillation & benchmarks via local Codex CLI (no API key or pip deps needed)
python codex_client.py "Reply with exactly: OK"
python distill.py --tasks benchmarks/family-w --split exposure --ids W-EXP-01,W-EXP-05,W-EXP-06 --adapter codex --artifacts artifacts/codex-distill
python benchmarks/runner.py --tasks benchmarks/family-w --only W-CMP-02 --adapter codex --strip-fences

# Optional live Cerebras smoke check (reads CEREBRAS_API_KEY from .env; costs tokens)
uv run python cerebras_client.py "Reply with exactly: OK"
```

See [documents/thesis.md](documents/thesis.md), [documents/architecture-overview.md](documents/architecture-overview.md), and [documents/roadmap.md](documents/roadmap.md) for detailed findings and open research milestones.
