"""Structured logging setup. A key=value formatter (not bare `print`, not raw
JSON) — greppable in a terminal during development, easy to switch to a JSON
formatter later without touching call sites, since every log call still goes
through the standard `logging` module."""

from __future__ import annotations

import contextvars
import logging
import sys

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_FORMAT = (
    "ts=%(asctime)s level=%(levelname)s logger=%(name)s "
    "request_id=%(request_id)s msg=%(message)s"
)


class _RequestIdFilter(logging.Filter):
    """Stamps every log record with the current request's id, read from a
    contextvar set by the request-logging middleware. Propagates correctly
    across `await` boundaries within one request's async task; defaults to
    "-" for log calls made outside a request context (e.g. startup)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler.addFilter(_RequestIdFilter())

    root = logging.getLogger()
    root.setLevel(level.upper())
    root.handlers = [handler]
