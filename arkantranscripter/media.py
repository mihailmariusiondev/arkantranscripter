"""Media handlers: Telegram audio/video/video-note files."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .config import GROUP_CHAT_TYPES, MAX_FILE_SIZE
from .support import setup_logging
from .transcription import transcribe_media_pipeline
from .update_runtime import queue_send_message

if TYPE_CHECKING:
    from collections.abc import Callable

    from telegram import Message
    from telegram.ext import CallbackContext

log = setup_logging("arkantranscripter.media")


def is_audio_document(message: Message | None) -> bool:
    """True if the message carries a document with an audio/* mime type."""
    if message is None:
        return False
    return bool(
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("audio/")
    )


def is_video_document(message: Message | None) -> bool:
    """True if the message carries a (non-animation) document with a video/* mime type."""
    if message is None:
        return False
    return bool(
        message.document
        and message.document.mime_type
        and message.document.mime_type.startswith("video/")
        and not message.animation
    )


def _detect_audio_source(message: Message) -> tuple[str, int, str] | None:
    """Detect audio source type. Returns (file_id, file_size, source_type) or None."""
    if is_audio_document(message) and message.document:
        return message.document.file_id, message.document.file_size or 0, "audio_document"
    if message.audio:
        return message.audio.file_id, message.audio.file_size or 0, "audio"
    if message.voice:
        return message.voice.file_id, message.voice.file_size or 0, "voice"
    return None


def _detect_video_source(message: Message) -> tuple[str, int, str] | None:
    """Detect video source type. Returns (file_id, file_size, source_type) or None."""
    if is_video_document(message) and message.document:
        return message.document.file_id, message.document.file_size or 0, "video_document"
    if message.video:
        return message.video.file_id, message.video.file_size or 0, "video"
    return None


def _detect_video_note_source(message: Message) -> tuple[str, int, str] | None:
    """Detect video note source. Returns (file_id, file_size, source_type) or None."""
    vn = message.video_note
    if not vn or vn.file_id is None or vn.file_size is None:
        return None
    return vn.file_id, vn.file_size, "video_note"


@dataclass(frozen=True)
class _MediaSpec:
    detect: Callable[[Message], tuple[str, int, str] | None]
    content_type: str
    size_label: str


_AUDIO_SPEC = _MediaSpec(_detect_audio_source, "audio", "Audio")
_VIDEO_SPEC = _MediaSpec(_detect_video_source, "video", "Video")
_VIDEO_NOTE_SPEC = _MediaSpec(_detect_video_note_source, "video_note", "Video circular")


async def _media_handler(
    message: Message,
    context: CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]],
    spec: _MediaSpec,
) -> None:
    """Shared shell: detect source, size-check, hand off to the transcription pipeline."""
    user = message.from_user
    if not user:
        return
    is_group = message.chat.type in GROUP_CHAT_TYPES if message.chat else False

    source = spec.detect(message)
    if not source:
        return
    file_id, file_size, source_type = source

    log.info("Processing %s from user %s, size: %s", source_type, user.id, file_size)

    if file_size < 0 or file_size > MAX_FILE_SIZE:
        log.warning("%s size %s exceeds limit", spec.content_type, file_size)
        if not is_group:
            queue_send_message(
                chat_id=message.chat_id,
                text=f"{spec.size_label} demasiado grande ({file_size / 1024 / 1024:.1f} MB)",
                reply_to_message_id=message.message_id,
            )
        return

    await transcribe_media_pipeline(message, context, file_id, spec.content_type)


async def audio_handler(
    message: Message, context: CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]]
) -> None:
    """Handle audio, voice, and audio document transcription."""
    await _media_handler(message, context, _AUDIO_SPEC)


async def video_handler(
    message: Message, context: CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]]
) -> None:
    """Handle video and video document transcription."""
    await _media_handler(message, context, _VIDEO_SPEC)


async def video_note_handler(
    message: Message, context: CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]]
) -> None:
    """Handle video note (circular video) transcription."""
    await _media_handler(message, context, _VIDEO_NOTE_SPEC)
