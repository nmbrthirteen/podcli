"""Hardened subprocess helpers.

Wraps subprocess.run() with mandatory timeouts, structured logging, and a
typed error surface so hot paths (ffmpeg/ffprobe/whisper/etc.) can't hang
the server or swallow failures silently.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from typing import Sequence

log = logging.getLogger("podcli.proc")

_TOOL_ENV = {"ffmpeg": "PODCLI_FFMPEG", "ffprobe": "PODCLI_FFPROBE"}


def _resolve_tool(cmd: Sequence[str]) -> list[str]:
    if not cmd:
        return list(cmd)
    override = os.environ.get(_TOOL_ENV.get(cmd[0], ""))
    if override and os.path.exists(override):
        return [override, *cmd[1:]]
    return list(cmd)


# Flag blocks run() swaps out and retries once when a command using them fails.
# services.encoder registers each h264_nvenc block it hands out against the
# libx264 block it replaced, so a GPU encode that fails (no driver, too many
# NVENC sessions, unsupported size) reruns on the CPU instead of failing the job.
_FLAG_FALLBACKS: dict[tuple[str, ...], tuple[str, ...]] = {}


def register_flag_fallback(primary: Sequence[str], fallback: Sequence[str]) -> None:
    # Last registration wins: delivery flags are re-registered per call so the
    # retry follows the PODCLI_QUALITY in force at that moment.
    _FLAG_FALLBACKS[tuple(primary)] = tuple(fallback)


def has_flag_fallback(cmd: Sequence[str]) -> bool:
    """True when run() already retries this command with fallback flags."""
    return _fallback_cmd(cmd) is not None


def _fallback_cmd(cmd: Sequence[str]) -> list[str] | None:
    for primary, fallback in _FLAG_FALLBACKS.items():
        n = len(primary)
        for i in range(len(cmd) - n + 1):
            if tuple(cmd[i:i + n]) == primary:
                return [*cmd[:i], *fallback, *cmd[i + n:]]
    return None


class ProcError(RuntimeError):
    """Raised when a wrapped subprocess fails or times out."""

    def __init__(self, cmd: Sequence[str], returncode: int, stderr: str, duration: float):
        self.cmd = list(cmd)
        self.returncode = returncode
        self.stderr = stderr
        self.duration = duration
        tool = cmd[0] if cmd else "?"
        super().__init__(
            f"{tool} failed (rc={returncode}, {duration:.2f}s): {stderr.strip()[:400]}"
        )


def run(
    cmd: Sequence[str],
    *,
    timeout: float,
    check: bool = True,
    input_text: str | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command with a mandatory timeout and structured logging.

    - Captures stdout/stderr as text.
    - Logs start, duration, and failure with the tool name + return code.
    - Raises ProcError on non-zero exit (when check=True) or timeout.
    """
    if not cmd:
        raise ValueError("proc.run: cmd must be non-empty")
    cmd = _resolve_tool(cmd)
    tool = cmd[0]
    t0 = time.monotonic()
    log.debug("proc.start tool=%s argc=%d timeout=%.0fs", tool, len(cmd), timeout)
    try:
        result = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - t0
        stderr = (exc.stderr or b"").decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        log.error("proc.timeout tool=%s duration=%.2fs", tool, duration)
        raise ProcError(cmd, -1, f"timeout after {timeout:.0f}s: {stderr}", duration) from exc

    duration = time.monotonic() - t0
    if result.returncode != 0:
        alt = _fallback_cmd(cmd)
        if alt is not None:
            log.warning("proc.fallback tool=%s rc=%d: retrying with fallback encoder flags", tool, result.returncode)
            return run(alt, timeout=timeout, check=check, input_text=input_text, cwd=cwd)
        if check:
            log.warning(
                "proc.fail tool=%s rc=%d duration=%.2fs stderr=%s",
                tool,
                result.returncode,
                duration,
                (result.stderr or "")[-400:].strip(),
            )
            raise ProcError(cmd, result.returncode, result.stderr or "", duration)
        log.debug(
            "proc.nonzero tool=%s rc=%d duration=%.2fs stderr=%s",
            tool,
            result.returncode,
            duration,
            (result.stderr or "")[-400:].strip(),
        )
    else:
        log.debug("proc.ok tool=%s duration=%.2fs", tool, duration)
    return result
