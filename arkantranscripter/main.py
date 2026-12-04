from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
import shutil
import signal
import socket
import sys
from typing import Any

from telegram.error import InvalidToken, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    MessageHandler,
    filters,
)

from .config import admin_ids, bot_token
from .database import Database
from .handlers import error_handler, message_handler
from .outbound_dispatcher import OutboundDispatcher
from .support import retry_after_seconds, setup_logging, state_db_path
from .update_runtime import UpdateRuntime

log = setup_logging("arkantranscripter")
_ACTIVE_SHUTDOWN_SECONDS = 70.0
_LIFECYCLE_SHUTDOWN_SECONDS = 10.0
_NETWORK_BACKOFF_MAX_SECONDS = 30.0
_POLL_TIMEOUT_SECONDS = 25
_STARTUP_INITIALIZE_ATTEMPTS = 7
_WORKERS = 4
_IDLE_RECOVERY_SECONDS = 5.0


def setup_bot(database: Database) -> Application[Any, Any, Any, Any, Any, Any]:
    """Build the PTB application while leaving polling to the durable runtime."""
    application = (
        ApplicationBuilder()
        .token(bot_token())
        .concurrent_updates(concurrent_updates=True)
        .read_timeout(30)
        .write_timeout(30)
        .connect_timeout(30)
        .build()
    )
    application.bot_data["database"] = database
    application.add_handler(
        MessageHandler(
            (
                filters.VIDEO
                | filters.VIDEO_NOTE
                | filters.AUDIO
                | filters.VOICE
                | filters.Document.AUDIO
                | filters.Document.VIDEO
            )
            & ~filters.UpdateType.EDITED_MESSAGE,
            message_handler,
        )
    )
    application.add_error_handler(error_handler)
    return application


async def _initialize_application(
    application: Application[Any, Any, Any, Any, Any, Any],
) -> None:
    retry_delay = 1.0
    for attempt in range(1, _STARTUP_INITIALIZE_ATTEMPTS + 1):
        try:
            await application.initialize()
        except InvalidToken:
            raise  # retrying a revoked token only delays the failed-unit alert
        except TelegramError as exc:
            if attempt == _STARTUP_INITIALIZE_ATTEMPTS:
                raise
            log.warning(
                "Telegram startup transient failure (%s/%s), retrying in %ss: %s",
                attempt,
                _STARTUP_INITIALIZE_ATTEMPTS,
                retry_delay,
                exc,
            )
            wait = retry_after_seconds(exc) if isinstance(exc, RetryAfter) else retry_delay
            await asyncio.sleep(wait)
            retry_delay = min(_NETWORK_BACKOFF_MAX_SECONDS, retry_delay * 2)
        else:
            return


