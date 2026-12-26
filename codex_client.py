"""Local Codex CLI inference client (pure stdlib, zero API-key setup).

Drop-in inference backend returning the same dict schema as
:func:`cerebras_client.generate`, backed by ``codex exec --ephemeral
--sandbox read-only --json``. Auto-discovers ``codex`` from:

1. ``GRAYGOO_CODEX`` environment variable (explicit executable path)
2. ``codex`` on ``PATH``
3. T3 Code's managed binary under ``~/.t3/tools/codex/*/bin/codex[.exe]``

Usage::

    python codex_client.py "Reply with exactly: OK"
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_MODEL = os.environ.get("GRAYGOO_CODEX_MODEL") or ""
_EFFORT_MAP = {
    None: "low",
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
}

_BACKEND_PREAMBLE = (
    "You are acting as a direct text-completion model inside an automated "
    "evaluation harness. Do NOT invoke tools, do NOT run shell commands, "
    "do NOT read or modify files, and do NOT wrap your answer in extra "
    "commentary. Follow the system instructions and user input literally."
)


def resolve_codex(exe: str | None = None) -> str | None:
    """Return path to a usable ``codex`` CLI binary, or None if absent."""
    if exe:
        return exe if os.path.exists(exe) else None
    env_exe = os.environ.get("GRAYGOO_CODEX")
    if env_exe and os.path.exists(env_exe):
        return env_exe
    found = shutil.which("codex")
    if found:
        return found
    tools_root = Path.home() / ".t3" / "tools" / "codex"
    if tools_root.is_dir():
        name = "codex.exe" if os.name == "nt" else "codex"
        candidates = sorted(tools_root.glob(f"*/bin/{name}"), reverse=True)
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def available(exe: str | None = None) -> tuple[bool, str]:
    """Return ``(True, exe_path)`` when the local Codex CLI is reachable."""
    path = resolve_codex(exe)
    if not path:
        return False, "codex CLI not found (set GRAYGOO_CODEX or install codex)"
    return True, path


def _build_prompt(prompt: str, system: str | None) -> str:
    parts = [_BACKEND_PREAMBLE]
    if system:
        parts.append(f"<system_instructions>\n{system}\n</system_instructions>")
    parts.append(f"<user_input>\n{prompt}\n</user_input>")
    return "\n\n".join(parts) + "\n"


def _parse_jsonl(stdout: str) -> dict:
    """Extract thread_id, agent_message text, and token usage from JSONL."""
    thread_id = None
    last_text = None
    input_tokens = None
    output_tokens = None
    reasoning_tokens = None
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "thread.started":
            thread_id = ev.get("thread_id") or thread_id
        elif etype == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last_text = item["text"]
        elif etype == "turn.completed":
            usage = ev.get("usage") or {}
            if isinstance(usage.get("input_tokens"), int):
                input_tokens = usage["input_tokens"]
            if isinstance(usage.get("output_tokens"), int):
                output_tokens = usage["output_tokens"]
            if isinstance(usage.get("reasoning_output_tokens"), int):
                reasoning_tokens = usage["reasoning_output_tokens"]
    return {
        "request_id": thread_id,
        "text": last_text,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
    }


def generate(
    prompt: str,
    *,
    model: str | None = None,
    system: str | None = None,
    max_tokens: int = 1000,
    temperature: float = 0.2,
    reasoning_effort: str | None = None,
    timeout: float = 120.0,
    max_retries: int | None = None,
    images: list | None = None,
    codex_exe: str | None = None,
) -> dict:
    """Run one non-interactive completion via the local Codex CLI.

    Returns the same dict schema as :func:`cerebras_client.generate`.
    """
    _ = (max_tokens, temperature, max_retries)
    exe = resolve_codex(codex_exe)
    if not exe:
        raise RuntimeError(
            "Codex CLI not found: set GRAYGOO_CODEX or ensure codex is installed"
        )
    chosen_model = model or DEFAULT_MODEL or None
    effort = _EFFORT_MAP.get(reasoning_effort, "low")
    combined = _build_prompt(prompt, system)

    with tempfile.TemporaryDirectory(prefix="goo-codex-") as tmp:
        out_path = os.path.join(tmp, "last_message.txt")
        cmd = [
            exe, "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox", "read-only",
            "--skip-git-repo-check",
            "--no-read-memories",
            "--no-subagents",
            "--web-search", "disabled",
            "--color", "never",
            "--effort", effort,
            "--json",
            "-o", out_path,
        ]
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if images:
            for idx, item in enumerate(images):
                if isinstance(item, (bytes, bytearray)):
                    ext = "jpg" if bytes(item[:3]) == bytes([255, 216, 255]) else "png"
                    img_path = os.path.join(tmp, f"img_{idx}.{ext}")
                    with open(img_path, "wb") as handle:
                        handle.write(item)
                    cmd.extend(["-i", img_path])
                else:
                    cmd.extend(["-i", os.fspath(item)])
        cmd.append("-")

        start = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                input=combined.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                cwd=tmp,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"codex exec timed out after {timeout}s"
            ) from exc
        latency_ms = (time.monotonic() - start) * 1000.0

        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        parsed = _parse_jsonl(stdout)
        text = None
        if os.path.exists(out_path):
            try:
                text = Path(out_path).read_text(encoding="utf-8")
            except OSError:
                text = None
        if not text:
            text = parsed["text"] or ""

        if proc.returncode != 0 and not text.strip():
            raise RuntimeError(
                f"codex exec failed (exit {proc.returncode}): "
                f"{(stderr or stdout)[-400:]}"
            )

    return {
        "reasoning_tokens": parsed["reasoning_tokens"],
        "reasoning": None,
        "image_tokens": None,
        "text": text,
        "finish_reason": "stop" if text.strip() else "empty",
        "model": chosen_model or "codex-cli",
        "latency_ms": round(latency_ms, 1),
        "input_tokens": parsed["input_tokens"],
        "output_tokens": parsed["output_tokens"],
        "request_id": parsed["request_id"],
        "cost_usd": 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    prompt = " ".join(args) if args else "Reply with exactly: OK"
    res = generate(prompt)
    print(res["text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
