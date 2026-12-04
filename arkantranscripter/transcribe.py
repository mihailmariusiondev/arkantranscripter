"""Gate audio/video on Silero speech detection before handing it to the transcribe CLI."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from pysilero_vad import SileroVoiceActivityDetector

from .stt import transcribe_audio
from .support import setup_logging

log = setup_logging("transcribe.core")

# Require about half a second of speech across the 32 ms Silero chunks.
_SPEECH_PROB = 0.5
_MIN_SPEECH_CHUNKS = 16


async def _run_ffmpeg(cmd: list[str], time_limit: int, label: str) -> tuple[bytes, bytes]:
    """Run an ffmpeg/ffprobe command, returning (stdout, stderr); raise on failure/timeout."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=time_limit)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        msg = f"{label} timed out after {time_limit}s"
        raise TimeoutError(msg) from None
    if proc.returncode != 0:
        msg = f"{label} failed: {stderr.decode() if stderr else 'unknown error'}"
        raise RuntimeError(msg)
    return stdout or b"", stderr or b""


async def _is_silent(path: Path) -> bool:
    """Whisper invents text ("Thank you.") on non-speech and its no_speech_prob reads 0, so gate on VAD."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"]
    pcm, _ = await _run_ffmpeg(cmd, time_limit=300, label="vad-decode")
    return not await asyncio.to_thread(_has_speech, pcm)


def _has_speech(pcm: bytes) -> bool:
    """True once Silero VAD hears enough speech chunks; stops early on normal notes."""
    vad = SileroVoiceActivityDetector()
    size = vad.chunk_bytes()
    hits = 0
    for i in range(0, len(pcm) - size + 1, size):
        if vad(pcm[i : i + size]) >= _SPEECH_PROB:
            hits += 1
            if hits >= _MIN_SPEECH_CHUNKS:
                return True
    return False


async def transcribe_path(path: str | Path) -> str:
    """Skip sources without speech and let the CLI prepare and chunk the original."""
    source = Path(path)
    if await _is_silent(source):
        log.info("[CORE] %s is silent, skipping transcription", source.name)
        return ""
    return await transcribe_audio(source)
