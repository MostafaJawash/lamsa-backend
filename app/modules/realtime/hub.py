"""The realtime hub of this process: tickets, publishing and local delivery.

Event path: domain event -> handler -> hub.publish() -> Valkey channel -> EVERY worker's
subscriber -> hub.on_bus_message() -> this worker's connections. If publishing fails (Valkey
down) the message is delivered to this worker's own connections directly, so the failure
degrades to "same worker only" and never to an error response.
"""

import asyncio
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass

from app.core.config import settings
from app.modules.realtime import payloads
from app.modules.realtime.backend import (
    MemoryRealtimeBackend,
    RealtimeBackend,
    ValkeyRealtimeBackend,
)
from app.modules.realtime.manager import ConnectionManager, parse_bus_message
from app.shared.exceptions import ErrorCode, ServiceBusy, TooManyRequests

logger = logging.getLogger("app.realtime")

TICKET_BYTES = 32
CIRCUIT_OPEN_S = 5.0
FAILURES_TO_OPEN = 3
WARN_EVERY_S = 60.0


@dataclass(frozen=True)
class Ticket:
    user_id: int
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def ticket_key(prefix: str, ticket: str) -> str:
    """Only the SHA-256 of a ticket is stored, like refresh tokens."""
    return f"{prefix}rt:ticket:{hashlib.sha256(ticket.encode()).hexdigest()}"


class RealtimeHub:
    def __init__(self, backend: RealtimeBackend, prefix: str = "lamsa:", channel: str | None = None) -> None:
        self.backend = backend
        self.prefix = prefix
        self.channel = channel or f"{prefix}rt"
        self.manager = ConnectionManager(settings.REALTIME_MAX_CONNECTIONS_PER_USER)
        self._task: asyncio.Task[None] | None = None
        self._open_until = 0.0
        self._failures = 0
        self._last_warning = -WARN_EVERY_S
        backend.attach(self.on_bus_message, self.on_resync)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.backend.run(self.channel))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.backend.close()

    # -------------------------------------------------------------------- tickets

    async def issue_ticket(self, user_id: int, role: str) -> str:
        """A single-use ticket valid REALTIME_TICKET_TTL_SECONDS. 429 beyond the per-user rate,
        503 when the shared store is unavailable (a ticket cannot be single-use without it)."""
        try:
            used = await self.backend.incr(f"{self.prefix}rt:rate:{user_id}", 60)
            if used > settings.REALTIME_TICKETS_PER_MINUTE:
                raise TooManyRequests(ErrorCode.TOO_MANY_ATTEMPTS, retry_after=30)
            ticket = secrets.token_urlsafe(TICKET_BYTES)
            await self.backend.put(
                ticket_key(self.prefix, ticket), json.dumps({"u": user_id, "r": role}),
                settings.REALTIME_TICKET_TTL_SECONDS,
            )
        except TooManyRequests:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn("Realtime ticket store unavailable", exc)
            raise ServiceBusy(retry_after=5) from exc
        return ticket

    async def redeem_ticket(self, ticket: str) -> Ticket | None:
        """The ticket's owner, or None for an unknown, expired or already used ticket.
        Raises when the store is unavailable (the caller closes with 1013)."""
        if not ticket or len(ticket) > 128:
            return None
        raw = await self.backend.take(ticket_key(self.prefix, ticket))
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            return Ticket(user_id=int(data["u"]), role=str(data["r"]))
        except (ValueError, KeyError, TypeError):
            return None

    # ----------------------------------------------------------------- publishing

    @property
    def circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    def _warn(self, message: str, exc: BaseException) -> None:
        now = time.monotonic()
        if now - self._last_warning >= WARN_EVERY_S:
            self._last_warning = now
            logger.warning("%s: %r", message, exc)

    async def publish(self, text: str) -> None:
        """Send a bus message to every worker; on failure deliver to this worker only. Never raises."""
        if not self.circuit_open:
            try:
                await asyncio.wait_for(
                    self.backend.publish(self.channel, text), settings.REALTIME_PUBLISH_TIMEOUT_MS / 1000
                )
                self._failures = 0
                return
            except Exception as exc:  # noqa: BLE001 - realtime must never break an order request
                self._failures += 1
                if self._failures >= FAILURES_TO_OPEN:
                    self._failures = 0
                    self._open_until = time.monotonic() + CIRCUIT_OPEN_S
                self._warn("Realtime publish failed, delivering to this worker only", exc)
        await self.on_bus_message(text)

    async def on_bus_message(self, raw: str) -> None:
        message = parse_bus_message(raw)
        if message is None:
            return
        admin = message.get("admin")
        owner = message.get("owner")
        self.manager.deliver(
            json.dumps(admin, ensure_ascii=False, separators=(",", ":")) if admin else None,
            message.get("owner_id") if isinstance(message.get("owner_id"), int) else None,
            json.dumps(owner, ensure_ascii=False, separators=(",", ":")) if owner else None,
        )

    async def on_resync(self) -> None:
        """The subscription was down: events may have been missed. Clients refetch."""
        self.manager.broadcast(payloads.control(payloads.RESYNC, reason="subscription_restored"))


# --------------------------------------------------------------------- the instance

_hub: RealtimeHub | None = None


def build_hub() -> RealtimeHub:
    if settings.CACHE_ENABLED:
        backend: RealtimeBackend = ValkeyRealtimeBackend(settings.CACHE_URL, settings.CACHE_TIMEOUT_MS)
    else:
        backend = MemoryRealtimeBackend()
    return RealtimeHub(backend, settings.CACHE_KEY_PREFIX)


def get_hub() -> RealtimeHub:
    global _hub
    if _hub is None:
        _hub = build_hub()
    return _hub


def set_hub(hub: RealtimeHub | None) -> None:
    """Tests: install a hub over MemoryRealtimeBackend (None: build from settings on next use)."""
    global _hub
    _hub = hub


async def start_realtime() -> None:
    if settings.REALTIME_ENABLED:
        get_hub().start()


async def stop_realtime() -> None:
    global _hub
    if _hub is not None:
        await _hub.stop()
        _hub = None
