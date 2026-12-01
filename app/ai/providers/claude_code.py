"""Claude Code provider: runs the model through the Claude Agent SDK, authenticated with a
Claude subscription token (`claude setup-token` -> CLAUDE_CODE_OAUTH_TOKEN) instead of an API key.

The SDK owns the model loop inside a Claude Code subprocess and calls our tools through an
in-process MCP server. The agent expects the opposite: one model turn at a time, with tools
run by the agent itself (budgets, validation, evidence). This adapter inverts control: a model
turn ends when tool calls show up in the message stream, and the MCP handlers just wait for the
results the agent hands back through `add_tool_results`.

The subprocess gets no built-in tools (no shell, no file access) and no user settings.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    SdkMcpTool,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)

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

PROVIDER_NAME = "claude_code"
_SERVER = "logmind"
_TOOL_PREFIX = f"mcp__{_SERVER}__"
# Tool calls of one model response arrive as separate messages a few milliseconds apart.
_SIBLING_GRACE_SECONDS = 0.2
_MAX_ERROR_CHARS = 500
_STRUCTURED_OUTPUT_RETRIES_EXHAUSTED = "error_max_structured_output_retries"

ClientFactory = Callable[[ClaudeAgentOptions], Any]


def _error(kind: type[LLMError], detail: str) -> LLMError:
    message = default_redactor.redact(detail)[:_MAX_ERROR_CHARS]
    return kind(f"Claude Code: {message}", provider=PROVIDER_NAME)


_ASSISTANT_ERRORS: dict[str, type[LLMError]] = {
    "authentication_failed": LLMAuthError,
    "billing_error": LLMAuthError,
    "rate_limit": LLMRateLimitError,
    "server_error": LLMUnavailableError,
}


def _result_error(result: ResultMessage) -> LLMError:
    detail = result.result or "; ".join(result.errors or []) or result.subtype
    status = result.api_error_status
    if status in (401, 403):
        return _error(LLMAuthError, detail)
    if status == 429:
        return _error(LLMRateLimitError, detail)
    if status is not None and status >= 500:
        return _error(LLMUnavailableError, detail)
    return _error(LLMBadRequestError, detail)


def _usage(raw: dict[str, Any] | None) -> TokenUsage:
    raw = raw or {}
    return TokenUsage(
        input_tokens=raw.get("input_tokens") or 0,
        output_tokens=raw.get("output_tokens") or 0,
        cache_read_tokens=raw.get("cache_read_input_tokens") or 0,
        cache_write_tokens=raw.get("cache_creation_input_tokens") or 0,
    )


def _minus(total: TokenUsage, counted: TokenUsage) -> TokenUsage:
    return TokenUsage(
        max(total.input_tokens - counted.input_tokens, 0),
        max(total.output_tokens - counted.output_tokens, 0),
        max(total.cache_read_tokens - counted.cache_read_tokens, 0),
        max(total.cache_write_tokens - counted.cache_write_tokens, 0),
    )


async def _as_stream(content: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    """A user message with content blocks (images), in the SDK's streaming input format."""
    yield {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }


