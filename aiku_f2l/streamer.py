"""Telegram MTProto byte-range streaming and multi-client load balancing."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing, asynccontextmanager
from typing import Any, TypeVar

from pyrogram import Client, raw, utils
from pyrogram.errors import (
    ChannelInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    FloodPremiumWait,
    FloodWait,
    InternalServerError,
    MessageIdInvalid,
    ServiceUnavailable,
)
from pyrogram.types import Message

from aiku_f2l.media import extract_media_info

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024  # 1 MiB — matches Telegram stream_media() chunk size.
MAX_CONCURRENT_PER_CLIENT = 8
_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_ITEMS = 128
_MAX_FILE_REF_RETRIES = 2

FLOOD_ERRORS = (FloodWait, FloodPremiumWait)
FILE_REF_ERRORS = (FileReferenceExpired, FileReferenceEmpty, FileReferenceInvalid)
TRANSIENT_ERRORS = (TimeoutError, OSError, InternalServerError, ServiceUnavailable)
_INVALID_MSG_ERRORS = (MessageIdInvalid, ChannelInvalid)

T = TypeVar("T")


class StreamNotFound(Exception):
    """Requested file/message does not exist or is inaccessible."""


class StreamThrottled(Exception):
    """Telegram asked us to wait longer than our allowed budget."""

    def __init__(self, retry_after: float) -> None:
        self.retry_after = max(1, round(retry_after))
        super().__init__(f"Telegram throttled request for {self.retry_after}s")


class StreamUnavailable(Exception):
    """Transient Telegram failure or local capacity limit."""

    def __init__(self, message: str, *, status: int = 503, retry_after: int = 2) -> None:
        self.status = status
        self.retry_after = max(1, retry_after)
        super().__init__(message)


def flood_wait_seconds(exc: BaseException) -> float:
    raw_val = getattr(exc, "value", None)
    try:
        seconds = float(raw_val) if raw_val is not None else 5.0
    except (TypeError, ValueError):
        seconds = 5.0
    return max(1.0, seconds)


async def flood_retry(
    factory: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 4,
    max_wait: float = 120.0,
) -> T:
    """Invoke factory() repeatedly, sleeping short Telegram FloodWaits."""
    for attempt in range(max_retries + 1):
        try:
            return await factory()
        except FLOOD_ERRORS as exc:
            wait = flood_wait_seconds(exc)
            if attempt >= max_retries or wait > max_wait:
                raise StreamThrottled(wait) from exc
            logger.debug("FloodWait %.1fs (attempt %d/%d)", wait, attempt + 1, max_retries)
            await asyncio.sleep(wait)
    raise RuntimeError("unreachable")


def _normalize_messages(result: Any) -> list[Message]:
    if isinstance(result, Message):
        return [result]
    if isinstance(result, Sequence):
        return [item for item in result if isinstance(item, Message)]
    return []


async def fetch_messages(
    client: Client,
    chat_id: int,
    message_ids: int | Sequence[int],
    *,
    timeout: float | None = None,
) -> list[Message]:
    """Fetch messages via raw RPC with sleep_threshold=0 so waits surface explicitly."""
    ids = [message_ids] if isinstance(message_ids, int) else list(message_ids)
    if not ids:
        return []

    async def _run() -> list[Message]:
        peer = await client.resolve_peer(chat_id)
        input_ids = [raw.types.InputMessageID(id=int(mid)) for mid in ids]
        if isinstance(peer, raw.types.InputPeerChannel):
            channel = raw.types.InputChannel(
                channel_id=peer.channel_id,
                access_hash=peer.access_hash,
            )
            rpc = raw.functions.channels.GetMessages(channel=channel, id=input_ids)
        elif isinstance(peer, raw.base.InputChannel):
            rpc = raw.functions.channels.GetMessages(channel=peer, id=input_ids)
        else:
            rpc = raw.functions.messages.GetMessages(id=input_ids)
        raw_res = await client.invoke(rpc, sleep_threshold=0)
        parsed = await utils.parse_messages(client, raw_res, replies=0)
        return _normalize_messages(parsed)

    if timeout is None:
        return await _run()
    async with asyncio.timeout(max(0.001, timeout)):
        return await _run()


def compute_chunk_window(byte_offset: int, byte_limit: int) -> tuple[int, int]:
    """Return (chunk_offset, chunk_limit) in 1 MiB Telegram chunks."""
    chunk_offset = max(0, byte_offset) // CHUNK_SIZE
    if byte_limit <= 0:
        return chunk_offset, 0
    lead = max(0, byte_offset) % CHUNK_SIZE
    chunk_limit = (lead + byte_limit + CHUNK_SIZE - 1) // CHUNK_SIZE
    return chunk_offset, chunk_limit


def advance_chunk_window(
    chunk_offset: int,
    chunk_limit: int,
    yielded_chunks: int,
) -> tuple[int, int, bool]:
    if yielded_chunks <= 0:
        return chunk_offset, chunk_limit, False
    next_offset = chunk_offset + yielded_chunks
    if chunk_limit > 0:
        next_limit = max(0, chunk_limit - yielded_chunks)
        return next_offset, next_limit, next_limit == 0
    return next_offset, 0, False


class ChunkStreamer:
    """Streams Telegram byte ranges for a single bot client without disk buffering."""

    def __init__(self, client: Client, bin_channel: int, idle_timeout: float, setup_deadline: float) -> None:
        self.client = client
        self.bin_channel = bin_channel
        self.idle_timeout = float(idle_timeout)
        self.setup_deadline = float(setup_deadline)
        self._cache: OrderedDict[int, tuple[float, Message]] = OrderedDict()

    def _get_cached(self, message_id: int) -> Message | None:
        item = self._cache.get(message_id)
        if item is None:
            return None
        expires_at, msg = item
        if time.monotonic() >= expires_at:
            self._cache.pop(message_id, None)
            return None
        self._cache.move_to_end(message_id)
        return msg

    def _put_cached(self, message_id: int, msg: Message) -> None:
        self._cache[message_id] = (time.monotonic() + _CACHE_TTL_SECONDS, msg)
        self._cache.move_to_end(message_id)
        while len(self._cache) > _CACHE_MAX_ITEMS:
            self._cache.popitem(last=False)

    def _evict(self, message_id: int) -> None:
        self._cache.pop(message_id, None)

    async def get_message(self, message_id: int, *, deadline_at: float | None = None) -> Message:
        cached = self._get_cached(message_id)
        if cached is not None:
            return cached

        end_at = deadline_at if deadline_at is not None else (time.monotonic() + self.setup_deadline)
        while True:
            remaining = end_at - time.monotonic()
            if remaining <= 0:
                raise StreamUnavailable("Timed out fetching media metadata")
            try:
                messages = await fetch_messages(
                    self.client,
                    self.bin_channel,
                    message_id,
                    timeout=remaining,
                )
                break
            except FLOOD_ERRORS as exc:
                wait = flood_wait_seconds(exc)
                if wait > min(self.idle_timeout, max(0.0, end_at - time.monotonic())):
                    raise StreamThrottled(wait) from exc
                await asyncio.sleep(wait)
            except TRANSIENT_ERRORS as exc:
                raise StreamUnavailable(f"Telegram temporary error ({type(exc).__name__})") from exc
            except Exception as exc:
                if isinstance(exc, _INVALID_MSG_ERRORS):
                    self._evict(message_id)
                raise StreamNotFound(f"Message {message_id} unavailable") from exc

        msg = messages[0] if messages else None
        if msg is None or extract_media_info(msg) is None:
            self._evict(message_id)
            raise StreamNotFound(f"Message {message_id} has no media")
        self._put_cached(message_id, msg)
        return msg

    async def stream(
        self,
        message_id: int,
        *,
        byte_offset: int,
        byte_limit: int,
        expected_unique_id: str | None = None,
    ) -> AsyncGenerator[bytes]:
        deadline_at = time.monotonic() + self.setup_deadline
        target = await self.get_message(message_id, deadline_at=deadline_at)
        info = extract_media_info(target)
        if info is None:
            raise StreamNotFound(f"Message {message_id} has no media")
        if expected_unique_id and info.file_unique_id != expected_unique_id:
            self._evict(message_id)
            raise StreamNotFound("Stored file does not match requested ID")

        chunk_offset, chunk_limit = compute_chunk_window(byte_offset, byte_limit)
        ref_retries = 0
        started = False

        while True:
            yielded = 0
            try:
                async with aclosing(
                    self.client.stream_media(target, offset=chunk_offset, limit=chunk_limit)
                ) as gen:
                    async for chunk in gen:
                        started = True
                        yielded += 1
                        yield chunk
                return
            except FLOOD_ERRORS as exc:
                chunk_offset, chunk_limit, done = advance_chunk_window(chunk_offset, chunk_limit, yielded)
                if done:
                    return
                wait = flood_wait_seconds(exc)
                cap = self.idle_timeout if started else min(self.idle_timeout, max(0.0, deadline_at - time.monotonic()))
                if wait > cap:
                    raise StreamThrottled(wait) from exc
                await asyncio.sleep(wait)
            except FILE_REF_ERRORS as exc:
                chunk_offset, chunk_limit, done = advance_chunk_window(chunk_offset, chunk_limit, yielded)
                if done:
                    return
                if ref_retries >= _MAX_FILE_REF_RETRIES:
                    raise StreamUnavailable("File reference expired; please retry") from exc
                ref_retries += 1
                self._evict(message_id)
                target = await self.get_message(message_id, deadline_at=time.monotonic() + self.idle_timeout)
                refreshed = extract_media_info(target)
                if refreshed is None or (expected_unique_id and refreshed.file_unique_id != expected_unique_id):
                    raise StreamNotFound("Stored file changed or disappeared") from exc
            except TRANSIENT_ERRORS as exc:
                raise StreamUnavailable(f"Telegram stream interrupted ({type(exc).__name__})") from exc


class StreamPool:
    """Tracks active bot clients and routes streams to the least-loaded client."""

    def __init__(self, bin_channel: int, max_total: int, idle_timeout: float, setup_deadline: float) -> None:
        self.bin_channel = bin_channel
        self.max_total = max_total
        self.idle_timeout = idle_timeout
        self.setup_deadline = setup_deadline
        self._streamers: dict[int, ChunkStreamer] = {}
        self._loads: dict[int, int] = {}
        self._last_used: dict[int, int] = {}
        self._seq = 0

    def register(self, client_id: int, client: Client) -> None:
        self._streamers[client_id] = ChunkStreamer(client, self.bin_channel, self.idle_timeout, self.setup_deadline)
        self._loads.setdefault(client_id, 0)

    def remove(self, client_id: int) -> None:
        self._streamers.pop(client_id, None)
        self._loads.pop(client_id, None)
        self._last_used.pop(client_id, None)

    @property
    def client_count(self) -> int:
        return len(self._streamers)

    @property
    def total_load(self) -> int:
        return sum(self._loads.values())

    def snapshot(self) -> dict[str, int]:
        return {str(cid): load for cid, load in sorted(self._loads.items())}

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[ChunkStreamer]:
        if not self._streamers:
            raise StreamUnavailable("No Telegram clients are ready yet", status=503, retry_after=2)

        available = [(cid, load) for cid, load in self._loads.items() if load < MAX_CONCURRENT_PER_CLIENT]
        if not available:
            raise StreamUnavailable("All clients are busy; retry shortly", status=503, retry_after=2)

        if self.max_total > 0 and self.total_load >= self.max_total:
            raise StreamUnavailable(
                f"Server is at its {self.max_total}-stream limit; retry shortly",
                status=429,
                retry_after=2,
            )

        client_id = min(available, key=lambda item: (item[1], self._last_used.get(item[0], 0)))[0]
        self._seq += 1
        self._last_used[client_id] = self._seq
        self._loads[client_id] += 1
        try:
            yield self._streamers[client_id]
        finally:
            if client_id in self._loads:
                self._loads[client_id] = max(0, self._loads[client_id] - 1)
