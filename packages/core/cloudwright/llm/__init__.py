"""LLM abstraction layer with auto-detection from environment variables."""

from __future__ import annotations

import os

from cloudwright.llm.base import BaseLLM


def configured_provider(provider: str | None = None) -> str | None:
    """Resolve the explicit choice, then the environment, then available keys."""
    selected = provider or os.environ.get("CLOUDWRIGHT_LLM_PROVIDER", "").lower()
    if selected in ("openai", "anthropic"):
        return selected
    if _has_value("ANTHROPIC_API_KEY"):
        return "anthropic"
    if _has_value("OPENAI_API_KEY"):
        return "openai"
    return None


def _has_value(variable: str) -> bool:
    return bool(os.environ.get(variable, "").strip())


def _missing_key(variable: str) -> RuntimeError:
    return RuntimeError(
        f"No LLM provider configured: {variable} is not set. "
        "Set it, or choose the other provider with CLOUDWRIGHT_LLM_PROVIDER."
    )


def get_llm(provider: str | None = None) -> BaseLLM:
    """Build the configured LLM client."""
    provider = configured_provider(provider)
    if provider == "openai":
        if not _has_value("OPENAI_API_KEY"):
            raise _missing_key("OPENAI_API_KEY")
        from cloudwright.llm.openai import OpenAILLM

        return OpenAILLM()

    if provider == "anthropic":
        # The Anthropic SDK also accepts an auth token.
        if not (_has_value("ANTHROPIC_API_KEY") or _has_value("ANTHROPIC_AUTH_TOKEN")):
            raise _missing_key("ANTHROPIC_API_KEY")
        from cloudwright.llm.anthropic import AnthropicLLM

        return AnthropicLLM()

    raise RuntimeError(
        "No LLM provider configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY, "
        "or set CLOUDWRIGHT_LLM_PROVIDER=anthropic|openai"
    )


__all__ = ["BaseLLM", "get_llm"]
