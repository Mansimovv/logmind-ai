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
    if settings.claude_code_oauth_token is not None and not settings.vercel:
        available.add(AIProviderName.CLAUDE_CODE)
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
    if provider is AIProviderName.CLAUDE_CODE:
        if settings.claude_code_oauth_token is None:
            raise ProviderNotConfiguredError("CLAUDE_CODE_OAUTH_TOKEN is not set on the server")
        # Imported here: the Agent SDK is an optional extra (too large for serverless bundles).
        from app.ai.providers.claude_code import ClaudeCodeProvider  # noqa: PLC0415

        return ClaudeCodeProvider(oauth_token=settings.claude_code_oauth_token.get_secret_value())
    if settings.openai_api_key is None:
        raise ProviderNotConfiguredError("OPENAI_API_KEY is not set on the server")
    return OpenAIProvider(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.ai_request_timeout_seconds,
        max_retries=settings.ai_max_retries,
        base_url=settings.openai_base_url,
    )
