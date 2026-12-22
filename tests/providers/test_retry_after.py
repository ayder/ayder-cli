"""RetryingProvider waits as long as the server's Retry-After header says.

Evren (17 Nov 2026) answers an over-limit request with 429 and Retry-After and
asks clients to wait that long; ayder's own backoff is the fallback.
"""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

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
# The default backoff's first delay lies in [5, 10] s (initial 10, equal jitter).
BACKOFF = RetryConfig()


def _openai(monkeypatch, script: Script) -> OpenAIProvider:
    patch_openai(monkeypatch, script)
    return OpenAIProvider(Config(provider="p", driver="openai", base_url="https://llm.test/v1",
                                 api_key="k", model="m"))


async def _delays(inner, sleep: RecordingSleep) -> list[float]:
    provider = RetryingProvider(inner, BACKOFF, sleep=sleep)
    assert await drain(provider.stream_with_tools(MESSAGES, "m", options=OPTIONS)) == "ok"
    return sleep.delays


@pytest.mark.asyncio
async def test_waits_retry_after_seconds(monkeypatch):
    script = Script([status(429, headers={"Retry-After": "7"}), stream_ok("openai")])

    assert await _delays(_openai(monkeypatch, script), RecordingSleep()) == [7.0]


@pytest.mark.asyncio
async def test_waits_until_retry_after_date(monkeypatch):
    when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=30)
    header = {"Retry-After": format_datetime(when, usegmt=True)}
    script = Script([status(429, headers=header), stream_ok("openai")])

    [delay] = await _delays(_openai(monkeypatch, script), RecordingSleep())

    assert 28 <= delay <= 30


@pytest.mark.asyncio
async def test_backoff_without_retry_after(monkeypatch):
    script = Script([status(429), stream_ok("openai")])

    [delay] = await _delays(_openai(monkeypatch, script), RecordingSleep())

    assert 5 <= delay <= 10


@pytest.mark.asyncio
async def test_anthropic_waits_retry_after_seconds(monkeypatch):
    script = Script([status(429, headers={"Retry-After": "7"}), stream_ok("anthropic")])
    patch_anthropic(monkeypatch, script)
    inner = ClaudeProvider(Config(provider="p", driver="anthropic", api_key="k", model="m"))

    assert await _delays(inner, RecordingSleep()) == [7.0]
