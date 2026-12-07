"""Domain events and log records -> Telegram. Nothing here can break a request: every entry point
swallows its own errors, and sending is a background task (see client.py).

- New order (OrderPlaced, after the commit) -> the orders topic: order id, status, customer name,
  item count, delivery method / pickup and the totals, one line per currency (never summed).
  Never phone, address or payment details.
- Critical alerts -> the alerts topic, by `TelegramAlertHandler` (a log handler on the root logger).
  Only CRITICAL records and records flagged `extra={"alert": True}` (unexpected 500s) qualify;
  routine ERRORs, validation failures and business-rule rejections never do. See ALERT_CONDITIONS.
"""

import asyncio
import html
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from app.integrations.telegram.client import Topic, get_notifier
from app.shared.events import DomainEvent, OrderPlaced, subscribe, unsubscribe

# What reaches the alerts topic (the only places that log CRITICAL, plus unexpected 500s):
ALERT_CONDITIONS = (
    "unhandled exception / unexpected 500 (app/core/errors.py)",
    "stock deduction touching an unexpected row count (app/modules/orders/stock.py)",
    "a worker job failing 3 runs in a row (app/workers/runner.py)",
    "database unreachable at startup or in /health (app/main.py)",
    "an order event handler failing after the order was committed (app/shared/events)",
    "the OTP channel failing to send, or reported down by the 60 s health check (app/modules/phone_verification)",
    "the OTP global send cap being reached, a sign of abuse (app/modules/phone_verification/service.py)",
)

ALERT_WINDOW_S = 300.0  # identical alerts inside this window collapse into one message + a counter
ALERTS_PER_MINUTE = 10  # global cap over all alerts


# ------------------------------------------------------------------------------ new orders


async def on_order_placed(event: DomainEvent) -> None:
    assert isinstance(event, OrderPlaced)
    notifier = get_notifier()
    if not notifier.enabled:
        return
    delivery = "استلام من المتجر" if event.is_pickup else "توصيل"
    method = f" ({html.escape(event.delivery_method_name)})" if event.delivery_method_name else ""
    # event.total is "<amount> SYP، <amount> USD": one line per currency, never summed.
    totals = "\n".join(f"• {html.escape(part.strip())}" for part in event.total.split("،") if part.strip())
    customer = f"الزبون: {html.escape(event.customer_name)}\n" if event.customer_name else ""
    notifier.send(Topic.ORDERS, (
        f"🛒 <b>طلب جديد #{event.order_id}</b>\n"
        f"الحالة: قيد الانتظار (pending)\n"
        f"{customer}"
        f"عدد القطع: {event.items_count}\n"
        f"{delivery}{method}\n"
        f"المجموع:\n{totals}"
    ))


# -------------------------------------------------------------------------- critical alerts


@dataclass
class _Entry:
    started: float
    title: str
    suppressed: int = 0


class AlertAggregator:
    """First occurrence of a problem is sent at once; identical ones inside ALERT_WINDOW_S are only
    counted, and when the window ends one summary says how many times it happened. At most
    ALERTS_PER_MINUTE messages go out in total; the overflow is announced in a single line.
    `clock` is injectable for tests; `flush()` also runs from a timer, so summaries are not
    delayed until the next alert."""

    def __init__(
        self, send: Callable[[str], None], clock: Callable[[], float] = time.monotonic,
        window: float = ALERT_WINDOW_S, per_minute: int = ALERTS_PER_MINUTE,
    ) -> None:
        self._send, self._clock, self.window, self.per_minute = send, clock, window, per_minute
        self._entries: dict[str, _Entry] = {}
        self._sent: deque[float] = deque()
        self._overflow = 0
        self._timer: asyncio.TimerHandle | None = None

    def _slot(self, now: float) -> bool:
        while self._sent and now - self._sent[0] >= 60:
            self._sent.popleft()
        if len(self._sent) >= self.per_minute:
            return False
        self._sent.append(now)
        return True

    def submit(self, key: str, title: str, text: str) -> None:
        now = self._clock()
        self.flush()
        entry = self._entries.get(key)
        if entry is not None:
            entry.suppressed += 1
            return
        self._entries[key] = _Entry(now, title)
        if self._slot(now):
            self._send(text)
        else:
            self._overflow += 1
        self._arm_timer()

    def flush(self) -> None:
        now = self._clock()
        for key, entry in list(self._entries.items()):
            if now - entry.started < self.window:
                continue
            del self._entries[key]
            if entry.suppressed:
                total = entry.suppressed + 1
                text = f"🔁 {entry.title}\nhappened {total} times in the last {self.window / 60:g} minutes"
                if self._slot(now):
                    self._send(text)
                else:
                    self._overflow += 1
        if self._overflow and self._slot(now):
            self._send(f"⚠️ {self._overflow} more alerts were suppressed (limit {self.per_minute} per minute)")
            self._overflow = 0
        if self._entries or self._overflow:
            self._arm_timer()

    def _arm_timer(self) -> None:
        if self._timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: the next submit() flushes instead

        def fire() -> None:
            self._timer = None
            try:
                self.flush()
            except Exception:  # noqa: BLE001
                pass

        self._timer = loop.call_later(self.window / 4, fire)


def _send_alert(text: str) -> None:
    get_notifier().send(Topic.ALERTS, text)


_aggregator = AlertAggregator(_send_alert)


def get_aggregator() -> AlertAggregator:
    return _aggregator


def set_aggregator(aggregator: AlertAggregator) -> None:
    """Tests: install an aggregator with a fake clock."""
    global _aggregator
    _aggregator = aggregator


class TelegramAlertHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith("app.telegram"):
                return  # never alert about the alerting itself
            if record.levelno < logging.CRITICAL and not getattr(record, "alert", False):
                return
            if not get_notifier().enabled:
                return
            exc_type = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
            key = str(getattr(record, "alert_key", None) or f"{record.name}:{record.pathname}:{record.lineno}:{exc_type}")
            title = f"<b>{html.escape(record.levelname)}</b> — {html.escape(record.name)}\n{html.escape(record.getMessage()[:300])}"
            lines = [f"🚨 {title}"]
            if exc_type:
                lines.append(f"Exception: {html.escape(exc_type)}")
            request_id = getattr(record, "request_id", None)
            if request_id:
                lines.append(f"Request: <code>{html.escape(str(request_id))}</code>")
            _aggregator.submit(key, title, "\n".join(lines))  # message already redacted by the log filter
        except Exception:  # noqa: BLE001 - a logging handler must never raise
            pass


def register() -> None:
    """Subscribe the handlers and attach the alert log handler (idempotent)."""
    unsubscribe(on_order_placed)
    subscribe(OrderPlaced, on_order_placed)
    root = logging.getLogger()
    if not any(isinstance(h, TelegramAlertHandler) for h in root.handlers):
        from app.core.logging import RedactingFilter

        handler = TelegramAlertHandler(level=logging.NOTSET)
        handler.addFilter(RedactingFilter())
        root.addHandler(handler)
