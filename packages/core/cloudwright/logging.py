"""Structured logging configuration for Cloudwright."""

from __future__ import annotations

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
    for name in (*_PROXIES, *map(str.lower, _PROXIES)):
        user_and_password = os.environ.get(name, "").rpartition("@")[0].partition("://")[2]
        values.append(user_and_password.partition(":")[2])
    parts = {part for value in values for part in (value, *_BREAKS.split(value)) if len(part) > 3}
    return sorted(parts, key=len, reverse=True)


class _Formatter(structlog.stdlib.ProcessorFormatter):
    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in _secrets():
            text = text.replace(secret, "[removed]")
        return text


def configure_logging() -> None:
    """Configure structlog for Cloudwright. Call once at startup."""
    global _configured  # noqa: PLW0603
    if _configured:
        return

    log_format = os.environ.get("CLOUDWRIGHT_LOG_FORMAT", "console")

    if log_format == "json":
        renderers = [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    else:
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

    formatter = _Formatter(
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
