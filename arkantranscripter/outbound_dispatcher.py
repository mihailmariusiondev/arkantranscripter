"""The only Telegram outbound-effect owner for ArkanTranscripter."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from .support import normalize_outbound_line_breaks, retry_after_seconds, setup_logging

if TYPE_CHECKING:
    from telegram import Bot

from .config import PAUSE_BETWEEN_CHUNKS
from .database import Database, OperationClaim, SchemaError
from .update_runtime import LeaseHeartbeat

_SEND_MESSAGE = "send_message"

log = setup_logging("arkantranscripter.outbound")


class OutboundDispatcher:
    """Deliver deterministic chunks with a fenced checkpoint after each effect."""

    def __init__(self, database: Database, bot: Bot, *, owner: str) -> None:
        self.database = database
        self.bot = bot
        self.owner = owner

    async def claim(self) -> OperationClaim | None:
        return await asyncio.to_thread(
            self.database.claim_operation,
            self.owner,
            delivery=True,
        )

    @staticmethod
    def _chunks(claim: OperationClaim) -> list[dict[str, Any]]:
        if claim.output_payload is None:
            message = f"operation {claim.id} has no outbound payload"
            raise SchemaError(message)
        payload = json.loads(claim.output_payload)
        if not isinstance(payload, dict) or not isinstance(payload.get("chunks"), list):
            message = f"operation {claim.id} has invalid outbound payload"
            raise SchemaError(message)
        chunks: list[dict[str, Any]] = []
        for chunk in payload["chunks"]:
            if not isinstance(chunk, dict):
                message = f"operation {claim.id} has invalid outbound chunk"
                raise SchemaError(message)
            method = chunk.get("method")
            kwargs = chunk.get("kwargs")
            if method != _SEND_MESSAGE or not isinstance(kwargs, dict):
                message = f"operation {claim.id} has unsupported outbound chunk"
                raise SchemaError(message)
            chunks.append(chunk)
        return chunks

    async def _deliver_chunk(self, chunk: dict[str, Any], heartbeat: LeaseHeartbeat) -> None:
        kwargs = dict(chunk["kwargs"])
        if isinstance(kwargs.get("text"), str):
            kwargs["text"] = normalize_outbound_line_breaks(kwargs["text"])
        kwargs.setdefault("allow_sending_without_reply", True)  # source message may be deleted
        delay = 1.0
        while True:
            heartbeat.ensure_owned()  # stop retrying once the lease is gone
            try:
                await self.bot.send_message(**kwargs)
            except RetryAfter as exc:
                log.warning("Flood control on send_message, waiting %s", exc.retry_after)
                await asyncio.sleep(retry_after_seconds(exc))
            except (BadRequest, Forbidden) as exc:  # BadRequest first: it subclasses NetworkError
                # Retrying can't fix these (bot kicked, chat gone); skip so one chunk never blocks the queue.
                log.warning("Dropping undeliverable send_message: %s", exc)
                return
            except NetworkError as exc:
                log.warning("Network error on send_message, retrying in %ss: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)
            else:
                return

    async def dispatch_claim(self, claim: OperationClaim) -> None:
        chunks = self._chunks(claim)
        if claim.next_chunk > len(chunks):
            message = f"operation {claim.id} next_chunk exceeds payload"
            raise SchemaError(message)
        async with LeaseHeartbeat(self.database, claim) as heartbeat:
            for index in range(claim.next_chunk, len(chunks)):
                heartbeat.ensure_owned()
                await asyncio.to_thread(self.database.renew_operation, claim)
                await self._deliver_chunk(chunks[index], heartbeat)
                heartbeat.ensure_owned()
                await asyncio.to_thread(
                    self.database.checkpoint_chunk,
                    claim,
                    expected_chunk=index,
                )
                if index + 1 < len(chunks):
                    await asyncio.sleep(PAUSE_BETWEEN_CHUNKS)
            heartbeat.ensure_owned()
            await asyncio.to_thread(self.database.renew_operation, claim)
            await asyncio.to_thread(
                self.database.finish_delivery,
                claim,
                expected_chunks=len(chunks),
            )

    async def dispatch_once(self) -> bool:
        claim = await self.claim()
        if claim is None:
            return False
        await self.dispatch_claim(claim)
        return True
