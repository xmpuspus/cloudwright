"""Structured logging configuration for Cloudwright."""

from __future__ import annotations

import json
import logging
import os
import re

import structlog

_configured = False
_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CLOUDWRIGHT_API_KEY")
_PROXIES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
# An error text can hold only the part of a secret up to one of these, and a log format can escape one of them.
_BREAKS = re.compile(r"""[^!-~]|[#/?"'\\]""")


def _secrets() -> list[str]:
    values = [os.environ.get(name, "") for name in _KEYS]
    for name, value in os.environ.items():
        # Python reads a proxy name in any mix of capitals, and an address without "http://".
        if name.upper() in _PROXIES:
            user_and_password = value.rpartition("@")[0].split("://", 1)[-1]
            values.append(user_and_password.partition(":")[2])
    parts = {part for value in values for part in (value, *_BREAKS.split(value)) if len(part) > 3}
    return sorted(parts, key=len, reverse=True)


def _without(secrets: list[str], value: object) -> object:
    if isinstance(value, dict):
        return {_without(secrets, key): _without(secrets, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without(secrets, item) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[removed]")
    return value


class _Formatter(structlog.stdlib.ProcessorFormatter):
    def format(self, record: logging.LogRecord) -> str:
        return _without(_secrets(), super().format(record))


class _JsonFormatter(structlog.stdlib.ProcessorFormatter):
    def format(self, record: logging.LogRecord) -> str:
        # JSON writes some characters of a secret in another form, so the values change and not the line.
        return json.dumps(_without(_secrets(), json.loads(super().format(record))))


def configure_logging() -> None:
    """Configure structlog for Cloudwright. Call once at startup."""
    global _configured  # noqa: PLW0603
    if _configured:
        return

    log_format = os.environ.get("CLOUDWRIGHT_LOG_FORMAT", "console")

    if log_format == "json":
        formatter_class = _JsonFormatter
        renderers = [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    else:
        formatter_class = _Formatter
        # The default traceback also prints local variables, and one of them can hold a model key.
        renderers = [structlog.dev.ConsoleRenderer(exception_formatter=structlog.dev.plain_traceback)]

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = formatter_class(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            *renderers,
        ],
    )

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Get a stdlib logger. Compatible with pytest caplog and structlog formatting.

    Uses standard logging.getLogger so caplog captures work in tests.
    When configure_logging() has been called, output is formatted by structlog.
    """
    return logging.getLogger(name)
