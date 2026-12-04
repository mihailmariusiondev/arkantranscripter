"""Transcription pipeline and Telegram delivery for arkantranscripter.

Audio/video handling lives in the local transcription owner (transcribe.py, stt.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import html
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any

from telegram.constants import ReactionEmoji
from telegram.error import TelegramError

from .config import (
    CHUNK_SIZE,
    GROUP_CHAT_TYPES,
)
from .support import (
    format_forward_origin,
    get_file_size,
    setup_logging,
    split_message,
    telegram_retry,
)
from .transcribe import transcribe_path
from .update_runtime import queue_send_message

if TYPE_CHECKING:
    from telegram import Message
    from telegram.ext import CallbackContext

log = setup_logging("arkantranscripter.transcription")
_AUDIO_CONTENT_TYPE = "audio"


async def react(message: Message, emoji: str) -> None:
    """Best-effort progress reaction; some groups disallow reactions, so failures are ignored."""
    with contextlib.suppress(TelegramError):
        await message.set_reaction(emoji)


async def cleanup_temp_files(*paths: str | None) -> None:
    """Remove temporary files, suppressing errors."""
    for path in paths:
        if path:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(Path(path).unlink)


async def send_transcription_chunks(
    chunks: list[str], original_message: Message, parse_mode: str | None = None
) -> None:
    """Persist deterministic transcription chunks for the dispatcher."""
    for chunk in chunks:
        queue_send_message(
            chat_id=original_message.chat_id,
            text=chunk,
            reply_to_message_id=original_message.message_id,
            parse_mode=parse_mode,
        )


async def process_media(message: Message, transcription: str, content_type: str) -> None:
    """Header-tag, chunk, and deliver a finished transcription."""
    user_id = message.from_user.id if message.from_user else 0
    is_group = message.chat.type in GROUP_CHAT_TYPES

    try:
        log.info("Processing %s for user %s, group=%s", content_type, user_id, is_group)

        use_html, transcription = _add_sender_header(transcription, message, is_group=is_group)

        chunks = split_message(transcription, max_length=CHUNK_SIZE)
        parse_mode = "HTML" if use_html else None

        log.info("Split transcription into %s chunks", len(chunks))
        await send_transcription_chunks(chunks, message, parse_mode)

    except (TelegramError, ValueError, TypeError, KeyError):
        log.exception("Error processing media")
        if not is_group:
            _queue_reply(message, "Error procesando transcripcion.")


def _add_sender_header(
    transcription: str, original_message: Message, *, is_group: bool
) -> tuple[bool, str]:
    use_html = False
    forward_sender = (
        format_forward_origin(original_message.forward_origin)
        if original_message.forward_origin
        else None
    )
    if forward_sender:
        transcription = (
            f"<b>Audio de {html.escape(forward_sender)}</b>\n\n{html.escape(transcription)}"
        )
        use_html = True
        log.info("Added forward sender header: %s", forward_sender)
    elif is_group and original_message.from_user:
        user = original_message.from_user
        user_tag = f"@{user.username}" if user.username else user.first_name
        transcription = f"<b>De {html.escape(user_tag)}</b>\n\n{html.escape(transcription)}"
        use_html = True
        log.info("Added user header for group: %s", user_tag)
    return use_html, transcription


async def transcribe_media_pipeline(
    message: Message,
    context: CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]],
    file_id: str,
    content_type: str,
) -> None:
    """Download the media, transcribe via the shared core, and deliver."""
    is_group = message.chat.type in GROUP_CHAT_TYPES
    await react(message, ReactionEmoji.WRITING_HAND)

    temp_paths: list[str] = []
    try:
        # The CLI selects media inputs by extension, then ffmpeg probes the actual container.
        suffix = ".ogg" if content_type == _AUDIO_CONTENT_TYPE else ".mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tf:
            dl_path = tf.name
            temp_paths.append(dl_path)

        async def fetch() -> None:
            file = await context.bot.get_file(file_id)
            await file.download_to_drive(custom_path=dl_path)

        await telegram_retry(fetch, "Telegram file fetch")
        log.info("Downloaded: %s", get_file_size(dl_path))

        transcription = await transcribe_path(dl_path)
        log.info("Transcribed: %s chars", len(transcription))

        if not any(ch.isalnum() for ch in transcription):  # "" or noise read as "."
            await react(message, ReactionEmoji.SHRUG)
            if not is_group:
                _queue_reply(message, "🔇 No se oye voz en el audio.")
            return
        await process_media(message, transcription, content_type)
        await react(message, ReactionEmoji.OK_HAND_SIGN)

    except (TelegramError, OSError, RuntimeError):  # RuntimeError: the transcribe CLI failed
        log.exception("Error processing %s", content_type)
        await react(message, ReactionEmoji.THUMBS_DOWN)
        if not is_group:
            _queue_reply(message, f"Error procesando {content_type}.")

    finally:
        await cleanup_temp_files(*temp_paths)


def _queue_reply(message: Message, text: str) -> None:
    queue_send_message(
        chat_id=message.chat_id,
        text=text,
        reply_to_message_id=message.message_id,
    )
