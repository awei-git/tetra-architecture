"""Keep API keys out of logs.

The data clients (FRED, Polygon, Finnhub, Alpha Vantage) pass their key as a query parameter,
and httpx logs every request URL at INFO. On the first workbench run (2026-11-30) that put the
FRED key into the stage log 150 times.
"""
from __future__ import annotations

import logging
import re

_KEY_PARAM = re.compile(r"(?i)\b(api_?key|token|access_token)=[^&\s\"']+")


def redact(text: str) -> str:
    return _KEY_PARAM.sub(lambda m: m.group(1) + "=REDACTED", text)


class RedactKeys(logging.Filter):
    """Rewrites key=value query parameters in a record's final message."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, None
        return True


def quiet_http_clients() -> None:
    """Request lines from httpx/httpcore carry the full URL: warnings and errors only."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def install() -> None:
    """Call after logging is configured: silences request lines and redacts on every root handler."""
    quiet_http_clients()
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, RedactKeys) for f in handler.filters):
            handler.addFilter(RedactKeys())
