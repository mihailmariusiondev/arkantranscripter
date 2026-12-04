"""Message, group-membership, and error handlers for arkantranscripter.

Private chat: only admin (ARKANTRANSCRIPTER_AUTHORIZED_USERS).
Groups: only work while an admin is a member, so strangers can't spend the transcription budget.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from telegram import Update
from telegram.constants import ChatMemberStatus, ReactionEmoji
from telegram.error import BadRequest

from .config import CHAT_TYPE_PRIVATE, GROUP_CHAT_TYPES, admin_ids, is_admin
from .media import (
    audio_handler,
    is_audio_document,
    is_video_document,
    video_handler,
    video_note_handler,
)
from .support import setup_logging, telegram_retry
from .transcription import react
from .update_runtime import queue_send_message

if TYPE_CHECKING:
    from telegram.ext import CallbackContext

    type Context = CallbackContext[Any, dict[str, Any], dict[str, Any], dict[str, Any]]

log = setup_logging("arkantranscripter.handlers")


_MEMBER_TTL_SECONDS = 600.0
_PRESENT = (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER)
_admin_present: dict[int, tuple[float, bool]] = {}


async def _admin_in_group(context: Context, chat_id: int) -> bool:
    """Ask Telegram whether any admin is in the group; cached so busy groups cost one call per 10 min."""
    cached = _admin_present.get(chat_id)
    if cached and time.monotonic() - cached[0] < _MEMBER_TTL_SECONDS:
        return cached[1]
    present = False
    for user_id in admin_ids():
        try:
            member = await telegram_retry(
                lambda uid=user_id: context.bot.get_chat_member(chat_id, uid),
                "Admin membership check",
            )
        except BadRequest:  # e.g. "user not found"
            continue
        if member.status in _PRESENT or getattr(member, "is_member", False):
            present = True
            break
    _admin_present[chat_id] = (time.monotonic(), present)
    return present


async def error_handler(update: object, context: Context) -> None:
    log.error(msg="Exception while handling an update:", exc_info=context.error)

    if isinstance(update, Update) and update.effective_message:
        message = update.effective_message
        await react(message, ReactionEmoji.THUMBS_DOWN)
        if message.chat.type not in GROUP_CHAT_TYPES:  # groups stay silent
            queue_send_message(
                chat_id=message.chat_id,
                text="Ocurrió un error al procesar tu solicitud. Por favor, intenta nuevamente más tarde.",
                reply_to_message_id=message.message_id,
            )


async def message_handler(update: Update, context: Context) -> None:
    """Auto-transcription entrypoint for media messages."""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    chat_type = message.chat.type
    is_group = chat_type in GROUP_CHAT_TYPES

    log.info(
        "Processing message from user %s in chat %s (type: %s)", user.id, message.chat_id, chat_type
    )

    if is_group:
        if not await _admin_in_group(context, message.chat_id):
            log.info("Group %s has no admin member, ignoring", message.chat_id)
            return
    elif chat_type != CHAT_TYPE_PRIVATE or not is_admin(user.id):
        log.warning("Unauthorized access attempt from user %s in %s chat", user.id, chat_type)
        return

    if message.video and not is_group:  # plain videos are transcribed in private only
        handler = video_handler
    elif message.video_note:
        handler = video_note_handler
    elif message.audio or message.voice or is_audio_document(message):
        handler = audio_handler
    elif is_video_document(message):
        handler = video_handler
    else:
        return
    log.info(
        "%sProcessing %s from user %s", "[GROUP] " if is_group else "", handler.__name__, user.id
    )
    await handler(message, context)
