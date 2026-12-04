"""Static configuration and auth for arkantranscripter."""

from __future__ import annotations

from .support import required_text

MAX_FILE_SIZE = 20 * 1024 * 1024
CHUNK_SIZE = 4000
PAUSE_BETWEEN_CHUNKS = 0.5

CHAT_TYPE_PRIVATE = "private"
GROUP_CHAT_TYPES = ("group", "supergroup")


def bot_token() -> str:
    return required_text("ARKANTRANSCRIPTER_BOT_TOKEN")


def admin_ids() -> frozenset[int]:
    ids: set[int] = set()
    for raw in required_text("ARKANTRANSCRIPTER_AUTHORIZED_USERS").split(","):
        candidate = raw.strip()
        try:
            user_id = int(candidate)
        except ValueError as exc:
            msg = "ARKANTRANSCRIPTER_AUTHORIZED_USERS must be a CSV of positive integers"
            raise ValueError(msg) from exc
        if user_id <= 0:
            msg = "ARKANTRANSCRIPTER_AUTHORIZED_USERS must be a CSV of positive integers"
            raise ValueError(msg)
        ids.add(user_id)
    return frozenset(ids)


def is_admin(user_id: int) -> bool:
    """Check if a user is an administrator."""
    return user_id in admin_ids()
