"""OpenAI Chat Completions provider (function tools + strict JSON-schema final output)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import openai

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

PROVIDER_NAME = "openai"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
_FINISH_REASONS = {
    "tool_calls": StopReason.TOOL_USE,
    "function_call": StopReason.TOOL_USE,
    "stop": StopReason.END_TURN,
    "length": StopReason.MAX_TOKENS,
    "content_filter": StopReason.REFUSAL,
}
_MAX_ERROR_CHARS = 500


def map_openai_error(exc: Exception) -> LLMError:
    message = default_redactor.redact(str(getattr(exc, "message", exc)))[:_MAX_ERROR_CHARS]
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        return LLMAuthError(f"OpenAI rejected the API key: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, openai.RateLimitError):
        return LLMRateLimitError(f"OpenAI rate limit: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, openai.APIConnectionError):  # includes APITimeoutError
        return LLMUnavailableError(f"OpenAI API unreachable: {message}", provider=PROVIDER_NAME)
    if isinstance(exc, openai.APIStatusError) and exc.status_code >= 500:
        return LLMUnavailableError(f"OpenAI API error: {message}", provider=PROVIDER_NAME)
    return LLMBadRequestError(f"OpenAI request failed: {message}", provider=PROVIDER_NAME)


class OpenAIConversation(LLMConversation):
    provider_name = PROVIDER_NAME

    def __init__(
        self,
        client: openai.AsyncOpenAI,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> None:
        self._client = client
        self.model = settings.model
        self._settings = settings
        self._messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                },
            }
            for t in sorted(tools, key=lambda t: t.name)
        ]
        self._response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": response_schema_name,
                "schema": response_schema,
                "strict": True,
            },
        }

    def add_user_message(self, text: str, images: Sequence[ImageInput] = ()) -> None:
        if not images:
            self._messages.append({"role": "user", "content": text})
            return
        parts: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": f"data:{i.media_type};base64,{i.base64}"}}
            for i in images
        ]
        self._messages.append({"role": "user", "content": [*parts, {"type": "text", "text": text}]})

    def add_tool_results(
        self, results: list[ToolResultMessage], *, note: str | None = None
    ) -> None:
        for result in results:
            content = f"ERROR: {result.content}" if result.is_error else result.content
            self._messages.append(
                {"role": "tool", "tool_call_id": result.call_id, "content": content}
            )
        if note:
            self._messages.append({"role": "user", "content": note})

    async def generate(self, *, allow_tools: bool = True) -> AssistantTurn:
        params: dict[str, Any] = {
            "model": self.model,
            "messages": self._messages,
            "tools": self._tools,
            "tool_choice": "auto" if allow_tools else "none",
            "response_format": self._response_format,
            "max_completion_tokens": self._settings.max_output_tokens,
        }
        if self._settings.reasoning_effort:
            params["reasoning_effort"] = self._settings.reasoning_effort
        try:
            response = await self._client.chat.completions.create(**params)
        except openai.OpenAIError as exc:
            raise map_openai_error(exc) from exc

        choice = response.choices[0]
        message = choice.message
        assistant: dict[str, Any] = {"role": "assistant", "content": message.content}
        calls: list[ToolCall] = []
        raw_calls = []
        for call in message.tool_calls or []:
            function = getattr(call, "function", None)
            if function is None:
                continue
            raw_calls.append(
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": function.name, "arguments": function.arguments},
                }
            )
            try:
                arguments = json.loads(function.arguments or "{}")
                error = None if isinstance(arguments, dict) else "arguments were not a JSON object"
            except ValueError as exc:
                arguments, error = None, f"arguments were not valid JSON: {exc}"
            calls.append(
                ToolCall(
                    id=call.id,
                    name=function.name,
                    arguments=arguments if isinstance(arguments, dict) else None,
                    arguments_error=error,
                )
            )
        if raw_calls:
            assistant["tool_calls"] = raw_calls
        self._messages.append(assistant)

        stop_reason = _FINISH_REASONS.get(str(choice.finish_reason), StopReason.OTHER)
        refusal_detail = getattr(message, "refusal", None)
        if refusal_detail:
            stop_reason = StopReason.REFUSAL
        elif stop_reason is StopReason.REFUSAL:
            refusal_detail = "content filtered by provider"
        usage = response.usage
        prompt = usage.prompt_tokens if usage else 0
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        cached = (getattr(details, "cached_tokens", None) or 0) if details else 0
        return AssistantTurn(
            text=message.content or "",
            tool_calls=calls,
            stop_reason=stop_reason,
            usage=TokenUsage(
                input_tokens=max(prompt - cached, 0),
                output_tokens=usage.completion_tokens if usage else 0,
                cache_read_tokens=cached,
            ),
            model=str(response.model),
            refusal_detail=refusal_detail,
        )


class OpenAIProvider(LLMProvider):
    name = PROVIDER_NAME

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float,
        max_retries: int,
        base_url: str | None = None,
        http_client: Any | None = None,
    ) -> None:
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            # Always explicit: given None, the SDK falls back to the OPENAI_BASE_URL environment
            # variable, which docker compose exports as "" from a blank .env line.
            base_url=base_url or DEFAULT_BASE_URL,
            timeout=timeout_seconds,
            max_retries=max_retries,
            http_client=http_client,
        )

    def start_conversation(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> LLMConversation:
        return OpenAIConversation(
            self._client,
            system=system,
            tools=tools,
            response_schema=response_schema,
            response_schema_name=response_schema_name,
            settings=settings,
        )
