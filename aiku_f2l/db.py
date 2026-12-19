"""MongoDB storage for canonical file records, users, and bans."""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError

from aiku_f2l.media import VIDEO_EXTENSIONS, MediaInfo, build_public_hash

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 600.0
_CACHE_MAX_ITEMS = 4096


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class Database:
    """Async MongoDB wrapper that never leaks URI credentials in logs."""

    def __init__(self, uri: str, db_name: str) -> None:
        self._client: AsyncMongoClient = AsyncMongoClient(
            uri,
            serverSelectionTimeoutMS=10_000,
            connectTimeoutMS=20_000,
            timeoutMS=15_000,
        )
        self._db = self._client[db_name]
        self.files = self._db["files"]
        self.users = self._db["users"]
        self.bans = self._db["bans"]
        self.settings = self._db["settings"]

        self._hash_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._ingest_locks: dict[str, asyncio.Lock] = {}
        self._ingest_lock_refs: dict[str, int] = {}
        self._runtime_cache: tuple[float, dict[str, bool]] | None = None

    async def ping(self) -> None:
        await self._client.admin.command("ping")

    async def ensure_indexes(self) -> None:
        await self.files.create_index("file_unique_id", unique=True)
        await self.files.create_index("public_hash", unique=True)
        await self.files.create_index("canonical_message_id", unique=True)
        await self.files.create_index("last_seen_at")
        await self.users.create_index("user_id", unique=True)
        await self.bans.create_index("target_id", unique=True)

    async def close(self) -> None:
        await self._client.close()

    def _cache_get(self, public_hash: str) -> dict[str, Any] | None:
        entry = self._hash_cache.get(public_hash)
        if entry is None:
            return None
        expires_at, doc = entry
        if asyncio.get_running_loop().time() >= expires_at:
            self._hash_cache.pop(public_hash, None)
            return None
        self._hash_cache.move_to_end(public_hash)
        return doc

    def _cache_put(self, doc: dict[str, Any]) -> None:
        public_hash = doc.get("public_hash")
        if not public_hash:
            return
        expires_at = asyncio.get_running_loop().time() + _CACHE_TTL_SECONDS
        self._hash_cache[public_hash] = (expires_at, doc)
        self._hash_cache.move_to_end(public_hash)
        while len(self._hash_cache) > _CACHE_MAX_ITEMS:
            self._hash_cache.popitem(last=False)

    async def get_file_by_hash(self, public_hash: str) -> dict[str, Any] | None:
        cached = self._cache_get(public_hash)
        if cached is not None:
            return cached
        doc = await self.files.find_one({"public_hash": public_hash})
        if doc is not None:
            self._cache_put(doc)
        return doc

    async def get_file_by_unique_id(self, unique_id: str) -> dict[str, Any] | None:
        return await self.files.find_one({"file_unique_id": unique_id})

    async def rename_file(self, public_hash: str, new_name: str) -> dict[str, Any] | None:
        """Update stored display filename and refresh cache."""
        res = await self.files.update_one(
            {"public_hash": public_hash},
            {"$set": {"file_name": new_name, "last_seen_at": _utc_now()}},
        )
        self._hash_cache.pop(public_hash, None)
        if res.matched_count == 0:
            return None
        doc = await self.files.find_one({"public_hash": public_hash})
        if doc is not None:
            self._cache_put(doc)
        return doc

    async def get_or_create_file(
        self,
        info: MediaInfo,
        store_fn: Callable[[], Awaitable[int | None]],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return (record, reused_existing).

        If a file with the same file_unique_id already exists, returns it without
        calling store_fn. Otherwise stores one canonical copy in BIN_CHANNEL and
        records it atomically.
        """
        existing = await self.get_file_by_unique_id(info.file_unique_id)
        if existing is not None:
            await self._touch_file(info.file_unique_id)
            self._cache_put(existing)
            return existing, True

        lock = self._ingest_locks.get(info.file_unique_id)
        if lock is None:
            lock = asyncio.Lock()
            self._ingest_locks[info.file_unique_id] = lock
        self._ingest_lock_refs[info.file_unique_id] = self._ingest_lock_refs.get(info.file_unique_id, 0) + 1

        try:
            async with lock:
                existing = await self.get_file_by_unique_id(info.file_unique_id)
                if existing is not None:
                    await self._touch_file(info.file_unique_id)
                    self._cache_put(existing)
                    return existing, True

                message_id = await store_fn()
                if message_id is None:
                    return None, False

                now = _utc_now()
                doc: dict[str, Any] = {
                    "file_unique_id": info.file_unique_id,
                    "public_hash": build_public_hash(info.file_unique_id),
                    "canonical_message_id": int(message_id),
                    "file_name": info.file_name,
                    "mime_type": info.mime_type,
                    "file_size": info.file_size,
                    "media_type": info.media_type,
                    "created_at": now,
                    "last_seen_at": now,
                    "hits": 1,
                }
                try:
                    await self.files.insert_one(doc)
                except DuplicateKeyError:
                    winner = await self.get_file_by_unique_id(info.file_unique_id)
                    if winner is not None:
                        self._cache_put(winner)
                        return winner, True
                    raise
                self._cache_put(doc)
                return doc, False
        finally:
            remaining = self._ingest_lock_refs.get(info.file_unique_id, 1) - 1
            if remaining <= 0:
                self._ingest_lock_refs.pop(info.file_unique_id, None)
                self._ingest_locks.pop(info.file_unique_id, None)
            else:
                self._ingest_lock_refs[info.file_unique_id] = remaining

    async def _touch_file(self, unique_id: str) -> None:
        try:
            await self.files.update_one(
                {"file_unique_id": unique_id},
                {"$set": {"last_seen_at": _utc_now()}, "$inc": {"hits": 1}},
            )
        except PyMongoError as exc:
            logger.warning("Failed to update file touch metadata: %s", type(exc).__name__)

    async def ensure_user(self, user_id: int, first_name: str = "") -> bool:
        try:
            res = await self.users.update_one(
                {"user_id": user_id},
                {"$setOnInsert": {"user_id": user_id, "first_name": first_name, "joined_at": _utc_now()}},
                upsert=True,
            )
            return res.upserted_id is not None
        except PyMongoError as exc:
            logger.warning("Failed to record user %s: %s", user_id, type(exc).__name__)
            return False

    async def delete_user(self, user_id: int) -> None:
        await self.users.delete_one({"user_id": user_id})

    async def count_users(self) -> int:
        return await self.users.count_documents({})

    async def count_files(self) -> int:
        return await self.files.count_documents({})

    async def all_user_ids(self) -> list[int]:
        ids: list[int] = []
        async for doc in self.users.find({}, {"user_id": 1}):
            uid = doc.get("user_id")
            if isinstance(uid, int):
                ids.append(uid)
        return ids

    async def ban(self, target_id: int, kind: str, reason: str = "") -> None:
        await self.bans.update_one(
            {"target_id": target_id},
            {"$set": {"target_id": target_id, "kind": kind, "reason": reason, "banned_at": _utc_now()}},
            upsert=True,
        )

    async def unban(self, target_id: int) -> bool:
        res = await self.bans.delete_one({"target_id": target_id})
        return res.deleted_count > 0

    async def get_ban(self, target_id: int) -> dict[str, Any] | None:
        return await self.bans.find_one({"target_id": target_id})

    async def count_bans(self) -> int:
        return await self.bans.count_documents({})

    async def list_bans(self, *, limit: int = 8, skip: int = 0) -> list[dict[str, Any]]:
        cursor = self.bans.find({}).sort("banned_at", -1).skip(max(0, skip)).limit(max(1, limit))
        return [doc async for doc in cursor]

    async def list_users(self, *, limit: int = 8, skip: int = 0) -> list[dict[str, Any]]:
        cursor = self.users.find({}).sort("joined_at", -1).skip(max(0, skip)).limit(max(1, limit))
        return [doc async for doc in cursor]

    async def list_files(self, *, limit: int = 6, skip: int = 0) -> list[dict[str, Any]]:
        cursor = self.files.find({}).sort("created_at", -1).skip(max(0, skip)).limit(max(1, limit))
        return [doc async for doc in cursor]

    async def search_files(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        text = query.strip()
        if not text:
            return []
        pattern = re.escape(text)
        cursor = (
            self.files.find(
                {"$or": [{"public_hash": text.lower()}, {"file_name": {"$regex": pattern, "$options": "i"}}]}
            )
            .sort("last_seen_at", -1)
            .limit(max(1, limit))
        )
        return [doc async for doc in cursor]

    async def delete_file_by_hash(self, public_hash: str) -> dict[str, Any] | None:
        doc = await self.files.find_one_and_delete({"public_hash": public_hash})
        self._hash_cache.pop(public_hash, None)
        return doc

    async def get_stats(self) -> dict[str, int]:
        users = await self.users.count_documents({})
        files = await self.files.count_documents({})
        banned_users = await self.bans.count_documents({"kind": "user"})
        banned_channels = await self.bans.count_documents({"kind": "channel"})
        ext_pattern = r"\.(" + "|".join(sorted(VIDEO_EXTENSIONS)) + r")$"
        videos = await self.files.count_documents({
            "$or": [
                {"mime_type": {"$regex": "^video/", "$options": "i"}},
                {"file_name": {"$regex": ext_pattern, "$options": "i"}},
            ]
        })
        total_bytes = 0
        total_hits = 0
        agg = await self.files.aggregate(
            [{"$group": {"_id": None, "bytes": {"$sum": "$file_size"}, "hits": {"$sum": "$hits"}}}]
        )
        async for row in agg:
            total_bytes = int(row.get("bytes") or 0)
            total_hits = int(row.get("hits") or 0)
        return {
            "users": users,
            "files": files,
            "videos": videos,
            "other_files": max(0, files - videos),
            "total_bytes": total_bytes,
            "total_hits": total_hits,
            "banned_users": banned_users,
            "banned_channels": banned_channels,
        }

    async def get_runtime_settings(self) -> dict[str, bool]:
        defaults = {
            "maintenance": False,
            "stream_links_enabled": True,
            "force_join_enabled": True,
        }
        now = asyncio.get_running_loop().time()
        if self._runtime_cache is not None and now < self._runtime_cache[0]:
            return dict(self._runtime_cache[1])
        try:
            doc = await self.settings.find_one({"_id": "runtime"})
        except PyMongoError as exc:
            logger.warning("Failed to load runtime settings: %s", type(exc).__name__)
            return defaults
        resolved = dict(defaults)
        if doc:
            for key in defaults:
                if isinstance(doc.get(key), bool):
                    resolved[key] = doc[key]
        self._runtime_cache = (now + 15.0, resolved)
        return dict(resolved)

    async def set_runtime_setting(self, key: str, value: bool) -> dict[str, bool]:
        if key not in {"maintenance", "stream_links_enabled", "force_join_enabled"}:
            raise ValueError(f"Unsupported runtime setting: {key}")
        await self.settings.update_one(
            {"_id": "runtime"},
            {"$set": {key: bool(value), "updated_at": _utc_now()}},
            upsert=True,
        )
        self._runtime_cache = None
        return await self.get_runtime_settings()
