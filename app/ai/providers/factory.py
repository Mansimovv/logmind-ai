from __future__ import annotations

from app.ai.providers.anthropic import AnthropicProvider
from app.ai.providers.base import LLMProvider
from app.ai.providers.openai import OpenAIProvider
from app.core.config import AIProviderName, Settings


class ProviderNotConfiguredError(RuntimeError):
    pass


def configured_providers(settings: Settings) -> set[AIProviderName]:
    available = set()
    if settings.anthropic_api_key is not None:
        available.add(AIProviderName.ANTHROPIC)
    if settings.openai_api_key is not None:
        available.add(AIProviderName.OPENAI)
    return available


def create_provider(settings: Settings, provider: AIProviderName) -> LLMProvider:
    if provider is AIProviderName.ANTHROPIC:
        if settings.anthropic_api_key is None:
            raise ProviderNotConfiguredError("ANTHROPIC_API_KEY is not set on the server")
        return AnthropicProvider(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout_seconds=settings.ai_request_timeout_seconds,
            max_retries=settings.ai_max_retries,
            refusal_fallback=settings.anthropic_refusal_fallback,
        )
    if settings.openai_api_key is None:
        raise ProviderNotConfiguredError("OPENAI_API_KEY is not set on the server")
    return OpenAIProvider(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.ai_request_timeout_seconds,
        max_retries=settings.ai_max_retries,
        base_url=settings.openai_base_url,
    )
