"""LLM abstraction layer with auto-detection from environment variables."""

from __future__ import annotations

import os

from cloudwright.llm.base import BaseLLM


def configured_provider(provider: str | None = None) -> str | None:
    """Resolve the explicit choice, then the environment, then available keys."""
    selected = provider or os.environ.get("CLOUDWRIGHT_LLM_PROVIDER", "").lower()
    if selected in ("openai", "anthropic"):
        return selected
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return None


def get_llm(provider: str | None = None) -> BaseLLM:
    """Build the configured LLM client."""
    provider = configured_provider(provider)
    if provider == "openai":
        from cloudwright.llm.openai import OpenAILLM

        return OpenAILLM()

    if provider == "anthropic":
        from cloudwright.llm.anthropic import AnthropicLLM

        return AnthropicLLM()

    raise RuntimeError(
        "No LLM provider configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY, "
        "or set CLOUDWRIGHT_LLM_PROVIDER=anthropic|openai"
    )


__all__ = ["BaseLLM", "get_llm"]
