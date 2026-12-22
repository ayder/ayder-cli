"""The openai and anthropic drivers leave retrying to RetryingProvider alone.

Before 2.5.9 each SDK retried a 429 twice by itself under every ayder attempt,
so one busy server answer turned into three requests per attempt. Status codes
the SDKs used to retry (408, 409) stay retryable through ayder's layer.
"""

import anthropic
import openai
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers.impl.claude import ClaudeProvider
from ayder_cli.providers.impl.openai import OpenAIProvider
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.providers.llm_http_fakes import (
    RecordingSleep,
    Script,
    drain,
    patch_anthropic,
    patch_openai,
    status,
    stream_ok,
)

MESSAGES = [{"role": "user", "content": "hi"}]
# Without a cap Claude's driver asks for the model's maximum first; these scripts answer chats.
OPTIONS = {"max_output_tokens": 1024}


def _provider(driver: str, monkeypatch, script: Script):
    if driver == "openai":
        patch_openai(monkeypatch, script)
        cfg = Config(provider="p", driver="openai", base_url="https://llm.test/v1",
                     api_key="k", model="m")
        return OpenAIProvider(cfg)
    patch_anthropic(monkeypatch, script)
    cfg = Config(provider="p", driver="anthropic", api_key="k", model="m")
    return ClaudeProvider(cfg)


def _retrying(inner, attempts: int) -> RetryingProvider:
    cfg = RetryConfig(max_attempts=attempts, initial_delay_seconds=0, max_delay_seconds=0)
    return RetryingProvider(inner, cfg, sleep=RecordingSleep())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("driver", "error"),
    [("openai", openai.RateLimitError), ("anthropic", anthropic.RateLimitError)],
)
async def test_one_request_per_attempt_on_429(driver, error, monkeypatch):
    script = Script([status(429)])
    provider = _retrying(_provider(driver, monkeypatch, script), attempts=2)

    with pytest.raises(error):
        await drain(provider.stream_with_tools(MESSAGES, "m", options=OPTIONS))

    assert len(script.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["openai", "anthropic"])
@pytest.mark.parametrize("code", [408, 409])
async def test_408_and_409_are_still_retried(driver, code, monkeypatch):
    script = Script([status(code), stream_ok(driver)])
    provider = _retrying(_provider(driver, monkeypatch, script), attempts=2)

    assert await drain(provider.stream_with_tools(MESSAGES, "m", options=OPTIONS)) == "ok"
