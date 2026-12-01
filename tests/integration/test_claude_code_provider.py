"""The Claude Code provider against a scripted SDK client (no subprocess, no network)."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, ToolUseBlock

from app.ai.providers.base import (
    GenerationSettings,
    ImageInput,
    LLMAuthError,
    LLMRateLimitError,
    StopReason,
    TokenUsage,
    ToolResultMessage,
    ToolSpec,
)
from app.ai.providers.claude_code import ClaudeCodeConversation, ClaudeCodeProvider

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
MODEL = "claude-sonnet-5-5"
Step = AssistantMessage | ResultMessage | Callable[[], Awaitable[None]]


class FakeClient:
    """Each query replays the next script: messages are yielded, callables are awaited (they
    stand for the subprocess calling a tool through the MCP server)."""

    def __init__(self, options: ClaudeAgentOptions, scripts: list[list[Step]]) -> None:
        self.options = options
        self.scripts = scripts
        self.queries: list[Any] = []

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def query(self, prompt: Any) -> None:
        if not isinstance(prompt, str):
            prompt = [message async for message in prompt]
        self.queries.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        for step in self.scripts.pop(0):
            if callable(step):
                await step()
            else:
                yield step


def tool_use(message_id: str, call_id: str, name: str, arguments: dict[str, Any]) -> Step:
    return AssistantMessage(
        content=[ToolUseBlock(id=call_id, name=name, input=arguments)],
        model=MODEL,
        message_id=message_id,
        usage={"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100},
    )


def result(**overrides: Any) -> ResultMessage:
    values: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 2,
        "session_id": "s",
    }
    return ResultMessage(**{**values, **overrides})


def start(scripts: list[list[Step]]) -> tuple[ClaudeCodeConversation, list[FakeClient]]:
    clients: list[FakeClient] = []

    def factory(options: ClaudeAgentOptions) -> FakeClient:
        clients.append(FakeClient(options, scripts))
        return clients[-1]

    conversation = ClaudeCodeProvider(
        oauth_token="oauth-token", client_factory=factory
    ).start_conversation(
        system="You investigate logs.",
        tools=TOOLS,
        response_schema=SCHEMA,
        response_schema_name="report",
        settings=GenerationSettings(model=MODEL, max_output_tokens=4000, reasoning_effort="low"),
    )
    assert isinstance(conversation, ClaudeCodeConversation)
    return conversation, clients


async def test_tool_calls_are_handed_to_the_agent_and_results_returned_to_the_subprocess() -> None:
    returned: list[dict[str, Any]] = []
    holder: list[ClaudeCodeConversation] = []

    def call(name: str, arguments: dict[str, Any]) -> Callable[[], Awaitable[None]]:
        async def step() -> None:
            returned.append(await holder[0].call_tool(name, arguments))

        return step

    conversation, clients = start(
        [
            [
                # One model response with two tool calls arrives as two messages.
                tool_use("m1", "tu1", "mcp__logmind__search_logs", {"query": "timeout"}),
                tool_use("m1", "tu2", "mcp__logmind__analyze_errors", {}),
                call("search_logs", {"query": "timeout"}),
                call("analyze_errors", {}),
                tool_use("m2", "so", "StructuredOutput", {"summary": "done"}),
                result(
                    usage={
                        "input_tokens": 20,
                        "output_tokens": 300,
                        "cache_read_input_tokens": 200,
                        "cache_creation_input_tokens": 50,
                    },
                    structured_output={"summary": "done"},
                ),
            ]
        ]
    )
    holder.append(conversation)
    conversation.add_user_message("checkout returns 502")
    try:
        first = await conversation.generate()
        assert first.stop_reason is StopReason.TOOL_USE
        assert [(c.id, c.name, c.arguments) for c in first.tool_calls] == [
            ("tu1", "search_logs", {"query": "timeout"}),
            ("tu2", "analyze_errors", {}),
        ]
        conversation.add_tool_results(
            [
                ToolResultMessage("tu1", '{"entries":[]}'),
                ToolResultMessage("tu2", '{"error":"x"}', True),
            ],
            note="budget reached",
        )
        final = await conversation.generate(allow_tools=False)
    finally:
        await conversation.aclose()

    assert returned == [
        {"content": [{"type": "text", "text": '{"entries":[]}'}], "is_error": False},
        {
            "content": [{"type": "text", "text": '{"error":"x"}\n\nbudget reached'}],
            "is_error": True,
        },
    ]
    assert (final.stop_reason, json.loads(final.text)) == (StopReason.END_TURN, {"summary": "done"})
    assert final.tool_calls == []  # the SDK's own StructuredOutput call is not ours
    # Messages undercount output tokens; the turns together add up to the result's totals.
    assert first.usage + final.usage == TokenUsage(20, 300, 200, 50)

    options = clients[0].options
    assert clients[0].queries == ["checkout returns 502"]
    assert options.tools == [] and options.setting_sources == [] and options.strict_mcp_config
    assert options.allowed_tools == ["mcp__logmind__search_logs", "mcp__logmind__analyze_errors"]
    assert options.system_prompt == "You investigate logs."
    assert options.output_format == {"type": "json_schema", "schema": SCHEMA}
    assert options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token"
    assert options.env["ANTHROPIC_API_KEY"] == ""  # never bill an API key by accident


async def test_a_follow_up_message_starts_a_new_query_in_the_same_session() -> None:
    conversation, clients = start(
        [[result(result="not json", usage={})], [result(structured_output={"summary": "ok"})]]
    )
    conversation.add_user_message("question")
    try:
        assert (await conversation.generate()).text == "not json"
        conversation.add_user_message("reply with the report JSON")
        assert json.loads((await conversation.generate()).text) == {"summary": "ok"}
    finally:
        await conversation.aclose()
    assert len(clients) == 1
    assert clients[0].queries == ["question", "reply with the report JSON"]


@pytest.mark.parametrize(
    ("step", "error_type"),
    [
        (
            AssistantMessage(content=[], model=MODEL, error="authentication_failed"),
            LLMAuthError,
        ),
        (
            result(is_error=True, api_error_status=429, result="usage limit reached"),
            LLMRateLimitError,
        ),
    ],
)
async def test_errors_are_mapped(step: Step, error_type: type[Exception]) -> None:
    conversation, _ = start([[step]])
    conversation.add_user_message("question")
    try:
        with pytest.raises(error_type):
            await conversation.generate()
    finally:
        await conversation.aclose()


async def test_images_are_sent_as_content_blocks() -> None:
    conversation, clients = start([[result(structured_output={"summary": "a 502 page"})]])
    conversation.add_user_message("what is this?", [ImageInput("image/jpeg", b"\xff\xd8jpeg")])
    try:
        await conversation.generate()
    finally:
        await conversation.aclose()
    [[message]] = clients[0].queries
    assert message["message"]["content"] == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": "/9hqcGVn"},
        },
        {"type": "text", "text": "what is this?"},
    ]
