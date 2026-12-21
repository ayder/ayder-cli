"""Tests for reactive fallback on classified Ollama tool bugs."""

from unittest.mock import MagicMock

import pytest
from ollama import ResponseError

from ayder_cli.providers.impl.ollama import OllamaProvider
from ayder_cli.providers.impl.ollama_drivers._errors import OllamaServerToolBug
from tests.providers.ollama_http import OllamaServer, event, show, stream

# Arbitrary server-side tail text appended to a classified signature: the
# fallback record must carry the exception TYPE and none of this.
SERVER_ERROR_SENTINEL = "near-token=hunter2-LEAKCANARY"


def _config():
    cfg = MagicMock()
    cfg.base_url = "http://localhost:11434"
    cfg.api_key = ""
    cfg.chat_protocol = "ollama"
    return cfg


def _server(monkeypatch, *replies) -> OllamaServer:
    return OllamaServer(*replies, show=show("qwen3")).patch(monkeypatch)


async def _collect(provider, chunks: list, model: str = "qwen3.6:latest") -> None:
    async for chunk in provider.stream_with_tools(
        messages=[{"role": "user", "content": "hi"}],
        model=model,
        tools=[{"type": "function", "function": {"name": "x"}}],
    ):
        chunks.append(chunk)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_message",
    [
        "XML syntax error on line 43: unexpected EOF",
        "failed to parse JSON: unexpected end of JSON input",
    ],
)
async def test_fallback_engages_when_uncommitted_tool_bug(
    monkeypatch, error_message, loguru_caplog
):
    # The classified signature still matches (substring), but the raised text
    # now carries arbitrary upstream tail content that must never be logged.
    server = _server(
        monkeypatch,
        stream({"error": f"{error_message} {SERVER_ERROR_SENTINEL}"}),
        stream(event("recovered", done=True)),
    )
    chunks: list = []

    await _collect(OllamaProvider(_config()), chunks)

    assert len(server.chats) == 2
    assert any("recovered" in chunk.content for chunk in chunks)

    # The fallback record names the failure TYPE, never the server's text.
    hits = [r for r in loguru_caplog.records if "failed mid-stream" in r["message"]]
    assert hits, "fallback record never emitted"
    assert "error_type=OllamaServerToolBug" in hits[0]["message"]
    assert SERVER_ERROR_SENTINEL not in loguru_caplog.text
    assert error_message not in loguru_caplog.text


@pytest.mark.asyncio
async def test_fallback_does_not_engage_after_committed_chunk(monkeypatch):
    server = _server(
        monkeypatch,
        stream(event("committed text"), {"error": "XML syntax error: unexpected EOF"}),
    )
    chunks: list = []

    with pytest.raises(OllamaServerToolBug):
        await _collect(OllamaProvider(_config()), chunks)

    assert any("committed" in chunk.content for chunk in chunks)
    assert len(server.chats) == 1


@pytest.mark.asyncio
async def test_fallback_does_not_engage_on_non_tool_bug_error(monkeypatch):
    server = _server(monkeypatch, stream({"error": "internal server error"}))

    with pytest.raises(ResponseError):
        await _collect(OllamaProvider(_config()), [])

    assert len(server.chats) == 1


@pytest.mark.asyncio
async def test_leaf_generic_xml_tool_bug_propagates(monkeypatch):
    cfg = _config()
    cfg.chat_protocol = "xml"
    server = _server(monkeypatch, stream({"error": "XML syntax error: unexpected EOF"}))

    with pytest.raises(OllamaServerToolBug):
        await _collect(OllamaProvider(cfg), [], model="llama3.1:8b")

    assert len(server.chats) == 1
