"""Anthropic Messages API provider (manual tool loop with structured final output)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import anthropic

from app.ai.providers.base import (
    AssistantTurn,
    GenerationSettings,
    ImageInput,
    LLMAuthError,
    LLMBadRequestError,
    LLMConversation,
    LLMError,
    LLMProvider,
    LLMRateLimitError,
    LLMUnavailableError,
    StopReason,
    TokenUsage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
)
from app.core.redaction import default_redactor

PROVIDER_NAME = "anthropic"
# Server-side refusal fallback: a declined request is re-run on Anthropic's recommended model
# for that refusal category inside the same call. Haiku has no server-side fallback.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_STOP_REASONS = {
    "tool_use": StopReason.TOOL_USE,
    "end_turn": StopReason.END_TURN,
    "stop_sequence": StopReason.END_TURN,
    "max_tokens": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
}
_MAX_ERROR_CHARS = 500


def map_anthropic_error(exc: Exception) -> LLMError:
    message = default_redactor.redact(str(getattr(exc, "message", exc)))[:_MAX_ERROR_CHARS]
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return LLMAuthError(f"Anthropic rejected the API key: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, anthropic.RateLimitError):
        return LLMRateLimitError(f"Anthropic rate limit: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, anthropic.APIConnectionError):  # includes APITimeoutError
        return LLMUnavailableError(f"Anthropic API unreachable: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return LLMUnavailableError(f"Anthropic API error: {message}", provider=PROVIDER_NAME)
    return LLMBadRequestError(f"Anthropic request failed: {message}", provider=PROVIDER_NAME)


class AnthropicConversation(LLMConversation):
    provider_name = PROVIDER_NAME

    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        settings: GenerationSettings,
        refusal_fallback: bool,
    ) -> None:
        self._client = client
        self.model = settings.model
        self._settings = settings
        self._system = [{"type": "text", "text": system}]
        # Sorted for a byte-stable prefix: tools render first, so their order affects caching.
        self._tools = [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in sorted(tools, key=lambda t: t.name)
        ]
        output_config: dict[str, Any] = {
            "format": {"type": "json_schema", "schema": response_schema}
        }
        if settings.reasoning_effort:
            output_config["effort"] = settings.reasoning_effort
        self._output_config = output_config
        self._messages: list[dict[str, Any]] = []
        self._use_fallback = refusal_fallback and not settings.model.startswith("claude-haiku")

    def add_user_message(self, text: str, images: Sequence[ImageInput] = ()) -> None:
        content: list[dict[str, Any]] = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": i.media_type, "data": i.base64},
            }
            for i in images
        ]
        self._messages.append(
            {"role": "user", "content": [*content, {"type": "text", "text": text}]}
        )

    def add_tool_results(
        self, results: list[ToolResultMessage], *, note: str | None = None
    ) -> None:
        # All results of one assistant turn go back in a single user message; text must come
        # after the tool_result blocks.
        content: list[dict[str, Any]] = [
            {
                "type": "tool_result",
                "tool_use_id": r.call_id,
                "content": r.content,
                "is_error": r.is_error,
            }
            for r in results
        ]
        if note:
            content.append({"type": "text", "text": note})
        self._messages.append({"role": "user", "content": content})

    async def generate(self, *, allow_tools: bool = True) -> AssistantTurn:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._settings.max_output_tokens,
            "system": self._system,
            "messages": self._messages,
            "tools": self._tools,
            "tool_choice": {"type": "auto"} if allow_tools else {"type": "none"},
            "output_config": self._output_config,
            "cache_control": {"type": "ephemeral"},
        }
        try:
            if self._use_fallback:
                response = await self._client.beta.messages.create(
                    betas=[_FALLBACK_BETA], fallbacks="default", **params
                )
            else:
                response = await self._client.messages.create(**params)
        except anthropic.AnthropicError as exc:
            raise map_anthropic_error(exc) from exc

        # Echo the full content back (thinking blocks, fallback blocks, tool_use blocks):
        # providers require it, and it keeps the cached prefix byte-identical.
        self._messages.append({"role": "assistant", "content": response.content})

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                arguments = block.input if isinstance(block.input, dict) else None
                calls.append(
                    ToolCall(
                        id=block.id,
                        name=block.name,
                        arguments=arguments,
                        arguments_error=None
                        if arguments is not None
                        else "arguments were not an object",
                    )
                )
        usage = response.usage
        refusal_detail = None
        stop_reason = _STOP_REASONS.get(str(response.stop_reason), StopReason.OTHER)
        if stop_reason is StopReason.REFUSAL:
            details = getattr(response, "stop_details", None)
            refusal_detail = getattr(details, "category", None) or "declined by provider safeguards"
        return AssistantTurn(
            text="".join(text_parts),
            tool_calls=calls,
            stop_reason=stop_reason,
            usage=TokenUsage(
                input_tokens=usage.input_tokens or 0,
                output_tokens=usage.output_tokens or 0,
                cache_read_tokens=getattr(usage, "cache_read_input_tokens", None) or 0,
                cache_write_tokens=getattr(usage, "cache_creation_input_tokens", None) or 0,
            ),
            model=str(response.model),
            refusal_detail=refusal_detail,
        )


class AnthropicProvider(LLMProvider):
    name = PROVIDER_NAME

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float,
        max_retries: int,
        refusal_fallback: bool = True,
        http_client: Any | None = None,
    ) -> None:
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )
        self._refusal_fallback = refusal_fallback

    def start_conversation(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> LLMConversation:
        return AnthropicConversation(
            self._client,
            system=system,
            tools=tools,
            response_schema=response_schema,
            settings=settings,
            refusal_fallback=self._refusal_fallback,
        )
