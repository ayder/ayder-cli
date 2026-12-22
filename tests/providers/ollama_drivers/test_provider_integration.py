"""Integration tests for OllamaProvider driver routing."""

import json
from unittest.mock import MagicMock

import httpx
import pytest
from ollama import ResponseError

from ayder_cli.providers.impl.ollama import OllamaProvider
from tests.providers.ollama_http import OllamaServer, event, refused, stream

READ_FILE = [{"type": "function", "function": {"name": "read_file"}}]


def _config(model: str, chat_protocol: str = "ollama"):
    cfg = MagicMock()
    cfg.base_url = "http://localhost:11434"
    cfg.api_key = ""
    cfg.model = model
    cfg.chat_protocol = chat_protocol
    return cfg


def _ok() -> httpx.Response:
    return stream(event(
        "ok", done=True, prompt_eval_count=5, prompt_eval_duration=100, eval_count=3,
        eval_duration=50, load_duration=0,
    ))


async def _request(provider, role="user", content="hi"):
    async for _ in provider.stream_with_tools(
        messages=[{"role": role, "content": content}], model="llama3.1:8b", tools=READ_FILE,
    ):
        pass


def _shown(server: OllamaServer) -> list[str]:
    """The model named in each ``/api/show`` request."""
    return [json.loads(r.content)["model"] for r in server.requests if r.url.path == "/api/show"]


@pytest.mark.asyncio
async def test_provider_routes_through_drivers(monkeypatch):
    server = OllamaServer(_ok()).patch(monkeypatch)

    await _request(OllamaProvider(_config("llama3.1:8b")))

    [body] = server.chats
    assert [t["function"]["name"] for t in body["tools"]] == ["read_file"]
    assert body["think"] is True
    assert _shown(server) == ["llama3.1:8b"]


@pytest.mark.asyncio
async def test_chat_protocol_xml_forces_generic_xml_driver(monkeypatch):
    server = OllamaServer(_ok()).patch(monkeypatch)

    await _request(OllamaProvider(_config("llama3.1:8b", chat_protocol="xml")), "system", "base")

    [body] = server.chats
    assert body["tools"] == []
    assert body["think"] is True
    # The tools travel in the system message instead.
    [system] = [message for message in body["messages"] if message["role"] == "system"]
    assert system["content"].startswith("base")
    assert "read_file" in system["content"]
    assert server.lookups == []


@pytest.mark.asyncio
async def test_provider_sends_configured_think_false(monkeypatch):
    cfg = _config("llama3.1:8b")
    cfg.think = False
    server = OllamaServer(_ok()).patch(monkeypatch)

    await _request(OllamaProvider(cfg))

    assert [body["think"] for body in server.chats] == [False]


async def _native(provider) -> list:
    return [
        chunk
        async for chunk in provider._stream_native(
            messages=[{"role": "user", "content": "hi"}],
            model="llama3.1:8b",
            tools=None,
            options=None,
        )
    ]


@pytest.mark.asyncio
async def test_native_retries_with_think_false_when_model_rejects_thinking(monkeypatch):
    cfg = _config("llama3.1:8b")
    cfg.think = True
    server = OllamaServer(
        refused(400, "thinking is not supported by this model"), _ok()
    ).patch(monkeypatch)

    results = await _native(OllamaProvider(cfg))

    assert [body["think"] for body in server.chats] == [True, False]
    assert results[0].content == "ok"


@pytest.mark.asyncio
async def test_native_does_not_retry_thinking_error_after_committed_output(monkeypatch):
    server = OllamaServer(
        stream(event("partial"), {"error": "thinking is not supported by this model"})
    ).patch(monkeypatch)

    with pytest.raises(ResponseError):
        await _native(OllamaProvider(_config("llama3.1:8b")))

    assert [body["think"] for body in server.chats] == [True]


@pytest.mark.asyncio
async def test_driver_resolution_is_cached_across_turns(monkeypatch):
    server = OllamaServer(_ok()).patch(monkeypatch)
    provider = OllamaProvider(_config("llama3.1:8b"))

    for _ in range(2):
        await _request(provider)

    assert len(server.chats) == 2
    assert _shown(server) == ["llama3.1:8b"]
