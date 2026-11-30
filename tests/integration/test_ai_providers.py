"""Provider adapters against mocked Anthropic/OpenAI HTTP APIs (no real API calls)."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import openai
import pytest

from app.ai.providers.anthropic import AnthropicProvider
from app.ai.providers.base import (
    GenerationSettings,
    LLMAuthError,
    LLMRateLimitError,
    StopReason,
    ToolResultMessage,
    ToolSpec,
)
from app.ai.providers.openai import OpenAIProvider

TOOLS = [
    ToolSpec(
        "search_logs",
        "Search logs",
        {"type": "object", "properties": {"query": {"type": "string"}}},
    ),
    ToolSpec("analyze_errors", "Analyze", {"type": "object", "properties": {}}),
]
SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}


class Recorder:
    def __init__(
        self, responses: list[httpx2.Response | Callable[[httpx2.Request], httpx2.Response]]
    ) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx2.Headers] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        self.headers.append(request.headers)
        response = self.responses.pop(0)
        return response(request) if callable(response) else response


def anthropic_message(
    content: list[dict[str, Any]], stop_reason: str, **usage: int
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, **usage},
        },
    )


def make_anthropic(recorder: Recorder, *, fallback: bool = True, model: str = "claude-opus-5-5"):
    provider = AnthropicProvider(
        api_key="test-key",
        timeout_seconds=5,
        max_retries=0,
        refusal_fallback=fallback,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder)),
    )
    return provider.start_conversation(
        system="You investigate logs.",
        tools=TOOLS,
        response_schema=SCHEMA,
        response_schema_name="report",
        settings=GenerationSettings(model=model, max_output_tokens=4000, reasoning_effort="high"),
    )


async def test_anthropic_tool_loop_echoes_thinking_and_sends_structured_output_config() -> None:
    recorder = Recorder(
        [
            anthropic_message(
                [
                    {"type": "thinking", "thinking": "", "signature": "sig-abc"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "search_logs",
                        "input": {"query": '{a="b"}'},
                    },
                ],
                "tool_use",
                cache_read_input_tokens=40,
                cache_creation_input_tokens=7,
            ),
            anthropic_message([{"type": "text", "text": '{"summary": "done"}'}], "end_turn"),
        ]
    )
    conversation = make_anthropic(recorder)
    conversation.add_user_message("Users cannot log in")

    first = await conversation.generate()
    conversation.add_tool_results([ToolResultMessage("toolu_1", "no results", is_error=False)])
    second = await conversation.generate(allow_tools=False)

    assert first.stop_reason is StopReason.TOOL_USE
    assert [(c.id, c.name, c.arguments) for c in first.tool_calls] == [
        ("toolu_1", "search_logs", {"query": '{a="b"}'})
    ]
    assert (
        first.usage.input_tokens,
        first.usage.cache_read_tokens,
        first.usage.cache_write_tokens,
    ) == (10, 40, 7)
    assert second.stop_reason is StopReason.END_TURN and second.text == '{"summary": "done"}'

    body = recorder.requests[0]
    assert [t["name"] for t in body["tools"]] == [
        "analyze_errors",
        "search_logs",
    ]  # deterministic order
    assert body["output_config"] == {
        "format": {"type": "json_schema", "schema": SCHEMA},
        "effort": "high",
    }
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["tool_choice"] == {"type": "auto"}
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in recorder.headers[0]["anthropic-beta"]

    follow_up = recorder.requests[1]
    assert follow_up["tool_choice"] == {"type": "none"}
    assistant, tool_results = follow_up["messages"][1], follow_up["messages"][2]
    assert assistant["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}
    assert tool_results["content"] == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": "no results",
            "is_error": False,
        }
    ]


async def test_anthropic_haiku_skips_fallback_and_refusal_is_reported() -> None:
    recorder = Recorder([anthropic_message([], "refusal")])
    conversation = make_anthropic(recorder, model="claude-haiku-5-5")
    conversation.add_user_message("x")

    turn = await conversation.generate()

    assert "fallbacks" not in recorder.requests[0]
    assert turn.stop_reason is StopReason.REFUSAL
    assert turn.refusal_detail


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(401, LLMAuthError), (429, LLMRateLimitError)],
)
async def test_anthropic_errors_are_mapped(status: int, error_type: type[Exception]) -> None:
    recorder = Recorder(
        [httpx2.Response(status, json={"type": "error", "error": {"type": "x", "message": "nope"}})]
    )
    conversation = make_anthropic(recorder)
    conversation.add_user_message("x")

    with pytest.raises(error_type):
        await conversation.generate()


def openai_completion(
    message: dict[str, Any], finish_reason: str, *, cached: int = 0
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-5-2025-08-07",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", **message},
                }
            ],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        },
    )


def make_openai(recorder: Recorder):
    provider = OpenAIProvider(
        api_key="test-key",
        timeout_seconds=5,
        max_retries=0,
        http_client=openai.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(recorder)),
    )
    return provider.start_conversation(
        system="You investigate logs.",
        tools=TOOLS,
        response_schema=SCHEMA,
        response_schema_name="report",
        settings=GenerationSettings(model="gpt-5", max_output_tokens=4000),
    )


async def test_openai_tool_calls_usage_and_invalid_arguments() -> None:
    recorder = Recorder(
        [
            openai_completion(
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "search_logs", "arguments": '{"query": "q"}'},
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "search_logs", "arguments": "{not json"},
                        },
                    ],
                },
                "tool_calls",
                cached=100,
            ),
            openai_completion({"content": '{"summary": "ok"}'}, "stop"),
        ]
    )
    conversation = make_openai(recorder)
    conversation.add_user_message("Why 500s?")

    turn = await conversation.generate()
    conversation.add_tool_results(
        [
            ToolResultMessage("call_1", "rows"),
            ToolResultMessage("call_2", "bad args", is_error=True),
        ]
    )
    final = await conversation.generate(allow_tools=False)

    assert turn.tool_calls[0].arguments == {"query": "q"}
    assert turn.tool_calls[1].arguments is None and "valid JSON" in (
        turn.tool_calls[1].arguments_error or ""
    )
    assert (turn.usage.input_tokens, turn.usage.cache_read_tokens, turn.usage.output_tokens) == (
        20,
        100,
        30,
    )
    assert final.text == '{"summary": "ok"}' and final.stop_reason is StopReason.END_TURN

    body = recorder.requests[0]
    assert body["response_format"]["json_schema"] == {
        "name": "report",
        "schema": SCHEMA,
        "strict": True,
    }
    assert body["max_completion_tokens"] == 4000
    assert "reasoning_effort" not in body
    replay = recorder.requests[1]["messages"]
    assert replay[2]["tool_calls"][1]["function"]["arguments"] == "{not json"
    assert replay[4] == {"role": "tool", "tool_call_id": "call_2", "content": "ERROR: bad args"}
    assert recorder.requests[1]["tool_choice"] == "none"


async def test_openai_ignores_blank_base_url_in_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # docker compose `env_file` exports `OPENAI_BASE_URL=` as an empty variable; the SDK would
    # read it and send every request to a URL without a host.
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    urls: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        urls.append(str(request.url))
        return openai_completion({"content": '{"summary": "ok"}'}, "stop")

    conversation = make_openai(Recorder([reply]))
    conversation.add_user_message("x")

    await conversation.generate()

    assert urls == ["https://api.openai.com/v1/chat/completions"]


async def test_openai_refusal_is_reported() -> None:
    recorder = Recorder(
        [openai_completion({"content": None, "refusal": "I can't help with that"}, "stop")]
    )
    conversation = make_openai(recorder)
    conversation.add_user_message("x")

    turn = await conversation.generate()

    assert turn.stop_reason is StopReason.REFUSAL
    assert turn.refusal_detail == "I can't help with that"
