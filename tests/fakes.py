"""Test doubles: an in-memory Loki that evaluates the LogQL subset LogMind generates, and a
scripted LLM provider."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx2

from app.ai.providers.base import (
    AssistantTurn,
    GenerationSettings,
    ImageInput,
    LLMConversation,
    LLMProvider,
    StopReason,
    TokenUsage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
)
from app.integrations.http import build_http_client
from app.integrations.loki.client import LokiClient
from app.integrations.url_safety import OutboundPolicy

_MATCHER = re.compile(r'(\w+)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')
_FILTER = re.compile(r'(\|=|!=|\|~|!~)\s*"((?:[^"\\]|\\.)*)"')
_METRIC = re.compile(r"^sum(?: by \((\w+)\))? ?\(count_over_time\((.*) \[(\d+)s\]\)\)$", re.S)


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: m.group(1), value)


@dataclass
class FakeLoki:
    """Streams of (labels, [(timestamp_ns, line)]) served through Loki's HTTP API."""

    streams: list[tuple[dict[str, str], list[tuple[int, str]]]] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    fail_with: int | None = None

    # --- LogQL subset ---------------------------------------------------------------------
    def _select(self, query: str) -> list[tuple[dict[str, str], int, str]]:
        selector_end = query.index("}")
        selector, pipeline = query[1:selector_end], query[selector_end + 1 :]
        matchers = [(n, op, _unescape(v)) for n, op, v in _MATCHER.findall(selector)]
        filters = [(op, _unescape(v)) for op, v in _FILTER.findall(pipeline)]
        rows = []
        for labels, values in self.streams:
            if not all(self._label_ok(labels.get(n, ""), op, v) for n, op, v in matchers):
                continue
            for ts, line in values:
                if all(self._line_ok(line, op, v) for op, v in filters):
                    rows.append((labels, ts, line))
        return rows

    @staticmethod
    def _label_ok(actual: str, op: str, expected: str) -> bool:
        if op == "=":
            return actual == expected
        if op == "!=":
            return actual != expected
        matched = re.fullmatch(expected, actual) is not None
        return matched if op == "=~" else not matched

    @staticmethod
    def _line_ok(line: str, op: str, value: str) -> bool:
        if op == "|=":
            return value in line
        if op == "!=":
            return value not in line
        found = re.search(value, line) is not None
        return found if op == "|~" else not found

    def _streams_response(self, query: str, params: httpx2.QueryParams) -> dict[str, Any]:
        start, end = int(params["start"]), int(params["end"])
        limit = int(params.get("limit", 100))
        backward = params.get("direction", "backward") == "backward"
        rows = [r for r in self._select(query) if start <= r[1] < end]
        rows.sort(key=lambda r: r[1], reverse=backward)
        grouped: dict[str, dict[str, Any]] = {}
        for labels, ts, line in rows[:limit]:
            key = json.dumps(labels, sort_keys=True)
            grouped.setdefault(key, {"stream": labels, "values": []})["values"].append(
                [str(ts), line]
            )
        return {
            "status": "success",
            "data": {"resultType": "streams", "result": list(grouped.values())},
        }

    def _count(self, inner: str, by: str | None, lo: int, hi: int) -> dict[tuple[str, ...], int]:
        counts: dict[tuple[str, ...], int] = {}
        for labels, ts, _ in self._select(inner):
            if lo < ts <= hi:
                key = (labels.get(by, ""),) if by else ()
                counts[key] = counts.get(key, 0) + 1
        return counts

    def _metric(self, query: str, params: httpx2.QueryParams, *, instant: bool) -> dict[str, Any]:
        match = _METRIC.match(query.strip())
        if match is None:
            raise AssertionError(f"FakeLoki cannot evaluate: {query}")
        by, inner, range_s = match.group(1), match.group(2), int(match.group(3))
        range_ns = range_s * 1_000_000_000
        if instant:
            at = int(params["time"])
            counts = self._count(inner, by, at - range_ns, at)
            result = [
                {"metric": {by: key[0]} if by else {}, "value": [at / 1e9, str(value)]}
                for key, value in counts.items()
            ]
            return {"status": "success", "data": {"resultType": "vector", "result": result}}
        start, end, step = int(params["start"]), int(params["end"]), int(params["step"].rstrip("s"))
        series: dict[tuple[str, ...], list[list[Any]]] = {}
        t = start
        while t <= end:
            for key, value in self._count(inner, by, t - range_ns, t).items():
                series.setdefault(key, []).append([t / 1e9, str(value)])
            t += step * 1_000_000_000
        result = [
            {"metric": {by: key[0]} if by else {}, "values": points}
            for key, points in series.items()
        ]
        return {"status": "success", "data": {"resultType": "matrix", "result": result}}

    # --- HTTP -------------------------------------------------------------------------------
    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail_with is not None:
            return httpx2.Response(self.fail_with, text="upstream failure")
        path = request.url.path
        params = request.url.params
        if path.endswith("/query_range") or path.endswith("/query"):
            query = params["query"]
            self.queries.append(query)
            if query.startswith("{"):
                return httpx2.Response(200, json=self._streams_response(query, params))
            return httpx2.Response(
                200, json=self._metric(query, params, instant=path.endswith("/query"))
            )
        if path.endswith("/labels"):
            names = sorted({name for labels, _ in self.streams for name in labels})
            return httpx2.Response(200, json={"status": "success", "data": names})
        if match := re.search(r"/label/(\w+)/values$", path):
            values = sorted(
                {labels[match.group(1)] for labels, _ in self.streams if match.group(1) in labels}
            )
            return httpx2.Response(200, json={"status": "success", "data": values})
        if path.endswith("/status/buildinfo"):
            return httpx2.Response(200, json={"version": "3.2.0"})
        return httpx2.Response(404, text="not found")


# --- scripted LLM ------------------------------------------------------------------------------
Step = Callable[["FakeConversation"], AssistantTurn]


def tool_turn(*calls: tuple[str, dict[str, Any]]) -> Step:
    def step(conversation: FakeConversation) -> AssistantTurn:
        tool_calls = [
            ToolCall(id=f"call_{conversation.turns}_{i}", name=name, arguments=args)
            for i, (name, args) in enumerate(calls)
        ]
        return AssistantTurn(
            "", tool_calls, StopReason.TOOL_USE, TokenUsage(1000, 100), conversation.model
        )

    return step


def text_turn(
    text: str | Callable[[FakeConversation], str], *, stop: StopReason = StopReason.END_TURN
) -> Step:
    def step(conversation: FakeConversation) -> AssistantTurn:
        body = text(conversation) if callable(text) else text
        return AssistantTurn(
            body, [], stop, TokenUsage(1500, 400, cache_read_tokens=500), conversation.model
        )

    return step


@dataclass
class FakeConversation(LLMConversation):
    script: list[Step]
    model: str
    provider_name: str = "fake"
    system: str = ""
    tools: list[ToolSpec] = field(default_factory=list)
    user_messages: list[str] = field(default_factory=list)
    images: list[ImageInput] = field(default_factory=list)
    tool_results: list[list[ToolResultMessage]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    allow_tools_history: list[bool] = field(default_factory=list)
    turns: int = 0

    def add_user_message(self, text: str, images: Sequence[ImageInput] = ()) -> None:
        self.user_messages.append(text)
        self.images.extend(images)

    def add_tool_results(
        self, results: list[ToolResultMessage], *, note: str | None = None
    ) -> None:
        self.tool_results.append(results)
        if note:
            self.notes.append(note)

    async def generate(self, *, allow_tools: bool = True) -> AssistantTurn:
        self.allow_tools_history.append(allow_tools)
        if not self.script:
            raise AssertionError("the scripted conversation ran out of steps")
        step = self.script.pop(0)
        self.turns += 1
        return step(self)

    def result_payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for batch in self.tool_results for r in batch]


class FakeProvider(LLMProvider):
    name = "fake"

    def __init__(self, script: list[Step]) -> None:
        self.script = script
        self.conversations: list[FakeConversation] = []

    def start_conversation(
        self,
        *,
        system: str,
        tools: list[ToolSpec],
        response_schema: dict[str, Any],
        response_schema_name: str,
        settings: GenerationSettings,
    ) -> LLMConversation:
        conversation = FakeConversation(
            script=self.script, model=settings.model, system=system, tools=tools
        )
        self.conversations.append(conversation)
        return conversation


def fake_loki_client(fake: FakeLoki, base_url: str = "https://loki.example.com") -> LokiClient:
    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    http = build_http_client(
        base_url=base_url,
        policy=OutboundPolicy(),
        timeout=5,
        transport=httpx2.MockTransport(fake.handle),
        resolver=resolver,
    )
    return LokiClient(http, max_response_bytes=5_000_000)
