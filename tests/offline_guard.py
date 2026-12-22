"""Keeps the provider SDKs off the network in every test (Context 1, step 11).

ayder looks a model's limits up when a session starts, so any test that builds a real app or runtime
makes provider requests. The guard stands where the SDKs' default clients would open a connection:
the transports of ``httpx`` (ollama, zhipuai) and ``httpx2`` (openai, anthropic), ``aiohttp``'s
session (google-genai) and the adapter of ``requests`` (dashscope). It answers metadata from memory
and refuses everything else. A test that injects its own ``MockTransport`` or client never comes
here. One request is passed on: ``tiktoken`` fetches its public vocabulary where no copy is cached.

``pytest.fail`` raises a ``BaseException``, which no SDK's ``except Exception`` swallows. A task that
nobody awaits still can, so each refusal is also recorded, and the fixture fails the test at its end
for every refusal the test did not take with ``take_refusals()``.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import aiohttp
import httpx
import httpx2
import pytest
import requests

GUARD_MODEL = "guard-model"
LOADABLE = {"model_info": {"llama.context_length": 32768}, "capabilities": ["tools"],
            "details": {"family": "llama", "quantization_level": "Q4_K_M"}}
OPENAI_LIMITS = {"context_window": 1048576, "max_output_tokens": 393216}
ANTHROPIC_LIMITS = {"max_input_tokens": 1000000, "max_tokens": 64000}
GOOGLE_LIMITS = {"inputTokenLimit": 1048576, "outputTokenLimit": 65536}

_CHATS = (
    "/api/chat", "/chat/completions", "/messages", ":generateContent", ":streamGenerateContent",
    "/aigc/text-generation/generation", "/aigc/multimodal-generation/generation",
)
_VOCABULARY = "https://openaipublic.blob.core.windows.net/encodings/"


@dataclass(frozen=True)
class Seen:
    """One request: nothing of its address, headers or body, which may hold a key."""

    stack: str
    method: str
    route: str


class OfflineGuard:
    """What reached the default clients in one test."""

    def __init__(self) -> None:
        self.requests: list[Seen] = []
        self._refused: list[tuple[str, Seen]] = []

    def routes(self, stack: str) -> list[str]:
        return [seen.route for seen in self.requests if seen.stack == stack]

    def refused(self) -> list[Seen]:
        return [seen for _, seen in self._refused]

    def take_refusals(self) -> list[Seen]:
        """The refusals so far. The test expected them, so they no longer fail it."""
        taken, self._refused = self.refused(), []
        return taken

    def check(self) -> None:
        """Fail the test for a refusal it did not take, whichever task or thread met it."""
        if self._refused:
            pytest.fail("; ".join(
                f"{why} ({seen.stack} {seen.method} {seen.route})" for why, seen in self._refused
            ), pytrace=False)

    def answer(
        self, stack: str, method: str, url: Any, headers: Any, read_body: Callable[[], Any]
    ) -> dict:
        """The JSON answer to one request, or the failure that refuses it. The body is read only
        for the route that needs it: a streamed one cannot be."""
        path = "/" + urlsplit(str(url)).path.strip("/")
        route, payload = _route(method, path, {name.lower() for name in headers or ()}, read_body)
        seen = Seen(stack, method, route)
        self.requests.append(seen)
        if payload is None:
            why = "unexpected provider chat" if route == "chat" else "unexpected network request"
            self._refused.append((why, seen))
            pytest.fail(why, pytrace=False)
        return payload


def _route(
    method: str, path: str, headers: set[str], read_body: Callable[[], Any]
) -> tuple[str, dict | None]:
    """The request's category and its answer, None where it is refused. Only the path's end counts:
    a profile's host and any prefix before the API are its own."""
    if method == "POST":
        if path.endswith(_CHATS):
            return "chat", None
        if path.endswith("/api/show"):
            try:
                asked = json.loads(read_body())
            except (ValueError, TypeError, httpx.RequestNotRead, httpx2.RequestNotRead):
                asked = None
            if not isinstance(asked, dict):
                return "other", None
            known = asked.get("model") == GUARD_MODEL
            return "show", LOADABLE if known else {"model_info": {}, "details": {}}
    if method == "GET":
        if path.endswith(("/api/ps", "/api/tags")):
            return path.rsplit("/", 1)[-1], {"models": []}
        parent, _, last = path.rpartition("/")
        if last == "models":
            return "models", _model_list(headers)
        if parent.endswith("/models"):
            entry = _model(headers, last)
            return ("model", entry) if entry else ("other", None)
    return "other", None


def _model(headers: set[str], name: str) -> dict | None:
    """``name``'s own entry, for the two SDKs that ask for one. Google and Anthropic use the same
    path, so the SDK's header tells them apart. A model the guard does not know has no figures."""
    if "x-goog-api-client" in headers:
        return {"name": f"models/{name}", **(GOOGLE_LIMITS if name == GUARD_MODEL else {})}
    if "anthropic-version" in headers:
        return {"type": "model", "id": name, "display_name": name, "lifecycle": "active",
                "created_at": "2026-01-01T00:00:00Z",
                **(ANTHROPIC_LIMITS if name == GUARD_MODEL else {})}
    return None


def _model_list(headers: set[str]) -> dict:
    if entry := _model(headers, GUARD_MODEL):
        return {"models": [entry]} if "name" in entry else {"data": [entry], "has_more": False}
    return {"object": "list", "data": [
        {"id": GUARD_MODEL, "object": "model", "created": 0, "owned_by": "guard", **OPENAI_LIMITS}
    ]}


def install(monkeypatch: pytest.MonkeyPatch) -> OfflineGuard:
    """Put a new guard in front of all four stacks."""
    guard = OfflineGuard()

    for lib in (httpx, httpx2):
        def answer(request: Any, lib: Any = lib) -> Any:
            payload = guard.answer(
                lib.__name__, request.method, request.url, request.headers,
                lambda: request.content,
            )
            return lib.Response(200, json=payload, request=request)

        async def handle_async_request(self: Any, request: Any, answer: Any = answer) -> Any:
            return answer(request)

        def handle_request(self: Any, request: Any, answer: Any = answer) -> Any:
            return answer(request)

        monkeypatch.setattr(lib.AsyncHTTPTransport, "handle_async_request", handle_async_request)
        monkeypatch.setattr(lib.HTTPTransport, "handle_request", handle_request)

    # The Google SDK reads this method's signature and checks the response's class.
    @functools.wraps(aiohttp.ClientSession._request)
    async def _request(self: Any, method: str, str_or_url: Any, **kwargs: Any) -> Any:
        payload = guard.answer(
            "aiohttp", method.upper(), str_or_url, kwargs.get("headers"),
            lambda: kwargs.get("data"),
        )
        response = Mock(spec=aiohttp.ClientResponse)
        response.status, response.headers = 200, {"Content-Type": "application/json"}
        response.text = AsyncMock(return_value=json.dumps(payload))
        response.json = AsyncMock(return_value=payload)
        return response

    monkeypatch.setattr(aiohttp.ClientSession, "_request", _request)

    connect = requests.adapters.HTTPAdapter.send

    def send(self: Any, request: Any, **kwargs: Any) -> requests.Response:
        if request.method == "GET" and request.url.startswith(_VOCABULARY):
            return connect(self, request, **kwargs)
        payload = guard.answer(
            "requests", request.method, request.url, request.headers, lambda: request.body
        )
        response = requests.Response()
        response.status_code, response.url, response.request = 200, request.url, request
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return guard
