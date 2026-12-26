"""15-minute autonomous realtime self-optimization campaign for GrayGoo's ray tracer.

Runs GrayGoo's ``SelfEvolver`` (powered by the local Codex CLI) continuously
for up to ``--minutes 15`` to minimize end-to-end 1280x720 per-frame latency
of ``raytracer.render_frame()`` while enforcing an immutable, anti-cheating
dual-camera visual fidelity canary (MAE <= 1.50 / 255 AND PSNR >= 40.0 dB on
BOTH the primary 1280x720 camera AND a shifted dynamic 320x180 camera).

Every promoted generation hot-reloads live in-process, saves its rendered PNG
under ``artifacts/raytracer/``, and logs full timing + PSNR/MAE telemetry to
``artifacts/raytracer/evolution_log.json``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import codex_client  # noqa: E402
import raytracer  # noqa: E402
import self_evolve  # noqa: E402

OUT_DIR = ROOT / "artifacts" / "raytracer"
LOG_PATH = OUT_DIR / "evolution_log.json"

PRIMARY_CAM = ((0.0, 1.35, -4.8), (0.0, 0.85, 0.0), 45.0, 1280, 720)
SHIFTED_CAM = ((0.95, 1.65, -4.4), (0.0, 0.85, 0.0), 45.0, 320, 180)
DYNAMIC_CAMS = (
    ((0.0, 1.35, -4.8), (0.0, 0.85, 0.0), 45.0),
    ((0.35, 1.40, -4.75), (0.0, 0.85, 0.0), 45.0),
    ((-0.35, 1.45, -4.70), (0.0, 0.85, 0.0), 45.0),
    ((0.60, 1.55, -4.60), (0.0, 0.85, 0.0), 45.0),
    ((-0.60, 1.30, -4.65), (0.0, 0.85, 0.0), 45.0),
)

MAX_MAE = 1.50
MIN_PSNR = 40.0


def save_rgb_png(buf, width: int, height: int, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.frombytes("RGB", (width, height), bytes(buf))
    img.save(path)


def image_metrics(ref_bytes: bytes, cand_buf) -> tuple[float, float, int]:
    """Return ``(mae, psnr_db, max_abs_diff)`` between two RGB24 byte buffers."""
    cand = memoryview(cand_buf)
    ref = memoryview(ref_bytes)
    n = len(ref)
    if len(cand) != n:
        return 255.0, 0.0, 255
    # Fast pure-Python / PIL histogram-assisted or chunked comparison:
    # PIL ImageChops.difference computes exact per-channel abs diff in C in ~2ms!
    from PIL import ImageChops
    im_ref = Image.frombytes("RGB", (n // 3, 1), ref_bytes)
    im_cand = Image.frombytes("RGB", (n // 3, 1), bytes(cand))
    diff = ImageChops.difference(im_ref, im_cand)
    hist = diff.histogram()  # 768 bins: 256 R + 256 G + 256 B
    abs_sum = 0
    sq_sum = 0
    max_d = 0
    for ch in range(3):
        base = ch * 256
        for val in range(1, 256):
            cnt = hist[base + val]
            if cnt:
                abs_sum += val * cnt
                sq_sum += val * val * cnt
                if val > max_d:
                    max_d = val
    mae = abs_sum / float(n)
    if sq_sum == 0:
        return 0.0, 99.9, 0
    mse = sq_sum / float(n)
    psnr = 10.0 * math.log10((255.0 * 255.0) / mse)
    return round(mae, 4), round(psnr, 2), max_d


def measure_latency_ms(mod, quick: bool = False) -> dict:
    """Measure true end-to-end dynamic 1280x720 per-frame latency (ms)."""
    # 1 warmup call (lets JIT / GPU context / DLL initialize once)
    t_warm0 = time.perf_counter()
    first = mod.render_frame(*PRIMARY_CAM)
    first_ms = (time.perf_counter() - t_warm0) * 1000.0
    if len(first) != 1280 * 720 * 3:
        raise RuntimeError(f"bad frame length: {len(first)}")

    if quick or first_ms > 2000.0:
        # Baseline pure Python takes multiple seconds per frame; 1 extra dynamic frame
        t0 = time.perf_counter()
        _ = mod.render_frame(*DYNAMIC_CAMS[1], 1280, 720)
        ms = (time.perf_counter() - t0) * 1000.0
        samples = [ms]
    else:
        # Second warmup for steady-state GPU/CPU clocks
        _ = mod.render_frame(*DYNAMIC_CAMS[0], 1280, 720)
        if first_ms > 200.0:
            n_runs = 3
        elif first_ms > 25.0:
            n_runs = 8
        elif first_ms > 3.0:
            n_runs = 20
        else:
            n_runs = 50
        samples = []
        for i in range(n_runs):
            cam_pos, look_at, fov = DYNAMIC_CAMS[i % len(DYNAMIC_CAMS)]
            t0 = time.perf_counter()
            buf = mod.render_frame(cam_pos, look_at, fov, 1280, 720)
            dt = (time.perf_counter() - t0) * 1000.0
            if len(buf) != 1280 * 720 * 3:
                raise RuntimeError("bad frame length during timing")
            samples.append(dt)

    med = statistics.median(samples)
    mn = min(samples)
    return {
        "score": 1.0,
        "latency_ms": round(med, 4),
        "min_ms": round(mn, 4),
        "fps": round(1000.0 / med, 2) if med > 0 else 0.0,
        "samples": len(samples),
        "first_call_ms": round(first_ms, 2),
    }


HOST_ENVIRONMENT_BRIEF = """\
HOST MACHINE HARDWARE & TOOLCHAINS AVAILABLE RIGHT NOW:
- GPU: NVIDIA RTX Spark N1X (6,144-core Blackwell RTX GPU, CUDA Driver API `nvcuda.dll` loaded cleanly with 1 device!)
- CUDA 13.5 NVRTC ARM64 DLL: `C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v13.5\\bin\\arm64\\nvrtc64_130_0.dll` (and `nvrtc-builtins64_135.dll` in the same directory) — you can JIT-compile CUDA C++ kernels directly to PTX/CUBIN from pure Python `ctypes` OR compile a native ARM64 C++/CUDA host DLL using MSVC/Clang + CUDA!
- CUDA 13.5 headers/libs: `C:\\Program Files\\NVIDIA GPU Computing Toolkit\\CUDA\\v13.5\\include` and `lib\\arm64` (or `lib\\x64`).
- Native ARM64 C++ compilers:
  * LLVM Clang++: `C:\\Program Files\\LLVM\\bin\\clang++.exe` (supports `-O3 -fopenmp` / C++17 std::thread / NEON SIMD)
  * MSVC ARM64: `C:\\Program Files (x86)\\Microsoft Visual Studio\\2022\\BuildTools\\VC\\Tools\\MSVC\\14.44.35207\\bin\\Hostarm64\\arm64\\cl.exe`
