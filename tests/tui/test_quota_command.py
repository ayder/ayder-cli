"""/quota: the evren account's concurrency and token quota.

The quota body is the live answer of 2026-12-02; the per-model variant fills the
fields that answer left null. HTTP is faked below the real openai client.
"""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import openai
import pytest

from ayder_cli.core.config import Config
from ayder_cli.providers import evren
from ayder_cli.tui.commands import handle_quota
from tests.providers.llm_http_fakes import Script
from tests.providers.test_evren_limits import EVREN

import httpx2 as httpx

LIVE_QUOTA = {
    "used_tokens": 4544, "cap": 2500000, "window_minutes": 5,
    "reset_at": "2026-12-01T23:51:00+00:00", "usage_ratio": 0.0018176, "level": "ok",
    "held_cr": "0.1292", "remaining_cr": "1199.5437",
    "daily_used_tokens": 3970472, "daily_limit_tokens": 10000000,
    "daily_remaining_tokens": 6029528, "daily_reset_at": "2026-12-02T00:00:00Z",
    "concurrent_requests": 4, "concurrency_limit": 8,
    "model": None, "model_concurrent_requests": None, "model_concurrency_limit": None,
    "fair_share_active": None,
}


class Chat:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def add_system_message(self, text: str) -> None:
        self.messages.append(text)

    def add_command_output(self, text: str) -> None:
        self.messages.append(text)


def _app(monkeypatch, base_url: str, quota: dict) -> tuple[SimpleNamespace, Script]:
    script = Script([httpx.Response(200, json=quota)])

    def make_client(config: Config) -> openai.AsyncOpenAI:
        return openai.AsyncOpenAI(base_url=config.base_url, api_key=config.api_key,
                                  max_retries=0, http_client=script.http_client())

    monkeypatch.setattr(evren, "make_client", make_client)
    config = Config(provider="evren", driver="openai", base_url=base_url, api_key="k", model="m")
    return SimpleNamespace(config=config), script


async def _quota(monkeypatch, base_url: str, quota: dict) -> tuple[str, Script]:
    app, script = _app(monkeypatch, base_url, quota)
    chat = Chat()
    handle_quota(app, "", chat)
    await asyncio.sleep(0.1)
    return "\n".join(chat.messages), script


@pytest.mark.asyncio
async def test_shows_concurrency_and_token_quota(monkeypatch):
    shown, script = await _quota(monkeypatch, EVREN, LIVE_QUOTA)

    assert [(r.method, r.url.path) for r in script.requests] == [("GET", "/v1/quota")]
    assert shown.startswith("**evren quota**\n\n")
    assert "- Concurrent requests: 4 of 8" in shown
    assert "- 5-minute window: 4,544 of 2,500,000 tokens (resets 2026-12-01 23:51 UTC)" in shown
    assert "- Daily tokens: 3,970,472 of 10,000,000 (resets 2026-12-02 00:00 UTC)" in shown
    assert "This model" not in shown


@pytest.mark.asyncio
async def test_shows_the_model_share_when_reported(monkeypatch):
    quota = copy.deepcopy(LIVE_QUOTA)
    quota.update(model="deepseek-v4.1-flash", model_concurrent_requests=1,
                 model_concurrency_limit=2, fair_share_active=True)

    shown, _ = await _quota(monkeypatch, EVREN, quota)

    assert "This model (deepseek-v4.1-flash): 1 of 2, fair share active" in shown


@pytest.mark.asyncio
async def test_other_profiles_are_refused_without_a_request(monkeypatch):
    shown, script = await _quota(monkeypatch, "https://llm.test/v1", LIVE_QUOTA)

    assert shown == "/quota is available for the evren profile only."
    assert script.requests == []
