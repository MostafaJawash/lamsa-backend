"""Telegram notifications: one forum-mode group, messages routed to a topic (message_thread_id).

Same philosophy as the cache (app/core/cache.py): optional, short timeout, circuit breaker, and it
never breaks the request flow. Without TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID every call is a no-op.
`send()` only schedules the HTTP call in the background and returns at once, so a slow or dead
Telegram costs the caller nothing. Failures are logged (never with the token: httpx's URL contains it).
"""

import asyncio
import logging
import time
from enum import Enum

import httpx

from app.core.config import settings

logger = logging.getLogger("app.telegram")

API_URL = "https://api.telegram.org/bot{token}/sendMessage"
MAX_TEXT = 4000  # Telegram's limit is 4096
MAX_PENDING = 50  # beyond this, messages are dropped rather than piling up
FAILURES_TO_OPEN = 3
CIRCUIT_OPEN_S = 30.0
WARN_EVERY_S = 60.0


class Topic(Enum):
    ORDERS = "orders"
    ALERTS = "alerts"


def topic_id(topic: Topic) -> int | None:
    return settings.TELEGRAM_TOPIC_ID_ORDERS if topic is Topic.ORDERS else settings.TELEGRAM_TOPIC_ID_ALERTS


class TelegramNotifier:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._failures = 0
        self._open_until = 0.0
        self._last_warning = -WARN_EVERY_S

    @property
    def enabled(self) -> bool:
        return settings.telegram_enabled

    def send(self, topic: Topic, text: str) -> None:
        """Fire and forget. HTML parse mode: escape dynamic values with html.escape()."""
        if not self.enabled or time.monotonic() < self._open_until or len(self._tasks) >= MAX_PENDING:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._post(topic, text[:MAX_TEXT]))
        except RuntimeError:  # no running loop (sync context): nothing to do
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _post(self, topic: Topic, text: str) -> None:
        payload: dict[str, object] = {
            "chat_id": settings.TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        thread = topic_id(topic)
        if thread is not None:  # no topic configured: the General topic
            payload["message_thread_id"] = thread
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=settings.TELEGRAM_TIMEOUT_SECONDS)
            response = await self._client.post(API_URL.format(token=settings.TELEGRAM_BOT_TOKEN), json=payload)
            if response.status_code != 200:
                description = ""
                try:
                    description = str(response.json().get("description", ""))[:200]
                except Exception:  # noqa: BLE001
                    pass
                self._failed(topic, f"HTTP {response.status_code} {description}".strip())
                return
            self._failures = 0
        except Exception as exc:  # noqa: BLE001 - Telegram must never break anything
            self._failed(topic, type(exc).__name__)  # not str(exc): it can contain the URL with the token

    def _failed(self, topic: Topic, reason: str) -> None:
        self._failures += 1
        now = time.monotonic()
        if self._failures >= FAILURES_TO_OPEN:
            self._failures = 0
            self._open_until = now + CIRCUIT_OPEN_S
        if now - self._last_warning >= WARN_EVERY_S:
            self._last_warning = now
            # WARNING, and the alert handler ignores this logger (no alert loop).
            logger.warning("Telegram message not sent (topic %s): %s", topic.value, reason)

    async def close(self) -> None:
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=settings.TELEGRAM_TIMEOUT_SECONDS)
        if self._client is not None:
            await self._client.aclose()
            self._client = None


_notifier = TelegramNotifier()


def get_notifier() -> TelegramNotifier:
    return _notifier


def set_notifier(notifier: TelegramNotifier) -> None:
    """Tests."""
    global _notifier
    _notifier = notifier
