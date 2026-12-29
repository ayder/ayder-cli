"""A connection to Gemini that drops before the reply is retried over aiohttp too.

google-genai uses aiohttp where it is installed. Its real client runs here; only
``aiohttp.ClientSession._request`` is replaced, by one that answers from a script.
"""

import json
from unittest.mock import Mock

import aiohttp
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers.impl.gemini import GeminiProvider
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.providers.llm_http_fakes import RecordingSleep, drain


def _reply(text: str, *, drops: bool = False) -> Mock:
    async def body():
        event = {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]}
        yield f"data: {json.dumps(event)}\r\n\r\n".encode()
        if drops:
            raise aiohttp.ClientPayloadError("Response payload is not completed")

    response = Mock(spec=aiohttp.ClientResponse, status=200, headers={})
    response.content = Mock(iter_any=body)
    return response


@pytest.mark.asyncio
async def test_a_drop_before_the_reply_is_retried(monkeypatch):
    """Baseline regression: the turn ended with a ClientPayloadError."""
    replies = [_reply("", drops=True), _reply("ok")]

    async def _request(self, method, url, **kwargs):
        return replies.pop(0)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", _request)
    driver = GeminiProvider(Config(provider="p", driver="google", api_key="k", model="m"))
    provider = RetryingProvider(driver, RetryConfig(max_attempts=2), sleep=RecordingSleep())

    assert await drain(provider.stream_with_tools([{"role": "user", "content": "hi"}], "m")) == "ok"
    assert replies == []