class ClaudeCodeConversation(LLMConversation):
    provider_name = PROVIDER_NAME

    def __init__(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        settings: GenerationSettings,
        env: dict[str, str],
        cwd: Path,
        client_factory: ClientFactory,
    ) -> None:
        self.model = settings.model
        self._client_factory = client_factory
        self._options = ClaudeAgentOptions(
            model=settings.model,
            system_prompt=system,
            tools=[],  # no built-in tools: log content is untrusted and must not reach a shell
            allowed_tools=[f"{_TOOL_PREFIX}{spec.name}" for spec in tools],
            mcp_servers=(
                {_SERVER: create_sdk_mcp_server(_SERVER, tools=[self._tool(s) for s in tools])}
                if tools
                else {}
            ),
            strict_mcp_config=True,
            setting_sources=[],
            output_format={"type": "json_schema", "schema": response_schema},
            effort=cast(Any, settings.reasoning_effort),
            env=env,
            cwd=cwd,
            extra_args={"no-session-persistence": None},
        )
        self._pending_text: list[str] = []
        self._pending_images: list[ImageInput] = []
        self._inbox: asyncio.Queue[str | list[dict[str, Any]]] = asyncio.Queue()
        self._events: asyncio.Queue[AssistantMessage | ResultMessage | LLMError] = asyncio.Queue()
        self._driver: asyncio.Task[None] | None = None
        # A tool call is seen twice: in the message stream (with its id) and as an MCP handler
        # invocation (without it). Both sides meet on a future keyed by name + arguments.
        self._slots: dict[str, list[asyncio.Future[ToolResultMessage]]] = {}
        self._slot_counts: dict[str, Counter[str]] = {"model": Counter(), "handler": Counter()}
        self._awaiting: dict[str, asyncio.Future[ToolResultMessage]] = {}
        # Per-message usage undercounts output tokens; the result message has the real totals
        # for the query, so the final turn is charged the difference.
        self._message_usage: dict[str, TokenUsage] = {}
        self._counted = TokenUsage()

    # --- tool bridge ---------------------------------------------------------------------------
    def _slot(self, side: str, name: str, arguments: Any) -> asyncio.Future[ToolResultMessage]:
        key = f"{name}:{json.dumps(arguments, sort_keys=True, default=str)}"
        index = self._slot_counts[side][key]
        self._slot_counts[side][key] += 1
        futures = self._slots.setdefault(key, [])
        while len(futures) <= index:
            futures.append(asyncio.get_running_loop().create_future())
        return futures[index]

    async def call_tool(self, name: str, arguments: Any) -> dict[str, Any]:
        """Invoked by the MCP server for each tool call; waits for the agent's result."""
        result = await self._slot("handler", name, arguments)
        return {"content": [{"type": "text", "text": result.content}], "is_error": result.is_error}

    def _tool(self, spec: ToolSpec) -> SdkMcpTool[Any]:
        return tool(spec.name, spec.description, spec.input_schema)(
            partial(self.call_tool, spec.name)
        )

    # --- conversation ----------------------------------------------------------------------------
    def add_user_message(self, text: str, images: Sequence[ImageInput] = ()) -> None:
        self._pending_text.append(text)
        self._pending_images.extend(images)

    def add_tool_results(
        self, results: list[ToolResultMessage], *, note: str | None = None
    ) -> None:
        for index, result in enumerate(results):
            future = self._awaiting.pop(result.call_id, None)
            if future is None or future.done():
                continue
            last = index == len(results) - 1
            content = f"{result.content}\n\n{note}" if note and last else result.content
            future.set_result(ToolResultMessage(result.call_id, content, result.is_error))

    async def _drive(self) -> None:
        """Owns the SDK client for its whole life (it must be opened and closed by one task)."""
        try:
            async with self._client_factory(self._options) as client:
                while True:
                    prompt = await self._inbox.get()
                    await client.query(prompt if isinstance(prompt, str) else _as_stream(prompt))
                    async for message in client.receive_response():
                        if isinstance(message, AssistantMessage | ResultMessage):
                            self._events.put_nowait(message)
        except ClaudeSDKError as exc:
            self._events.put_nowait(_error(LLMUnavailableError, str(exc)))
        except OSError as exc:
            self._events.put_nowait(_error(LLMUnavailableError, f"could not start: {exc}"))

    def _take_usage(self, total: TokenUsage | None = None) -> TokenUsage:
        if total is None:
            total = TokenUsage()
            for usage in self._message_usage.values():
                total = total + usage
        delta = _minus(total, self._counted)
        self._counted = total
        return delta

    async def generate(self, *, allow_tools: bool = True) -> AssistantTurn:
        # `allow_tools` cannot be enforced inside the subprocess; the agent rejects late calls.
        if self._driver is None:
            self._driver = asyncio.create_task(self._drive())
        if self._pending_text:
            prompt = "\n\n".join(self._pending_text)
            if self._pending_images:
                self._inbox.put_nowait(
                    [
                        *(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": image.media_type,
                                    "data": image.base64,
                                },
                            }
                            for image in self._pending_images
                        ),
                        {"type": "text", "text": prompt},
                    ]
                )
            else:
                self._inbox.put_nowait(prompt)
            self._pending_text.clear()
            self._pending_images.clear()

        text: list[str] = []
        calls: list[ToolCall] = []
        model = self.model
        while True:
            if calls:
                try:
                    event = await asyncio.wait_for(self._events.get(), _SIBLING_GRACE_SECONDS)
                except TimeoutError:
                    return AssistantTurn(
                        "".join(text), calls, StopReason.TOOL_USE, self._take_usage(), model
                    )
            else:
                event = await self._events.get()

            if isinstance(event, LLMError):
                raise event
            if isinstance(event, AssistantMessage):
                if event.parent_tool_use_id is not None:
                    continue
                if event.error is not None:
                    kind = _ASSISTANT_ERRORS.get(event.error, LLMBadRequestError)
                    detail = " ".join(b.text for b in event.content if isinstance(b, TextBlock))
                    raise _error(kind, detail or event.error)
                model = event.model or model
                if event.message_id:
                    self._message_usage[event.message_id] = _usage(event.usage)
                for block in event.content:
                    if isinstance(block, TextBlock):
                        text.append(block.text)
                    elif isinstance(block, ToolUseBlock) and block.name.startswith(_TOOL_PREFIX):
                        name = block.name.removeprefix(_TOOL_PREFIX)
                        self._awaiting[block.id] = self._slot("model", name, block.input)
                        calls.append(ToolCall(id=block.id, name=name, arguments=block.input))
                continue

            # ResultMessage: the query is over.
            usage = self._take_usage(_usage(event.usage))
            self._message_usage.clear()
            self._counted = TokenUsage()
            if event.stop_reason == "refusal":
                return AssistantTurn(
                    "", [], StopReason.REFUSAL, usage, model, "declined by provider safeguards"
                )
            if event.structured_output is not None:
                body = json.dumps(event.structured_output, ensure_ascii=False)
            elif not event.is_error or event.subtype == _STRUCTURED_OUTPUT_RETRIES_EXHAUSTED:
                body = event.result or "".join(text)  # not schema-valid; the agent may repair
            else:
                raise _result_error(event)
            return AssistantTurn(body, [], StopReason.END_TURN, usage, model)

    async def aclose(self) -> None:
        for future in self._awaiting.values():
            future.cancel()
        self._awaiting.clear()
        if self._driver is not None:
            self._driver.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._driver
            self._driver = None


class ClaudeCodeProvider(LLMProvider):
    name = PROVIDER_NAME

    def __init__(
        self, *, oauth_token: str | None, client_factory: ClientFactory = ClaudeSDKClient
    ) -> None:
        """Without a token the subprocess uses the machine's own `claude` login (local dev)."""
        self._client_factory = client_factory
        self._cwd = Path(tempfile.gettempdir()) / "logmind-claude-code"
        self._env = {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        if oauth_token:
            self._env |= {
                "CLAUDE_CODE_OAUTH_TOKEN": oauth_token,
                # An API key in the environment would take precedence and bill the API account.
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_AUTH_TOKEN": "",
                # The container user has no home directory.
                "CLAUDE_CONFIG_DIR": str(self._cwd / "config"),
            }

    def start_conversation(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> LLMConversation:
        workdir = self._cwd / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        return ClaudeCodeConversation(
            system=system,
            tools=tools,
            response_schema=response_schema,
            settings=settings,
            env=self._env,
            cwd=workdir,
            client_factory=self._client_factory,
        )
