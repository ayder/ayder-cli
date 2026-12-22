"""A scripted Ollama server: the real SDK clients over an ``httpx.MockTransport``.

The driver takes its host, headers and settings from the SDK client, so the tests keep that client
and replace only its transport. Chat requests and metadata requests are recorded apart.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import ollama

from ayder_cli.providers.impl import ollama as ollama_impl
from ayder_cli.providers.impl import ollama_inspector


def call(name: str, arguments: dict) -> dict:
    """One native tool call as the server sends it: whole, arguments decoded."""
    return {"function": {"name": name, "arguments": arguments}}


def event(content: str = "", *, thinking: str = "", calls: tuple | list = (), done: bool = False,
          **fields: Any) -> dict:
    """One line of a streamed chat reply; ``fields`` are the counters of the last one."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if thinking:
        message["thinking"] = thinking
    if calls:
        message["tool_calls"] = list(calls)
    return {"model": "m", "created_at": "2026-12-20T00:00:00Z", "message": message, "done": done,
            **fields}


def ndjson(*events: dict) -> bytes:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode()


def stream(*events: dict) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "application/x-ndjson"}, content=ndjson(*events)
    )


def refused(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": message})


def show(family: str = "llama", maximum: int = 32768) -> dict:
    return {"model_info": {f"{family}.context_length": maximum}, "capabilities": ["tools"],
            "details": {"family": family, "quantization_level": "Q4_K_M"}}


class OllamaServer:
    """Answers ``/api/chat`` from ``replies`` in order (the last one repeats) and ``/api/show``,
    ``/api/ps`` and ``/api/tags`` from ``metadata``, by path.

    A reply is a ``Response``, an exception to raise, or a function of the request body that
    returns either.
    """

    def __init__(self, *replies: Any, **metadata: Any) -> None:
        self._replies = replies
        self._metadata: dict[str, Any] = {"show": show(), **metadata}
        self.requests: list[httpx.Request] = []
        self.chats: list[dict] = []
        self.lookups: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint != "chat":
            self.lookups.append(endpoint)
            return self._answer(self._metadata[endpoint], request)
        self.chats.append(json.loads(request.content))
        return self._answer(
            self._replies[min(len(self.chats), len(self._replies)) - 1], request
        )

    @staticmethod
    def _answer(reply: Any, request: httpx.Request) -> httpx.Response:
        if callable(reply) and not isinstance(reply, httpx.Response):
            reply = reply(json.loads(request.content or b"null"))
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply) if isinstance(reply, dict) else reply

    def client(self, host: str | None = "http://ollama.test", **kwargs: Any) -> ollama.AsyncClient:
        """The SDK's own client, sending to this server."""
        return ollama.AsyncClient(host, transport=httpx.MockTransport(self), **kwargs)

    def patch(self, monkeypatch) -> OllamaServer:
        """Give the driver and its inspector SDK clients that send here; their host is theirs."""
        factory: Callable[..., ollama.AsyncClient] = self.client
        monkeypatch.setattr(ollama_impl, "AsyncClient", factory)
        monkeypatch.setattr(ollama_inspector, "AsyncClient", factory)
        return self
