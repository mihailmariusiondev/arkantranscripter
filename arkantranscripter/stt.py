"""Speech to text through the `transcribe` CLI: Cloudflare Workers AI under a spend cap, then a local engine."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from .support import setup_logging

log = setup_logging("transcribe.stt")

# The CLI chunks long audio itself and may fall back to a local engine that runs about real time.
_TIMEOUT_SECONDS = 3600


async def transcribe_audio(file_path: str | Path) -> str:
    """Transcribe one audio file; the CLI's own .md record goes to a temp dir that is deleted afterwards."""
    path = Path(file_path)
    log.info("Transcribing media: %s", path.name)
    with tempfile.TemporaryDirectory(prefix="arkantranscripter-stt-") as out_dir:
        process = await asyncio.create_subprocess_exec(
            "transcribe", str(path), "--text", "--out", out_dir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=_TIMEOUT_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()
            msg = f"transcribe timed out after {_TIMEOUT_SECONDS}s"
            raise TimeoutError(msg) from None
    if process.returncode != 0:
        msg = f"transcribe exited {process.returncode}: {stderr.decode(errors='replace')[-300:].strip()}"
        raise RuntimeError(msg)
    text = stdout.decode().strip()
    log.info("Transcription complete: %s chars", len(text))
    return text
