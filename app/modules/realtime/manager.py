"""The connections of THIS process and who receives what. No I/O: easy to test.

Routing is by identity, never by anything the client says:
- an admin connection receives the admin variant of every order event;
- any other connection receives the owner variant only when its user is the order's owner;
- a connection that is both (an admin who owns the order) gets the admin variant once.

Each connection has a bounded outbox. A client that cannot keep up is closed (1013) instead of
growing memory: it refetches when it reconnects.
"""

import asyncio
import itertools
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("app.realtime")

CLOSE_REAUTH = 4001  # max lifetime reached: get a new ticket and reconnect
CLOSE_UNAUTHORIZED = 4401  # missing, unknown, expired or already used ticket
CLOSE_FORBIDDEN_ORIGIN = 4403  # browser Origin not allowed
CLOSE_REPLACED = 4408  # too many connections for this user: the oldest was closed
CLOSE_MESSAGE_TOO_BIG = 1009
CLOSE_TRY_AGAIN = 1013  # overloaded, or the ticket store is unavailable

_ids = itertools.count(1)


@dataclass(frozen=True)
class CloseRequest:
    code: int
    reason: str = ""


@dataclass(eq=False)
class Connection:
    user_id: int
    is_admin: bool
    queue_size: int = 100
    id: int = field(default_factory=lambda: next(_ids))
    outbox: "asyncio.Queue[str | CloseRequest]" = field(init=False)
    closing: bool = False

    def __post_init__(self) -> None:
        self.outbox = asyncio.Queue(maxsize=self.queue_size)

    def send(self, text: str) -> bool:
        """Queue a message. False (and the connection is told to close) when the client is too slow."""
        if self.closing:
            return False
        try:
            self.outbox.put_nowait(text)
            return True
        except asyncio.QueueFull:
            self.request_close(CLOSE_TRY_AGAIN, "slow consumer")
            return False

    def request_close(self, code: int, reason: str = "") -> None:
        """Drop what is queued and ask the connection's writer to close with this code."""
        if self.closing:
            return
        self.closing = True
        while not self.outbox.empty():
            self.outbox.get_nowait()
        self.outbox.put_nowait(CloseRequest(code, reason))


class ConnectionManager:
    def __init__(self, max_per_user: int = 5) -> None:
        self.max_per_user = max_per_user
        self._by_user: dict[int, list[Connection]] = defaultdict(list)
        self._admins: set[Connection] = set()

    @property
    def count(self) -> int:
        return sum(len(v) for v in self._by_user.values())

    def connections_of(self, user_id: int) -> list[Connection]:
        return list(self._by_user.get(user_id, []))

    def add(self, connection: Connection) -> list[Connection]:
        """Register; closes the user's oldest connections beyond the limit and returns them."""
        mine = self._by_user[connection.user_id]
        evicted: list[Connection] = []
        while len(mine) >= self.max_per_user:
            oldest = mine.pop(0)
            self._admins.discard(oldest)
            oldest.request_close(CLOSE_REPLACED, "too many connections")
            evicted.append(oldest)
        mine.append(connection)
        if connection.is_admin:
            self._admins.add(connection)
        return evicted

    def remove(self, connection: Connection) -> None:
        mine = self._by_user.get(connection.user_id)
        if mine is not None and connection in mine:
            mine.remove(connection)
            if not mine:
                del self._by_user[connection.user_id]
        self._admins.discard(connection)

    def deliver(self, admin_text: str | None, owner_id: int | None, owner_text: str | None) -> int:
        """Send the admin text to every admin connection and the owner text to the owner's other
        connections. Returns how many connections were handed a message."""
        sent = 0
        delivered: set[int] = set()
        if admin_text is not None:
            for connection in list(self._admins):
                delivered.add(connection.id)
                sent += connection.send(admin_text)
        if owner_text is not None and owner_id is not None:
            for connection in list(self._by_user.get(owner_id, [])):
                if connection.id not in delivered:  # an admin owner already got the admin variant
                    sent += connection.send(owner_text)
        return sent

    def broadcast(self, text: str) -> int:
        """Every connection of this process (control messages such as resync)."""
        sent = 0
        for connections in list(self._by_user.values()):
            for connection in list(connections):
                sent += connection.send(text)
        return sent


def parse_bus_message(raw: str) -> dict[str, Any] | None:
    import json

    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
