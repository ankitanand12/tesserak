"""Unified async cache backend with singleflight coalescing and optional Redis support."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Optional, Protocol, TypeVar, runtime_checkable

logger = logging.getLogger(__name__)

T = TypeVar("T")

_MISSING = object()
_POP_ONCE_LUA = (
    "local v = redis.call('GET', KEYS[1]); "
    "if v then redis.call('DEL', KEYS[1]); end; "
    "return v"
)


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except BaseException:
            pass


@runtime_checkable
class CacheBackend(Protocol):
    async def get(self, key: str) -> Optional[Any]: ...

    async def set(self, key: str, value: Any, ttl_seconds: float) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def delete_prefix(self, prefix: str) -> int: ...

    async def pop_once(self, key: str) -> Optional[Any]: ...

    async def singleflight(
        self,
        key: str,
        ttl_seconds: float,
        loader: Callable[[], Awaitable[T]],
    ) -> T: ...


class InMemoryCacheBackend:
    """Bounded in-memory LRU cache with monotonic TTLs and singleflight coalescing."""

    def __init__(self, max_entries: int = 2048) -> None:
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[Any]] = {}

    def _get_raw(self, key: str) -> Any:
        entry = self._entries.get(key)
        if entry is None:
            return _MISSING
        expires_at, value = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key, None)
            return _MISSING
        self._entries.move_to_end(key)
        return value

    async def get(self, key: str) -> Optional[Any]:
        value = self._get_raw(key)
        return None if value is _MISSING else value

    async def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        ttl = float(ttl_seconds)
        if ttl <= 0:
            self._entries.pop(key, None)
            return
        self._entries[key] = (time.monotonic() + ttl, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    async def delete(self, key: str) -> None:
        self._entries.pop(key, None)

    async def delete_prefix(self, prefix: str) -> int:
        now = time.monotonic()
        keys = [k for k in self._entries if k.startswith(prefix)]
        removed = 0
        for key in keys:
            entry = self._entries.pop(key, None)
            if entry is not None and entry[0] > now:
                removed += 1
        return removed

    async def pop_once(self, key: str) -> Optional[Any]:
        entry = self._entries.pop(key, None)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            return None
        return value

    async def singleflight(
        self,
        key: str,
        ttl_seconds: float,
        loader: Callable[[], Awaitable[T]],
    ) -> T:
        cached = self._get_raw(key)
        if cached is not _MISSING:
            return cached

        inflight = self._inflight.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        fut.add_done_callback(_consume_future_exception)
        self._inflight[key] = fut
        try:
            value = await loader()
            await self.set(key, value, ttl_seconds)
        except BaseException as exc:
            self._inflight.pop(key, None)
            if not fut.done():
                fut.set_exception(exc)
            raise
        else:
            self._inflight.pop(key, None)
            if not fut.done():
                fut.set_result(value)
            return value


class RedisCacheBackend:
    """Async Redis cache backend using SCAN prefix deletion and atomic fail-closed pop_once."""

    def __init__(
        self,
        client: Any,
        fallback: Optional[InMemoryCacheBackend] = None,
    ) -> None:
        self._client = client
        self._fallback = fallback or InMemoryCacheBackend()
        self._inflight: dict[str, asyncio.Future[Any]] = {}

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(value, separators=(",", ":"))

    @staticmethod
    def _decode(raw: Any) -> Any:
        if raw is None:
            return _MISSING
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        if isinstance(raw, str):
            return json.loads(raw)
        return raw

    async def _get_raw(self, key: str) -> Any:
        try:
            raw = await self._client.get(key)
            return self._decode(raw)
        except Exception as exc:
            logger.warning("Redis get failed for key=%s; falling back to memory: %s", key, exc)
            return self._fallback._get_raw(key)

    async def get(self, key: str) -> Optional[Any]:
        value = await self._get_raw(key)
        return None if value is _MISSING else value

    async def set(self, key: str, value: Any, ttl_seconds: float) -> None:
        ttl = float(ttl_seconds)
        if ttl <= 0:
            await self.delete(key)
            return
        try:
            payload = self._encode(value)
            px = max(1, int(round(ttl * 1000)))
            await self._client.set(key, payload, px=px)
        except Exception as exc:
            logger.warning("Redis set failed for key=%s; falling back to memory: %s", key, exc)
            await self._fallback.set(key, value, ttl)

    async def delete(self, key: str) -> None:
        await self._fallback.delete(key)
        try:
            await self._client.delete(key)
        except Exception as exc:
            logger.warning("Redis delete failed for key=%s: %s", key, exc)

    async def _unlink_batch(self, batch: list[str]) -> int:
        pipe = self._client.pipeline(transaction=False)
        if hasattr(pipe, "unlink"):
            pipe.unlink(*batch)
        else:
            pipe.delete(*batch)
        results = await pipe.execute()
        removed = 0
        for res in results or []:
            if isinstance(res, int):
                removed += res
        return removed

    async def delete_prefix(self, prefix: str) -> int:
        try:
            removed = 0
            batch: list[str] = []
            async for key in self._client.scan_iter(match=f"{prefix}*", count=200):
                key_str = key.decode("utf-8") if isinstance(key, (bytes, bytearray)) else str(key)
                batch.append(key_str)
                if len(batch) >= 200:
                    removed += await self._unlink_batch(batch)
                    batch.clear()
            if batch:
                removed += await self._unlink_batch(batch)
            await self._fallback.delete_prefix(prefix)
            return removed
        except Exception as exc:
            logger.warning("Redis delete_prefix failed for prefix=%s; falling back to memory: %s", prefix, exc)
            return await self._fallback.delete_prefix(prefix)

    async def pop_once(self, key: str) -> Optional[Any]:
        try:
            if hasattr(self._client, "getdel"):
                try:
                    raw = await self._client.getdel(key)
                except Exception as exc:
                    msg = str(exc).lower()
                    if "unknown command" in msg or "err unknown" in msg:
                        raw = await self._client.eval(_POP_ONCE_LUA, 1, key)
                    else:
                        raise
            else:
                raw = await self._client.eval(_POP_ONCE_LUA, 1, key)
            decoded = self._decode(raw)
            return None if decoded is _MISSING else decoded
        except Exception as exc:
            logger.warning("Redis pop_once failing closed for key=%s: %s", key, exc)
            return None

    async def singleflight(
        self,
        key: str,
        ttl_seconds: float,
        loader: Callable[[], Awaitable[T]],
    ) -> T:
        cached = await self._get_raw(key)
        if cached is not _MISSING:
            return cached

        inflight = self._inflight.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        fut.add_done_callback(_consume_future_exception)
        self._inflight[key] = fut
        try:
            value = await loader()
            await self.set(key, value, ttl_seconds)
        except BaseException as exc:
            self._inflight.pop(key, None)
            if not fut.done():
                fut.set_exception(exc)
            raise
        else:
            self._inflight.pop(key, None)
            if not fut.done():
                fut.set_result(value)
            return value


_CACHE_SINGLETON: Optional[CacheBackend] = None


def get_cache() -> CacheBackend:
    """Return the process-wide CacheBackend singleton (Redis when REDIS_URL is configured, else in-memory)."""
    global _CACHE_SINGLETON
    if _CACHE_SINGLETON is not None:
        return _CACHE_SINGLETON

    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-not-found]

            client = aioredis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
            _CACHE_SINGLETON = RedisCacheBackend(client)
            return _CACHE_SINGLETON
        except Exception as exc:
            logger.warning("Unable to initialize RedisCacheBackend from REDIS_URL; using InMemoryCacheBackend: %s", exc)

    _CACHE_SINGLETON = InMemoryCacheBackend()
    return _CACHE_SINGLETON


def reset_cache_for_tests() -> None:
    """Reset the singleton cache backend for isolated tests."""
    global _CACHE_SINGLETON
    prev = _CACHE_SINGLETON
    _CACHE_SINGLETON = None
    if isinstance(prev, InMemoryCacheBackend):
        prev._entries.clear()
        prev._inflight.clear()
    elif isinstance(prev, RedisCacheBackend):
        prev._fallback._entries.clear()
        prev._fallback._inflight.clear()
        prev._inflight.clear()
