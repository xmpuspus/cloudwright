"""Shared SSE helper used by all streaming endpoints."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from cloudwright.errors import SpecValueError

log = logging.getLogger(__name__)


@dataclass
class StreamEvent:
    stage: str
    data: dict[str, Any] | None = None

    def encode(self) -> str:
        payload: dict[str, Any] = {"stage": self.stage}
        if self.data:
            payload.update(self.data)
        return f"data: {json.dumps(payload)}\n\n"


def sse_event(stage: str, **kwargs: Any) -> str:
    """Format a single SSE data line."""
    payload: dict[str, Any] = {"stage": stage, **kwargs}
    return f"data: {json.dumps(payload)}\n\n"


def stream_error_event(error: Exception, failure: str = "Model call failed") -> str:
    """The stream event for a setup or model call that failed."""
    if isinstance(error, RuntimeError) and "No LLM provider" in str(error):
        return sse_event(
            "error",
            code="missing_api_key",
            message=str(error),
            suggestion="Set an LLM provider API key in your environment",
        )
    if isinstance(error, SpecValueError):
        return sse_event("error", message=str(error))
    # Any other text can hold a secret, such as part of a proxy password.
    log.error(failure, exc_info=error)
    return sse_event("error", message="Internal server error")
