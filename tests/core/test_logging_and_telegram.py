import json
import logging

import httpx
import pytest

from app.core import logging as app_logging
from app.core.config import settings
from app.integrations.telegram import client as tg_client
from app.integrations.telegram import handlers as tg_handlers
from app.integrations.telegram.client import TelegramNotifier, Topic
from app.shared.events import OrderPlaced

pytestmark = pytest.mark.anyio


def format_record(**kwargs) -> dict:
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, kwargs.pop("msg"), None, kwargs.pop("exc_info", None))
    for key, value in kwargs.items():
        setattr(record, key, value)
    app_logging.RedactingFilter().filter(record)
    return json.loads(app_logging.JsonFormatter().format(record))


def test_json_line_has_fields_and_redacts_secrets() -> None:
    data = format_record(
        msg="login Authorization: Bearer abc.def.ghi password=hunter2 via https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWX/sendMessage",
        order_id=5, refresh_token="abc", payload={"password": "x", "ok": 1},
    )
    assert data["level"] == "INFO" and data["logger"] == "app.test" and data["order_id"] == 5
    assert "hunter2" not in data["msg"] and "ABCDEFGHIJKLMNOPQRSTUVWX" not in data["msg"] and "abc.def" not in data["msg"]
    assert data["refresh_token"] == "[redacted]" and data["payload"] == {"password": "[redacted]", "ok": 1}


