"""Fenced worker primitives for the durable Arkan update runtime."""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from dataclasses import dataclass, field
import sqlite3
from typing import TYPE_CHECKING, Self

from telegram import Bot, Update

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType
    from typing import Any

from .database import Database, LostLeaseError, OperationClaim, SchemaError


@dataclass(slots=True)
class _UpdateContext:
    chunks: list[dict[str, Any]] = field(default_factory=list)


_UPDATE_CONTEXT: ContextVar[_UpdateContext | None] = ContextVar(
    "arkan_update_context", default=None
)


def _active_context() -> _UpdateContext:
    context = _UPDATE_CONTEXT.get()
    if context is None:
        message = "no active durable update context"
        raise RuntimeError(message)
    return context


def queue_send_message(**kwargs: object) -> None:
    """Append one deterministic dispatcher chunk to the current update."""
    _active_context().chunks.append({"method": "send_message", "kwargs": kwargs})


class LeaseHeartbeat(AbstractAsyncContextManager["LeaseHeartbeat"]):
    """Renew one lease until work finishes, exposing loss to the worker."""

    def __init__(
        self,
        database: Database,
        claim: OperationClaim,
        *,
        interval_seconds: float = 30,
        ttl_seconds: int = 300,
    ) -> None:
        self.database = database
        self.claim = claim
        self.interval_seconds = interval_seconds
        self.ttl_seconds = ttl_seconds
        self._task: asyncio.Task[None] | None = None
        self.invalid = asyncio.Event()
        self._failure: Exception | None = None

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._run(), name=f"lease-{self.claim.id}")
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_seconds)
                await asyncio.to_thread(
                    self.database.renew_operation,
                    self.claim,
                    ttl_seconds=self.ttl_seconds,
                )
        except LostLeaseError:
            self.invalid.set()
        except (OSError, SchemaError, sqlite3.Error) as exc:
            self._failure = exc
            self.invalid.set()

    def ensure_owned(self) -> None:
        if self._failure is not None:
            message = f"lease renewal failed for operation {self.claim.id}"
            raise RuntimeError(message) from self._failure
        if self.invalid.is_set():
            message = f"lost lease for operation {self.claim.id}"
            raise LostLeaseError(message)


class UpdateRuntime:
    """Claim, rebuild, and process persisted Telegram updates."""

    def __init__(
        self,
        database: Database,
        *,
        bot: Bot,
        worker_owner: str,
    ) -> None:
        self.database = database
        self.bot = bot
        self.worker_owner = worker_owner

    async def claim(self) -> OperationClaim | None:
        return await asyncio.to_thread(self.database.claim_operation, self.worker_owner)

    def rebuild_update(self, claim: OperationClaim) -> Update:
        return Update.de_json(self.database.load_update_payload(claim), self.bot)

    async def process_claim(
        self,
        claim: OperationClaim,
        processor: Callable[[Update], Awaitable[None]],
    ) -> None:
        """Run one handler and persist its buffered terminal state under the claim."""
        context = _UpdateContext()
        token = _UPDATE_CONTEXT.set(context)
        try:
            async with LeaseHeartbeat(self.database, claim) as heartbeat:
                update = self.rebuild_update(claim)

                async def invoke_processor() -> None:
                    await processor(update)

                processor_task = asyncio.create_task(
                    invoke_processor(), name=f"process-update-{claim.update_id}"
                )
                invalid_task = asyncio.create_task(
                    heartbeat.invalid.wait(), name=f"lease-invalid-{claim.id}"
                )
                try:
                    done, _pending = await asyncio.wait(
                        {processor_task, invalid_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if invalid_task in done and not processor_task.done():
                        processor_task.cancel()
                        await asyncio.gather(processor_task, return_exceptions=True)
                        heartbeat.ensure_owned()
                    await processor_task
                except Exception:
                    heartbeat.ensure_owned()
                    await self.mark_failed(claim, "handler_error")
                    raise
                finally:
                    if not processor_task.done():
                        processor_task.cancel()
                        await asyncio.gather(processor_task, return_exceptions=True)
                    invalid_task.cancel()
                    await asyncio.gather(invalid_task, return_exceptions=True)
                heartbeat.ensure_owned()
                if context.chunks:
                    await self.mark_output_ready(claim, {"chunks": context.chunks})
                else:
                    await self.mark_terminal_no_output(claim)
        finally:
            _UPDATE_CONTEXT.reset(token)

    async def mark_output_ready(self, claim: OperationClaim, payload: dict[str, Any]) -> None:
        await asyncio.to_thread(
            self.database.transition_operation,
            claim,
            expected_state="processing",
            new_state="output_ready",
            output_payload=payload,
        )

    async def mark_terminal_no_output(self, claim: OperationClaim) -> None:
        await asyncio.to_thread(
            self.database.transition_operation,
            claim,
            expected_state="processing",
            new_state="terminal_no_output",
        )

    async def mark_failed(self, claim: OperationClaim, error_code: str) -> None:
        await asyncio.to_thread(
            self.database.transition_operation,
            claim,
            expected_state="processing",
            new_state="failed",
            error_code=error_code,
        )