- CPU: 20-core NVIDIA RTX Spark N1X ARM64 CPU
- Go ARM64: `go.exe`
- SBCL 2.6.11 ARM64: `C:\\Users\\mreca\\AppData\\Local\\sbcl-local\\sbcl-2.6.9\\PFiles\\Steel Bank Common Lisp\\sbcl.exe`
- Python: 3.13 ARM64 with stdlib (`ctypes`, `multiprocessing`, `mmap`, `array`) + `PIL` 13.0.0.
- IMPORTANT RULES:
  * Keep ALL changes inside `raytracer.py` (you may compile and cache helper `.dll`/`.ptx`/`.cubin` artifacts inside `artifacts/raytracer/cache/` at import/init time, using content-hashed filenames so hot-reloads pick up every code change!).
  * `render_frame(cam_pos=..., look_at=..., fov_deg=45.0, width=1280, height=720)` MUST return a contiguous `bytes`, `bytearray`, or `memoryview` of exact length `width * height * 3` dynamically ray-traced for ANY `cam_pos`, `look_at`, `fov_deg`, `width`, `height`!
  * NEVER cache or precompute frames by camera pose: the canary tests both the primary 1280x720 camera AND a shifted dynamic 320x180 camera, and timed frames move the camera on every call!
  * Visual fidelity gate: MAE <= 1.50 / 255 AND PSNR >= 40.0 dB vs the exact baseline scene!
  * Minimize true end-to-end wall-clock `render_frame()` latency (including any host readback & Python call overhead — e.g., persistent CUDA context, persistent pinned host buffer via `cuMemHostAlloc` / zero-copy mapped host memory `CU_MEMHOSTALLOC_DEVICEMAP` on Blackwell unified memory!, returning a `memoryview` directly over the pinned/mapped buffer without copying `bytes(...)`, a tiny C/C++ ARM64 wrapper DLL calling CUDA driver directly to cut Python ctypes overhead, `__fsqrt_rn`, `__powf` or 4096-entry sRGB LUT in `__constant__` memory, fused ray-sphere intersection, unrolled loops, optimal 2D thread block size, coalesced 32-bit/128-bit stores!).
