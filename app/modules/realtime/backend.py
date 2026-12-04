"""Storage and fan-out behind the realtime hub: tickets, a tiny rate counter, pub/sub.

Two implementations with the same behaviour:

- ValkeyRealtimeBackend: the production one. Tickets are single-use through an atomic GETDEL, so
  they work across API workers; PUBLISH/SUBSCRIBE carries events to every worker.
- MemoryRealtimeBackend: one process only (CACHE_ENABLED=false, tests). Publishing calls the
  attached sink directly.

Pub/sub is fire-and-forget: a worker that is disconnected from Valkey misses events. When its
subscription comes back, `on_resync` fires so the hub can tell its clients to refetch.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

logger = logging.getLogger("app.realtime")

OnMessage = Callable[[str], Awaitable[None]]
OnResync = Callable[[], Awaitable[None]]

RESUBSCRIBE_MIN_S = 1.0
RESUBSCRIBE_MAX_S = 5.0
WARN_EVERY_S = 60.0


class RealtimeBackend(Protocol):
    def attach(self, on_message: OnMessage, on_resync: OnResync) -> None: ...
    async def put(self, key: str, value: str, ttl_seconds: int) -> None: ...
    async def take(self, key: str) -> str | None: ...
    async def incr(self, key: str, ttl_seconds: int) -> int: ...
    async def publish(self, channel: str, text: str) -> None: ...
    async def run(self, channel: str) -> None: ...
    async def close(self) -> None: ...


class MemoryRealtimeBackend:
    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self.now = now
        self.values: dict[str, tuple[str, float]] = {}
        self.counters: dict[str, tuple[int, float]] = {}
        self.fail = False  # tests: simulate a dead Valkey
        self.published: list[str] = []
        self._on_message: OnMessage | None = None
        self._on_resync: OnResync | None = None

    def attach(self, on_message: OnMessage, on_resync: OnResync) -> None:
        self._on_message = on_message
        self._on_resync = on_resync

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("realtime backend down (simulated)")

    async def put(self, key: str, value: str, ttl_seconds: int) -> None:
        self._check()
        self.values[key] = (value, self.now() + ttl_seconds)

    async def take(self, key: str) -> str | None:
        self._check()
        item = self.values.pop(key, None)  # no await between pop and return: atomic
        if item is None or item[1] <= self.now():
            return None
        return item[0]

    async def incr(self, key: str, ttl_seconds: int) -> int:
        self._check()
        count, expires = self.counters.get(key, (0, 0.0))
        if expires <= self.now():
            count, expires = 0, self.now() + ttl_seconds
        self.counters[key] = (count + 1, expires)
        return count + 1

    async def publish(self, channel: str, text: str) -> None:
        self._check()
        self.published.append(text)
        if self._on_message is not None:
            await self._on_message(text)

    async def run(self, channel: str) -> None:
        await asyncio.Event().wait()

    async def close(self) -> None:
        return None


class ValkeyRealtimeBackend:
    """Two redis-py clients: one for commands (short timeouts) and one for the subscription
    (no read timeout: it waits for messages; a health check detects dead connections)."""

    def __init__(self, url: str, timeout_ms: int) -> None:
        from redis.asyncio import BlockingConnectionPool, Redis

        timeout = timeout_ms / 1000
        # Blocking pool: a burst waits (up to the timeout) for a free connection instead of
        # failing with "Too many connections" (same reasoning as app/core/cache.py).
        pool = BlockingConnectionPool.from_url(
            url, max_connections=16, timeout=timeout, socket_timeout=timeout, socket_connect_timeout=timeout
        )
        self.commands = Redis(connection_pool=pool)
        self.subscriber = Redis.from_url(
            url, socket_timeout=None, socket_connect_timeout=timeout, health_check_interval=15
        )
        self._on_message: OnMessage | None = None
        self._on_resync: OnResync | None = None
        self._last_warning = -WARN_EVERY_S

    def attach(self, on_message: OnMessage, on_resync: OnResync) -> None:
        self._on_message = on_message
        self._on_resync = on_resync

    async def put(self, key: str, value: str, ttl_seconds: int) -> None:
        await self.commands.set(key, value, ex=ttl_seconds)

    async def take(self, key: str) -> str | None:
        value = await self.commands.getdel(key)  # atomic: only one redeemer can ever get it
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    async def incr(self, key: str, ttl_seconds: int) -> int:
        count = int(await self.commands.incr(key))
        if count == 1:
            await self.commands.expire(key, ttl_seconds)
        return count

    async def publish(self, channel: str, text: str) -> None:
        await self.commands.publish(channel, text)

    async def run(self, channel: str) -> None:
        """Subscribe forever, reconnecting with a short backoff. After a reconnect (not the
        first connect) the hub is told to resync its clients: events in the gap are lost."""
        delay = RESUBSCRIBE_MIN_S
        connected_before = False
        while True:
            pubsub = self.subscriber.pubsub()
            try:
                await pubsub.subscribe(channel)
                if connected_before and self._on_resync is not None:
                    await self._on_resync()
                connected_before = True
                delay = RESUBSCRIBE_MIN_S
                async for message in pubsub.listen():
                    if message.get("type") == "message" and self._on_message is not None:
                        data = message["data"]
                        await self._on_message(data.decode() if isinstance(data, bytes) else str(data))
                raise ConnectionError("subscription ended")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the subscriber alive whatever happens
                now = time.monotonic()
                if now - self._last_warning >= WARN_EVERY_S:
                    self._last_warning = now
                    logger.warning("Realtime subscription lost, retrying in %.0f s: %r", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, RESUBSCRIBE_MAX_S)
            finally:
                try:
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass

    async def close(self) -> None:
        for client in (self.commands, self.subscriber):
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass
