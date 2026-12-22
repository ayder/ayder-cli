"""HTTP-level fakes for provider tests: the real openai / anthropic SDK clients,
sending through an ``httpx2.MockTransport`` (the transport both SDKs use) that answers from a script.

The patched client factories only inject the transport; every other argument
the driver passes (``max_retries`` among them) reaches the real SDK client.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

import anthropic
import httpx2 as httpx
import openai

from ayder_cli.providers.impl import openai as openai_impl

OPENAI_SSE = (
    "data: "
    + json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"},
                     "finish_reason": None}],
    })
    + "\n\ndata: [DONE]\n\n"
)

_ANTHROPIC_EVENTS: list[dict[str, Any]] = [
    {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [],
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
     "usage": {"output_tokens": 1}},
    {"type": "message_stop"},
]


def anthropic_model(**limits: Any) -> httpx.Response:
    """The models endpoint's entry for model ``m``; a limit left out is not reported."""
    return httpx.Response(200, json={
        "type": "model", "id": "m", "display_name": "M", "lifecycle": "active",
        "created_at": "2026-01-01T00:00:00Z", **limits,
    })


def anthropic_sse(*events: dict[str, Any]) -> str:
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events
    )


def stream_ok(driver: str) -> httpx.Response:
    """A complete one-reply ("ok") stream in ``driver``'s wire format."""
    body = OPENAI_SSE if driver == "openai" else anthropic_sse(*_ANTHROPIC_EVENTS)
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def anthropic_call(name: str, arguments: dict) -> httpx.Response:
    """A complete streamed reply that makes one tool call."""
    start, *_, end = _ANTHROPIC_EVENTS
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=anthropic_sse(
        start,
        {"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": name, "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": json.dumps(arguments)}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        end,
    ))


def status(code: int, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """An error response with a JSON body."""
    payload = body if body is not None else {"error": {"message": f"status {code}", "code": None}}
    return httpx.Response(code, json=payload, headers=headers or {})


class Script:
    """Answers requests from a list; the last response repeats once the list runs out."""

    def __init__(self, responses: Iterable[httpx.Response | Callable[[], httpx.Response]]):
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        index = min(len(self.requests), len(self._responses)) - 1
        item = self._responses[index]
        return item() if callable(item) else item

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def patch_openai(monkeypatch, script: Script) -> None:
    """Make the openai driver build its real client over ``script``."""
    def factory(**kwargs: Any) -> openai.AsyncOpenAI:
        return openai.AsyncOpenAI(**kwargs, http_client=script.http_client())

    monkeypatch.setattr(openai_impl, "AsyncOpenAI", factory)


def patch_anthropic(monkeypatch, script: Script) -> None:
    """Make the claude driver build its real client over ``script``."""
    real = anthropic.AsyncAnthropic

    def factory(**kwargs: Any) -> anthropic.AsyncAnthropic:
        return real(**kwargs, http_client=script.http_client())

    monkeypatch.setattr(anthropic, "AsyncAnthropic", factory)


async def drain(stream) -> str:
    """Collect a provider stream's reply text."""
    return "".join([chunk.content async for chunk in stream])


class RecordingSleep:
    """An ``asyncio.sleep`` stand-in that records each delay and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