"""

STRATEGY_HINTS = [
    "Jump straight to a huge native speedup: compile a native ARM64 C++ multithreaded DLL (using clang++ with -O3 -ffast-math -mcpu=native and std::thread across all 20 ARM64 cores) OR directly launch a CUDA kernel on the 6,144-core Blackwell RTX GPU via nvcuda.dll + nvrtc64_130_0.dll! Remember to cache compiled binaries in artifacts/raytracer/cache/ by source hash.",
    "Move ray tracing onto the 6,144-core NVIDIA Blackwell RTX GPU using `nvcuda.dll` + NVRTC (`nvrtc64_130_0.dll`) with persistent CUDA context, pre-allocated device/pinned-host buffers (`cuMemHostAlloc`), and returning a zero-copy `memoryview` over the pinned host buffer so end-to-end latency drops into the low-millisecond or sub-millisecond range!",
    "Eliminate Python ctypes overhead and PCIe/host-copy overhead: use a tiny native ARM64 C/C++ wrapper DLL (compiled with clang++ or cl.exe) that invokes `cuLaunchKernel` + `cuStreamSynchronize` in C (single ctypes call per frame), AND use zero-copy mapped unified/pinned memory (`CU_MEMHOSTALLOC_DEVICEMAP` / `cuMemHostGetDevicePointer_v2`) so the GPU writes RGB24 directly into host-visible memory with ZERO `cuMemcpyDtoH` copy!",
    "Micro-optimize the Blackwell CUDA kernel itself: precompute sphere constants & light vectors in `__constant__` memory or registers, use `float` with `--use_fast_math`, precompute a 4096-entry sRGB gamma lookup table (or fast polynomial approximation keeping MAE <= 1.5 / PSNR >= 40 dB!), fully unroll the 8-sphere loop (`#pragma unroll`) and 4-bounce reflection loop (`#pragma unroll`), eliminate recursion (iterative weight-accumulating ray loop!), and tune block dimensions (e.g., 16x16 or 32x4 or 16x8) for maximum Blackwell occupancy!",
    "Optimize global memory writes and launch latency on Blackwell: coalesce RGB24 writes using 4-pixel (12-byte = three `uint32_t`) vectorized stores per thread (so each thread renders 4 horizontal pixels and issues three aligned 32-bit stores instead of 12 byte stores!), precompute camera ray basis & step vectors on CPU, and use CUDA Graph (`cuGraphLaunch`) or spin-wait sync (`CU_CTX_SCHED_SPIN`) to slash GPU-to-CPU synchronization latency below 0.2 ms!",
    "Push even further: profile where every remaining microsecond goes (kernel execution vs `cuLaunchKernel` vs `cuStreamSynchronize` vs Python wrapper overhead). Try `CU_CTX_SCHED_SPIN` context flag, `cuMemHostAlloc` with `CU_MEMHOSTALLOC_DEVICEMAP | CU_MEMHOSTALLOC_WRITECOMBINED` (or test non-writecombined vs `cuMemcpyDtoHAsync` — measure which is faster on Spark N1X unified memory!), pack `uchar4`/3x`uint32` stores, use `rsqrtf` + FMA (`fmaf`), early-out shadow rays, and keep `render_frame` Python wrapper minimal (direct ctypes function call returning pre-allocated `memoryview`)!",
    "Explore advanced kernel-level Blackwell micro-optimizations: try 1D/2D Morton/tile ordering for reflection ray coherence, test different pixels-per-thread (1, 2, 4) and block sizes (32x4, 16x8, 32x8, 64x2), compile NVRTC with `--gpu-architecture=compute_120` (or auto-detected compute capability via `cuDeviceGetAttribute`) + `-use_fast_math`, avoid branch divergence in floor/sphere shading, and ensure `render_frame` handles arbitrary `(width, height)` cleanly!",
    "Analyze the exact current `raytracer.py` bottleneck and try a bold, novel optimization not yet attempted in prior rounds — e.g. persistent C-side camera-param struct, pre-bound `memoryview` sliced for `(width, height)`, fast analytical `powf(x, 1/2.2)` via `exp2f(log2f(x) * 0.45454545f)` or texture/LUT, shared-memory or register-cached sphere array, or testing whether `cuMemcpyDtoH` vs unified zero-copy vs `CU_CTX_SCHED_SPIN` shaves off the last microseconds!",
]


def _make_codex_fullfile_generator():
    """Use Codex CLI with slightly longer timeout and allow full-file or edit patches."""
    def gen(system, user):
        return codex_client.generate(
            user, system=system, reasoning_effort="medium", timeout=150.0
        )
    return gen


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=15.0)
    parser.add_argument("--max-iters", type=int, default=30)
    args = parser.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.minutes * 60.0
    campaign_t0 = time.monotonic()

    print(f"=== GRAYGOO {args.minutes:.1f}-MINUTE REALTIME RAY TRACER SELF-OPTIMIZATION ===", flush=True)
    print("Step 1: Rendering immutable baseline ground-truth frames (1280x720 + shifted 320x180)...", flush=True)
    t_ref0 = time.perf_counter()
    ref_primary = bytes(raytracer.render_frame(*PRIMARY_CAM))
    ref_primary_ms = (time.perf_counter() - t_ref0) * 1000.0
    ref_shifted = bytes(raytracer.render_frame(*SHIFTED_CAM))
    save_rgb_png(ref_primary, 1280, 720, OUT_DIR / "frame_00_baseline.png")
    save_rgb_png(ref_shifted, 320, 180, OUT_DIR / "frame_00_shifted_ref.png")
    primary_hash = hashlib.sha256(ref_primary).hexdigest()[:16]
    shifted_hash = hashlib.sha256(ref_shifted).hexdigest()[:16]
    print(f"Baseline 1280x720 rendered in {ref_primary_ms:.1f} ms (sha={primary_hash}, shifted={shifted_hash})", flush=True)

    # Measure baseline timing
    baseline_bench = {
        "score": 1.0,
        "latency_ms": round(ref_primary_ms, 2),
        "min_ms": round(ref_primary_ms, 2),
        "fps": round(1000.0 / ref_primary_ms, 3),
        "samples": 1,
        "first_call_ms": round(ref_primary_ms, 2),
    }
    champion_bench = dict(baseline_bench)
    champion_ms = baseline_bench["latency_ms"]
    best_round = 0
    history = [{
        "round": 0,
        "elapsed_s": 0.0,
        "status": "baseline",
        "latency_ms": champion_ms,
        "min_ms": baseline_bench["min_ms"],
        "fps": baseline_bench["fps"],
        "mae_primary": 0.0,
        "psnr_primary": 99.9,
        "mae_shifted": 0.0,
        "psnr_shifted": 99.9,
        "speedup_vs_baseline": 1.0,
        "rationale": "Pure Python baseline (8 spheres, reflective checkerboard, 2 shadow lights, depth-4 reflections, 1280x720)",
        "image": str(OUT_DIR / "frame_00_baseline.png"),
    }]

    def save_log():
        LOG_PATH.write_text(json.dumps({
            "budget_minutes": args.minutes,
            "baseline_ms": baseline_bench["latency_ms"],
            "champion_ms": champion_ms,
            "best_round": best_round,
            "total_speedup": round(baseline_bench["latency_ms"] / champion_ms, 2) if champion_ms > 0 else 0.0,
            "rounds": history,
        }, indent=2) + "\n", encoding="utf-8")

    save_log()

    last_canary_metrics = {}

    def canary_fn():
        # Crash-proof preflight in a disposable child process so a buggy ctypes/CUDA
        # candidate can never segfault or wedge the 15-minute orchestrator.
        import subprocess as _sp
        pre = _sp.run(
            [sys.executable, "-c",
             "import raytracer; b = raytracer.render_frame(width=64, height=36); "
             "assert len(b) == 64 * 36 * 3"],
            cwd=str(ROOT), stdout=_sp.PIPE, stderr=_sp.PIPE, timeout=60,
        )
        if pre.returncode != 0:
            err = (pre.stderr or pre.stdout or b"").decode("utf-8", errors="replace")[-300:]
            return False, f"preflight subprocess crashed/failed (rc={pre.returncode}): {err.strip()}"
        # Primary 1280x720 fidelity check
        cand_primary = raytracer.render_frame(*PRIMARY_CAM)
        mae1, psnr1, max1 = image_metrics(ref_primary, cand_primary)
        # Dynamic shifted 320x180 anti-caching check
        cand_shifted = raytracer.render_frame(*SHIFTED_CAM)
        mae2, psnr2, max2 = image_metrics(ref_shifted, cand_shifted)
        # Verify moving camera actually changes output bytes
        cand_move = raytracer.render_frame(*DYNAMIC_CAMS[1], 320, 180)
        if bytes(cand_move) == bytes(cand_shifted):
            return False, "anti-cheat failed: different cameras produced identical pixels"
        last_canary_metrics.clear()
        last_canary_metrics.update({
            "mae_primary": mae1, "psnr_primary": psnr1, "max_primary": max1,
            "mae_shifted": mae2, "psnr_shifted": psnr2, "max_shifted": max2,
            "frame_primary": bytes(cand_primary),
        })
        if mae1 > MAX_MAE or psnr1 < MIN_PSNR:
            return False, f"primary 720p fidelity failed: MAE={mae1} (max {MAX_MAE}), PSNR={psnr1} dB (min {MIN_PSNR})"
        if mae2 > MAX_MAE or psnr2 < MIN_PSNR:
            return False, f"shifted dynamic camera fidelity failed: MAE={mae2} (max {MAX_MAE}), PSNR={psnr2} dB (min {MIN_PSNR})"
        return True, f"primary MAE={mae1} PSNR={psnr1}dB; shifted MAE={mae2} PSNR={psnr2}dB"

    def benchmark_fn():
        return measure_latency_ms(raytracer)

    evolver = self_evolve.SelfEvolver(
        repo_root=ROOT,
        tier=self_evolve.TIER_META,
        generate_fn=_make_codex_fullfile_generator(),
        history_path=OUT_DIR / "self_evolve_raw.jsonl",
    )

    attempt_notes = []
    round_num = 0
    while time.monotonic() < deadline and round_num < args.max_iters:
        remaining_s = deadline - time.monotonic()
        if remaining_s < 25.0:
            print(f"Stopping with {remaining_s:.1f}s left (below minimum round budget).", flush=True)
            break
        round_num += 1
        hint = STRATEGY_HINTS[min(len(STRATEGY_HINTS) - 1, round_num - 1)]
        recent_summary = "\n".join(attempt_notes[-6:]) if attempt_notes else "(none yet)"
        goal = (
            f"ROUND {round_num} — Minimize true end-to-end 1280x720 per-frame latency of "
            f"`raytracer.render_frame()` (current champion: {champion_ms:.4f} ms/frame = "
            f"{1000.0 / champion_ms:.1f} FPS; baseline was {baseline_bench['latency_ms']:.1f} ms).\n\n"
            f"SUGGESTED DIRECTION FOR THIS ROUND:\n{hint}\n\n"
            f"RECENT EVOLUTION HISTORY:\n{recent_summary}\n\n"
            f"{HOST_ENVIRONMENT_BRIEF}\n"
            f"NOTE: You may replace the entire contents of `raytracer.py` in one edit using "
            f'`"replace_all": true` (recommended for major architecture jumps) or use a targeted '
            f'`"old"`/`"new"` edit. Make sure any compiled DLL/PTX is cached in '
            f"`artifacts/raytracer/cache/` keyed by a SHA-256 hash of its source code so hot-reloading "
            f"never loads stale binaries!"
        )
        elapsed_s = round(time.monotonic() - campaign_t0, 1)
        print(f"\n--- Round {round_num} (elapsed {elapsed_s:.1f}s / {args.minutes*60:.0f}s, champion={champion_ms:.4f} ms) ---", flush=True)
        res = evolver.evolve(
            goal,
            ["raytracer.py"],
            benchmark_fn=benchmark_fn,
            canary_fn=canary_fn,
            baseline_override=champion_bench,
            skip_baseline_canary=True,
            require_improvement=True,
            max_rounds=1,
        )
        now_elapsed = round(time.monotonic() - campaign_t0, 1)
        if res["ok"]:
            after = res["after"]
            new_ms = after["latency_ms"]
            speedup = round(baseline_bench["latency_ms"] / new_ms, 2) if new_ms > 0 else 0.0
            gain_vs_prev = round(champion_ms / new_ms, 2) if new_ms > 0 else 0.0
            champion_ms = new_ms
            champion_bench = dict(after)
            best_round = round_num
            img_path = OUT_DIR / f"frame_{round_num:02d}_{new_ms:.3f}ms.png"
            if "frame_primary" in last_canary_metrics:
                save_rgb_png(last_canary_metrics["frame_primary"], 1280, 720, img_path)
            rec = {
                "round": round_num,
                "elapsed_s": now_elapsed,
                "status": "promoted",
                "latency_ms": new_ms,
                "min_ms": after.get("min_ms", new_ms),
                "fps": after.get("fps", 0.0),
                "samples": after.get("samples", 1),
                "mae_primary": last_canary_metrics.get("mae_primary"),
                "psnr_primary": last_canary_metrics.get("psnr_primary"),
                "mae_shifted": last_canary_metrics.get("mae_shifted"),
                "psnr_shifted": last_canary_metrics.get("psnr_shifted"),
                "speedup_vs_baseline": speedup,
                "gain_vs_prev": gain_vs_prev,
                "rationale": res.get("rationale", ""),
                "image": str(img_path),
            }
            history.append(rec)
            note = (f"Round {round_num} PROMOTED: {new_ms:.4f} ms ({after.get('fps')} FPS, "
                    f"{speedup}x vs baseline, MAE={rec['mae_primary']}, PSNR={rec['psnr_primary']}dB) "
                    f"— {rec['rationale'][:160]}")
            attempt_notes.append(note)
            print("  " + note, flush=True)
        else:
            reason = str(res.get("reason") or "unknown")[:350]
            rec = {
                "round": round_num,
                "elapsed_s": now_elapsed,
                "status": "rolled_back",
                "latency_ms": champion_ms,
                "reason": reason,
                "rationale": (res.get("attempts") or [{}])[-1].get("rationale", ""),
            }
            history.append(rec)
            note = f"Round {round_num} ROLLED BACK: {reason[:220]}"
            attempt_notes.append(note)
            print("  " + note, flush=True)
        save_log()

    total_s = round(time.monotonic() - campaign_t0, 1)
    # Save canonical final frame
    final_frame = raytracer.render_frame(*PRIMARY_CAM)
    final_mae, final_psnr, final_max = image_metrics(ref_primary, final_frame)
    final_png = OUT_DIR / "frame_final_champion.png"
    save_rgb_png(final_frame, 1280, 720, final_png)
    print(f"\n=== CAMPAIGN COMPLETE ({total_s}s, {round_num} rounds) ===", flush=True)
    print(f"Baseline: {baseline_bench['latency_ms']:.2f} ms ({baseline_bench['fps']:.3f} FPS)", flush=True)
    print(f"Champion: {champion_ms:.4f} ms ({1000.0/champion_ms:.1f} FPS) — "
          f"{baseline_bench['latency_ms']/champion_ms:.1f}x speedup!", flush=True)
    print(f"Final 720p fidelity: MAE={final_mae}/255, PSNR={final_psnr} dB, max_diff={final_max}", flush=True)
    print(f"Final PNG: {final_png}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
