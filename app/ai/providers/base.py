"""Provider-independent LLM interface used by the investigation agent.

A conversation object owns the provider-native message history. This keeps provider details
(thinking blocks and their signatures, tool-call id formats, fallback blocks) intact across
turns, which providers require for multi-turn tool use, while the agent only sees neutral types.
Histories are append-only: earlier turns are never edited, which keeps prompt caches valid.
"""

from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class StopReason(StrEnum):
    TOOL_USE = "tool_use"
    END_TURN = "end_turn"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    OTHER = "other"


@dataclass(frozen=True)
class ImageInput:
    media_type: str  # image/jpeg, image/png, image/gif or image/webp
    data: bytes

    @property
    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None
    arguments_error: str | None = None


@dataclass(frozen=True)
class ToolResultMessage:
    call_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0  # uncached input tokens
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
        )


@dataclass(frozen=True)
class AssistantTurn:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: StopReason
    usage: TokenUsage
    model: str  # the model that actually served the turn (may differ after a fallback)
    refusal_detail: str | None = None


@dataclass(frozen=True)
class GenerationSettings:
    model: str
    max_output_tokens: int
    reasoning_effort: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class LLMError(Exception):
    retryable = False

    def __init__(self, message: str, *, provider: str) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider


class LLMAuthError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    retryable = True


class LLMUnavailableError(LLMError):
    retryable = True


class LLMBadRequestError(LLMError):
    pass


class LLMConversation(ABC):
    provider_name: str
    model: str

    @abstractmethod
    def add_user_message(self, text: str, images: Sequence[ImageInput] = ()) -> None: ...

    @abstractmethod
    def add_tool_results(
        self, results: list[ToolResultMessage], *, note: str | None = None
    ) -> None:
        """Append tool results; `note` is extra user text sent with them (e.g. budget notices)."""

    @abstractmethod
    async def generate(self, *, allow_tools: bool = True) -> AssistantTurn:
        """Run one model turn and append the assistant's reply to the history.

        With `allow_tools=False` the model must answer without calling tools; the response
        schema still applies, so the reply text is the structured final answer.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook, most providers hold nothing
        """Release resources held by the conversation (e.g. a subprocess)."""


class LLMProvider(ABC):
    name: str

    @abstractmethod
    def start_conversation(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> LLMConversation: ...
