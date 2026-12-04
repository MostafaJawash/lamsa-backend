"""Structured logging: one JSON object per line on stdout.

Where logs go: stdout only. The API runs as plain Uvicorn processes behind Nginx (no container
image), so the process manager (systemd/journald or similar) collects stdout and owns rotation.

Levels: DEBUG details for development; INFO normal events (requests, orders, logins); WARNING
degraded but handled (slow request, cache down, deadlock retried); ERROR a request or job failed
(always with the stack trace); CRITICAL the service cannot do its job (these go to Telegram).

Nothing sensitive is logged: `RedactingFilter` masks secret-looking values (Bearer / Telegram bot
tokens, JWTs, password=..., token=...) in every message and extra field. Log ids and statuses, never
bodies, passwords, tokens, phone numbers or addresses; the filter is a safety net, not a licence.
"""

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings

# Attributes every LogRecord has: anything else on a record came from `extra=` and is a field.
_STANDARD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}
_SENSITIVE_KEYS = re.compile(r"pass(word)?|secret|token|authorization|api[_-]?key|cookie|credential", re.I)
_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"\bbot\d{3,}:[A-Za-z0-9_-]{20,}"), "bot[redacted]"),  # Telegram URLs
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), "[jwt redacted]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)(\s*[=:]\s*)[^\s,;&\"'}]+"), r"\1\2[redacted]"),
)
REDACTED = "[redacted]"


def redact_text(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_value(key: str, value: Any) -> Any:
    if _SENSITIVE_KEYS.search(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(key, v) for v in value]
    return value


class ContextFilter(logging.Filter):
    """Adds the current request id to every record (the realtime/request work already sets it)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            from app.core.middleware import request_id_var

            request_id = request_id_var.get()
            if request_id:
                record.request_id = request_id
        return True


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not lose the record
            message = str(record.msg)
        record.msg, record.args = redact_text(message), None
        for key in set(record.__dict__) - _STANDARD:
            setattr(record, key, redact_value(key, getattr(record, key)))
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD:
                data[key] = value
        if record.exc_info:
            # The stack trace can quote values of the failing call; mask them like any message.
            data["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            data["stack"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(data, default=str, ensure_ascii=False, separators=(",", ":"))


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        extras = {k: v for k, v in record.__dict__.items() if k not in _STANDARD}
        return redact_text(f"{text} {json.dumps(extras, default=str, ensure_ascii=False)}") if extras else redact_text(text)


def configure_logging() -> None:
    """Install the one stdout handler on the root logger (idempotent). Called by the API and by
    the worker process before anything logs."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_lamsa", False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler._lamsa = True  # type: ignore[attr-defined]
    handler.setFormatter(JsonFormatter() if settings.LOG_FORMAT == "json" else TextFormatter())
    handler.addFilter(ContextFilter())
    handler.addFilter(RedactingFilter())
    root.addHandler(handler)
    root.setLevel(settings.LOG_LEVEL)

    # Uvicorn installs its own plain-text handlers and does not propagate. Route its records
    # through ours; the access log is written by RequestContextMiddleware (with more fields).
    for name in ("uvicorn", "uvicorn.error"):
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False

    # httpx logs every request URL at INFO, and Telegram's URL contains the bot token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
