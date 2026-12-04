"""Small local runtime helpers; this app deliberately has no shared framework."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import logging
import os
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from telegram.error import BadRequest, NetworkError, RetryAfter

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from telegram import Chat, User

STATE_DB_ENV = "ARKANTRANSCRIPTER_STATE_DB"
_CREDENTIAL_BEARING_TRANSPORT_LOGGERS = ("httpx", "httpcore")


def state_db_path() -> Path:
    """Resolve the configured database, retaining a single known legacy location."""
    if configured := os.environ.get(STATE_DB_ENV):
        return Path(configured).expanduser()
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    default = root / "arkantranscripter/state.db"
    if default.exists():
        return default

    # Earlier installations nested the bot's state under a suite-specific directory.
    candidates = [
        path for path in root.glob("*-telegram-bots/arkantranscripter/state.db")
        if path.is_file() and not path.is_symlink() and not path.parent.is_symlink()
        and not path.parent.parent.is_symlink() and path.stat().st_uid == os.getuid()
    ]
    if len(candidates) > 1:
        message = f"Multiple existing databases. Set {STATE_DB_ENV} explicitly."
        raise ValueError(message)
    return candidates[0] if candidates else default


def secure_state_path(path: Path) -> None:
    """Create the app state directory private and keep its SQLite file owner-only."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    if path.exists():
        path.chmod(0o600)


def setup_logging(name: str) -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s - %(message)s"
    )
    for transport_logger in _CREDENTIAL_BEARING_TRANSPORT_LOGGERS:
        logging.getLogger(transport_logger).setLevel(logging.WARNING)
    return logging.getLogger(name)


def required_text(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        message = f"Required environment variable is absent: {name}"
        raise ValueError(message)
    return value


def retry_after_seconds(exc: RetryAfter) -> float:
    """PTB 22 gives retry_after as int or timedelta depending on a deprecation flag."""
    value = exc.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


_RETRY_DELAYS = (2, 5, 15, 30, 60, 120)  # rides out a few minutes of Telegram outage


async def telegram_retry[T](call: Callable[[], Awaitable[T]], label: str) -> T:
    """Retry a Telegram call through network blips so a short outage doesn't drop the update."""
    for delay in (*_RETRY_DELAYS, None):
        try:
            return await call()
        except BadRequest:  # subclasses NetworkError but retrying can't fix it
            raise
        except (NetworkError, RetryAfter) as exc:  # NetworkError includes TimedOut
            if delay is None:
                raise
            wait = retry_after_seconds(exc) if isinstance(exc, RetryAfter) else delay
            logging.getLogger("arkantranscripter").warning(
                "%s failed, retrying in %ss: %r", label, wait, exc
            )
            await asyncio.sleep(wait)
    raise AssertionError  # loop always returns or raises


@contextlib.contextmanager
def sqlite_connection(path: Path, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    if not readonly:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    uri = f"file:{path.absolute()}?mode=ro" if readonly else f"file:{path.absolute()}"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            # purged messages/transcripts must not survive as free-page residue
            conn.execute("PRAGMA secure_delete=ON")
        yield conn
    finally:
        conn.close()
    if not readonly and path.exists():
        path.chmod(0o600)


def get_file_size(path: str | Path) -> str:
    return f"{Path(path).stat().st_size / 1024 / 1024:.1f} MB"


def split_message(text: str, max_length: int = 4096) -> list[str]:
    if not text or not text.strip():
        return []
    chunks: list[str] = []
    while len(text) > max_length:
        position = max(
            text.rfind("\n\n", 0, max_length),
            text.rfind("\n", 0, max_length),
            text.rfind(" ", 0, max_length),
        )
        position = position + 1 if position >= 0 else max_length
        chunks.append(text[:position])
        text = text[position:].lstrip()
    return [*chunks, text] if text.strip() else chunks


def normalize_outbound_line_breaks(text: str) -> str:
    return text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")


def format_forward_origin(origin: object) -> str:
    from telegram import (
        MessageOriginChannel,
        MessageOriginChat,
        MessageOriginHiddenUser,
        MessageOriginUser,
    )

    entity: User | Chat
    name: str | None
    username: str | None
    if isinstance(origin, MessageOriginUser):
        entity, name, username = (
            origin.sender_user,
            origin.sender_user.full_name,
            origin.sender_user.username,
        )
    elif isinstance(origin, MessageOriginChat):
        entity, name, username = (
            origin.sender_chat,
            origin.sender_chat.title,
            origin.sender_chat.username,
        )
    elif isinstance(origin, MessageOriginChannel):
        entity, name, username = origin.chat, origin.chat.title, origin.chat.username
    elif isinstance(origin, MessageOriginHiddenUser):
        return origin.sender_user_name or "unknown"
    else:
        return "unknown"
    return f"{name or entity.id} (@{username})" if username else (name or str(entity.id))