def test_exception_stack_is_logged_and_redacted() -> None:
    try:
        raise ValueError("bad token=sekrit")
    except ValueError:
        import sys

        data = format_record(msg="boom", exc_info=sys.exc_info())
    assert data["exc_type"] == "ValueError" and "Traceback" in data["stack"] and "sekrit" not in data["stack"]


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch):
    sent: list[dict] = []

    class FakeClient:
        def __init__(self, *a, **k) -> None: ...
        async def post(self, url: str, json: dict) -> httpx.Response:
            sent.append({"url": url, **json})
            return httpx.Response(200, json={"ok": True})
        async def aclose(self) -> None: ...

    monkeypatch.setattr(tg_client.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setattr(settings, "TELEGRAM_TOPIC_ID_ORDERS", 11)
    monkeypatch.setattr(settings, "TELEGRAM_TOPIC_ID_ALERTS", 22)
    notifier = TelegramNotifier()
    tg_client.set_notifier(notifier)
    yield notifier, sent
    tg_client.set_notifier(TelegramNotifier())


async def test_order_placed_goes_to_orders_topic_with_totals_per_currency(telegram) -> None:
    notifier, sent = telegram
    await tg_handlers.on_order_placed(OrderPlaced(order_id=7, user_id=1, total="1,000.00 SYP، 5.00 USD", items_count=2, customer_name="Sara", delivery_method_name="Home"))
    await notifier.close()
    assert len(sent) == 1 and sent[0]["message_thread_id"] == 11 and sent[0]["chat_id"] == "-100"
    text = sent[0]["text"]
    assert "#7" in text and "pending" in text and "Sara" in text and "Home" in text
    assert "• 1,000.00 SYP\n• 5.00 USD" in text  # one line per currency, never summed


async def test_missing_topic_uses_general_and_missing_config_does_nothing(telegram, monkeypatch: pytest.MonkeyPatch) -> None:
    notifier, sent = telegram
    monkeypatch.setattr(settings, "TELEGRAM_TOPIC_ID_ORDERS", None)
    notifier.send(Topic.ORDERS, "x")
    await notifier.close()
    assert "message_thread_id" not in sent[0]
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", None)
    notifier.send(Topic.ORDERS, "y")
    await notifier.close()
    assert len(sent) == 1


async def test_failures_open_the_circuit_and_never_raise(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    class Dead:
        def __init__(self, *a, **k) -> None: ...
        async def post(self, url: str, json: dict):
            raise httpx.ConnectError("boom " + url)
        async def aclose(self) -> None: ...

    monkeypatch.setattr(tg_client.httpx, "AsyncClient", Dead)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123:secrettoken")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "-100")
    notifier = TelegramNotifier()
    with caplog.at_level(logging.WARNING, logger="app.telegram"):
        for _ in range(3):
            notifier.send(Topic.ORDERS, "x")
            await notifier.close()
    assert notifier._open_until > 0
    assert "secrettoken" not in caplog.text


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def alerts(telegram):
    notifier, sent = telegram
    clock, out = Clock(), []
    aggregator = tg_handlers.AlertAggregator(out.append, clock)
    tg_handlers.set_aggregator(aggregator)
    yield aggregator, clock, out, tg_handlers.TelegramAlertHandler()
    tg_handlers.set_aggregator(tg_handlers.AlertAggregator(tg_handlers._send_alert))


def _record(level: int, lineno: int = 1, **extra) -> logging.LogRecord:
    record = logging.LogRecord("app.x", level, "f.py", lineno, "failed", None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_only_critical_or_flagged_records_alert(alerts) -> None:
    _, _, out, handler = alerts
    handler.emit(_record(logging.WARNING))
    handler.emit(_record(logging.ERROR))  # routine error: not forwarded
    assert out == []
    handler.emit(_record(logging.ERROR, alert=True, lineno=2))  # unexpected 500
    handler.emit(_record(logging.CRITICAL, lineno=3))
    assert len(out) == 2


def test_repeats_collapse_into_one_message_with_counter(alerts) -> None:
    aggregator, clock, out, handler = alerts
    for _ in range(14):
        handler.emit(_record(logging.CRITICAL))
        clock.now += 10
    assert len(out) == 1  # only the first went out
    clock.now += 300
    aggregator.flush()
    assert len(out) == 2 and "happened 14 times in the last 5 minutes" in out[1]
    handler.emit(_record(logging.CRITICAL))  # a new window starts: sent again
    assert len(out) == 3


def test_single_occurrence_gets_no_summary(alerts) -> None:
    aggregator, clock, out, handler = alerts
    handler.emit(_record(logging.CRITICAL))
    clock.now += 301
    aggregator.flush()
    assert len(out) == 1


def test_different_problems_are_separate_and_alert_key_groups(alerts) -> None:
    _, _, out, handler = alerts
    handler.emit(_record(logging.CRITICAL, lineno=1))
    handler.emit(_record(logging.CRITICAL, lineno=2))
    handler.emit(_record(logging.CRITICAL, lineno=3, alert_key="db"))
    handler.emit(_record(logging.CRITICAL, lineno=4, alert_key="db"))  # same key: collapsed
    assert len(out) == 3


def test_global_cap_ten_per_minute_then_one_overflow_line(alerts) -> None:
    aggregator, clock, out, handler = alerts
    for i in range(15):
        handler.emit(_record(logging.CRITICAL, lineno=100 + i))
    assert len(out) == 10
    clock.now += 61
    aggregator.flush()
    assert len(out) == 11 and "5 more alerts were suppressed" in out[-1]


async def test_alert_goes_to_alerts_topic_and_ignores_telegram_logger(telegram) -> None:
    notifier, sent = telegram
    tg_handlers.set_aggregator(tg_handlers.AlertAggregator(tg_handlers._send_alert, Clock()))
    handler = tg_handlers.TelegramAlertHandler()
    handler.emit(_record(logging.CRITICAL))
    telegram_record = _record(logging.CRITICAL, lineno=9)
    telegram_record.name = "app.telegram"
    handler.emit(telegram_record)
    await notifier.close()
    assert [s["message_thread_id"] for s in sent] == [22]
    tg_handlers.set_aggregator(tg_handlers.AlertAggregator(tg_handlers._send_alert))


async def test_worker_job_critical_after_three_failures(caplog: pytest.LogCaptureFixture) -> None:
    from app.workers.runner import Job, Worker

    async def boom() -> None:
        raise RuntimeError("x")

    job = Job("j", 1, boom)
    worker = Worker([job])
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        for _ in range(3):
            await worker.run_job(job)
    assert [r.levelno for r in caplog.records] == [logging.ERROR, logging.ERROR, logging.CRITICAL]


async def test_failed_order_event_handler_is_critical(caplog: pytest.LogCaptureFixture) -> None:
    from app.shared import events

    async def broken(event) -> None:
        raise RuntimeError("x")

    events.subscribe(OrderPlaced, broken)
    try:
        with caplog.at_level(logging.ERROR, logger="app.events"):
            await events.dispatch(OrderPlaced(order_id=1, user_id=1, total="1 SYP"))
    finally:
        events.unsubscribe(broken)
    assert any(r.levelno == logging.CRITICAL and r.exc_info for r in caplog.records)


async def test_unexpected_500_alerts_but_business_errors_do_not_and_dead_telegram_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.core.errors import register_exception_handlers
    from app.shared.exceptions import ErrorCode, NotFound

    class Dead:
        def __init__(self, *a, **k) -> None: ...
        async def post(self, url: str, json: dict):
            raise httpx.ConnectError("unreachable")
        async def aclose(self) -> None: ...

    monkeypatch.setattr(tg_client.httpx, "AsyncClient", Dead)
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setattr(settings, "TELEGRAM_CHAT_ID", "-100")
    notifier = TelegramNotifier()
    tg_client.set_notifier(notifier)
    out: list[str] = []
    tg_handlers.set_aggregator(tg_handlers.AlertAggregator(out.append, Clock()))
    handler = tg_handlers.TelegramAlertHandler()
    logging.getLogger().addHandler(handler)
    try:
        app = FastAPI()
        register_exception_handlers(app)

        @app.get("/boom")
        async def boom() -> None:
            raise RuntimeError("x")

        @app.get("/missing")
        async def missing() -> None:
            raise NotFound(ErrorCode.ADDRESS_NOT_FOUND)

        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as c:
            assert (await c.get("/missing")).status_code == 404
            assert out == []  # a business-rule rejection is not an alert
            assert (await c.get("/boom")).status_code == 500  # generic 500, Telegram or not
            assert len(out) == 1 and "RuntimeError" in out[0]
        notifier.send(Topic.ALERTS, "x")
        await notifier.close()  # unreachable Telegram: no exception anywhere
    finally:
        logging.getLogger().removeHandler(handler)
        tg_handlers.set_aggregator(tg_handlers.AlertAggregator(tg_handlers._send_alert))
        tg_client.set_notifier(TelegramNotifier())


async def test_access_log_is_a_json_line_with_request_fields(client, base_categories, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="app.access"):
        await client.get("/api/v1/categories", headers={"X-Request-ID": "req-json"})
    record = next(r for r in caplog.records if r.name == "app.access")
    data = json.loads(app_logging.JsonFormatter().format(record))
    assert data["logger"] == "app.access" and data["method"] == "GET" and data["status"] == 200
    assert data["request_id"] == "req-json" and data["duration_ms"] >= 0 and data["path"] == "/api/v1/categories"