async def _ingress(
    application: Application[Any, Any, Any, Any, Any, Any],
    database: Database,
    work_ready: asyncio.Event,
) -> None:
    offset = await asyncio.to_thread(database.next_offset)
    pending: list[dict[str, Any]] = []
    retry_delay = 1.0
    try:
        while True:
            try:
                updates = await application.bot.get_updates(
                    offset=offset,
                    timeout=_POLL_TIMEOUT_SECONDS,
                    read_timeout=_POLL_TIMEOUT_SECONDS + 5,
                    allowed_updates=["message"],
                )
            except TimedOut:
                log.warning("Telegram long polling timed out, retrying immediately")
                continue
            except InvalidToken:
                raise  # revoked token: crash so systemd's start limit trips the failed-unit alert
            except RetryAfter as exc:
                log.warning("Telegram flood control on polling, waiting %s", exc.retry_after)
                await asyncio.sleep(retry_after_seconds(exc))
                continue
            except TelegramError as exc:  # NetworkError, Conflict: back off, never die
                log.warning(
                    "Telegram polling transient failure, retrying in %ss: %s",
                    retry_delay,
                    exc,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(_NETWORK_BACKOFF_MAX_SECONDS, retry_delay * 2)
                continue
            retry_delay = 1.0
            pending = [update.to_dict() for update in updates]
            if pending:
                observed = await asyncio.to_thread(database.persist_updates, pending)
                if observed is not None:
                    offset = observed
                pending = []
                work_ready.set()
    except asyncio.CancelledError:
        if pending:
            await asyncio.shield(asyncio.to_thread(database.persist_updates, pending))
            work_ready.set()
        raise


async def _wait_for_signal(signal: asyncio.Event) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(signal.wait(), timeout=_IDLE_RECOVERY_SECONDS)


async def _worker_loop(
    runtime: UpdateRuntime,
    application: Application[Any, Any, Any, Any, Any, Any],
    stopping: asyncio.Event,
    work_ready: asyncio.Event,
    outbound_ready: asyncio.Event,
) -> None:
    while not stopping.is_set():
        claim = await runtime.claim()
        if claim is None:
            if stopping.is_set():
                return
            work_ready.clear()
            claim = await runtime.claim()
            if claim is None:
                if stopping.is_set():
                    return
                await _wait_for_signal(work_ready)
                continue
        await runtime.process_claim(claim, application.process_update)
        outbound_ready.set()


async def _dispatcher_loop(
    dispatcher: OutboundDispatcher,
    stopping: asyncio.Event,
    outbound_ready: asyncio.Event,
) -> None:
    while not stopping.is_set():
        if await dispatcher.dispatch_once():
            continue
        if stopping.is_set():
            return
        outbound_ready.clear()
        if not await dispatcher.dispatch_once():
            if stopping.is_set():
                return
            await _wait_for_signal(outbound_ready)


async def _drain(database: Database, *, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    while await asyncio.to_thread(database.non_terminal_count):
        if loop.time() >= deadline:
            message = "Arkan durable drain exceeded its shutdown deadline"
            raise TimeoutError(message)
        await asyncio.sleep(0.1)


def _observe_task(
    task: asyncio.Task[None],
    *,
    errors: list[BaseException],
    stop_requested: asyncio.Event,
) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.error("%s crashed", task.get_name(), exc_info=error)
        errors.append(error)
        stop_requested.set()


async def _run_active(
    application: Application[Any, Any, Any, Any, Any, Any],
    database: Database,
    stop_requested: asyncio.Event,
) -> None:
    workers_stopping = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    fatal_errors: list[BaseException] = []
    deadline: float | None = None
    work_ready = asyncio.Event()
    outbound_ready = asyncio.Event()

    def observe(task: asyncio.Task[None]) -> None:
        _observe_task(task, errors=fatal_errors, stop_requested=stop_requested)

    ingress = asyncio.create_task(_ingress(application, database, work_ready), name="arkan-ingress")
    ingress.add_done_callback(observe)
    try:
        for index in range(_WORKERS):
            runtime = UpdateRuntime(
                database,
                bot=application.bot,
                worker_owner=f"{socket.gethostname()}:{index}",
            )
            worker = asyncio.create_task(
                _worker_loop(runtime, application, workers_stopping, work_ready, outbound_ready),
                name=f"arkan-worker-{index}",
            )
            worker.add_done_callback(observe)
            tasks.append(worker)
        dispatcher = OutboundDispatcher(
            database,
            application.bot,
            owner=f"{socket.gethostname()}:dispatcher",
        )
        dispatch_task = asyncio.create_task(
            _dispatcher_loop(dispatcher, workers_stopping, outbound_ready),
            name="arkan-dispatcher",
        )
        dispatch_task.add_done_callback(observe)
        tasks.append(dispatch_task)

        await stop_requested.wait()
        deadline = asyncio.get_running_loop().time() + _ACTIVE_SHUTDOWN_SECONDS
        ingress.cancel()
        await asyncio.gather(ingress, return_exceptions=True)
        if not fatal_errors:  # a crashed task leaves its lease open; drain would only time out
            await _drain(database, deadline=deadline)
        database.block_new_claims()
        workers_stopping.set()
        work_ready.set()
        outbound_ready.set()
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=max(0.1, deadline - asyncio.get_running_loop().time()),
        )
        if fatal_errors:
            message = "Arkan durable runtime task failed"
            raise RuntimeError(message) from fatal_errors[0]
    finally:
        ingress.cancel()
        workers_stopping.set()
        work_ready.set()
        outbound_ready.set()
        for task in tasks:
            task.cancel()
        pending = [ingress, *tasks]
        if deadline is None:
            await asyncio.gather(*pending, return_exceptions=True)
        else:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            if remaining:
                await asyncio.wait(pending, timeout=remaining)


async def run_bot() -> None:
    """Run finite polling, durable workers, fenced delivery, and bounded shutdown."""
    database = Database()
    await asyncio.to_thread(
        database.purge_completed,
        before=datetime.now(tz=UTC) - timedelta(days=30),
    )
    application = setup_bot(database)
    stop_requested = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop_requested.set)

    initialized = False
    started = False
    try:
        await _initialize_application(application)
        initialized = True
        if application.post_init is not None:
            await application.post_init(application)
        await application.start()
        started = True
        await _run_active(application, database, stop_requested)
    finally:
        try:
            async with asyncio.timeout(_LIFECYCLE_SHUTDOWN_SECONDS):
                if started:
                    await application.stop()
                    if application.post_stop is not None:
                        await application.post_stop(application)
                if initialized:
                    await application.shutdown()
                    if application.post_shutdown is not None:
                        await application.post_shutdown(application)
                else:
                    await application.bot.shutdown()
        finally:
            for signum in (signal.SIGINT, signal.SIGTERM):
                with suppress(NotImplementedError):
                    loop.remove_signal_handler(signum)


def check_setup() -> int:
    """Check configuration without opening SQLite or contacting Telegram."""
    passed = True
    for label, check in (
        ("Bot token", bot_token),
        ("Authorized users", admin_ids),
        ("State location", state_db_path),
        ("ffmpeg", lambda: shutil.which("ffmpeg")),
        ("transcribe", lambda: shutil.which("transcribe")),
    ):
        try:
            valid = bool(check())
        except (OSError, ValueError):
            valid = False
        sys.stdout.write(f"{label}: {'ok' if valid else 'missing or invalid'}\n")
        passed = passed and valid
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="arkantranscripter", description="Transcribe Telegram audio and video."
    )
    parser.add_argument("--version", action="version", version=version("arkantranscripter"))
    parser.add_argument("--check", action="store_true", help="check setup without starting the bot")
    if parser.parse_args().check:
        return check_setup()
    asyncio.run(run_bot())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
