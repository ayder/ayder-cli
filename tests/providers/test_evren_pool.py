"""An evren profile's request pool follows the limit evren reports.

A concurrency 429 lowers the profile's pool to the reported limit; each
completed request raises it by one, never above ``max_concurrent_requests``
(no ceiling when 0). The fake server holds requests open while the test counts
how many are in flight, so no completion changes the pool during a count.
"""

from __future__ import annotations

import asyncio
import itertools

import httpx2 as httpx
import pytest

from ayder_cli.application.runtime_factory import _maybe_wrap_with_retry
from ayder_cli.core.config import Config
from ayder_cli.providers.impl.openai import OpenAIProvider
from tests.providers.llm_http_fakes import drain, patch_openai, status, stream_ok
from tests.providers.test_evren_limits import EVREN, evren_429

MESSAGES = [{"role": "user", "content": "hi"}]
_names = itertools.count()


class Server:
    """Answers the queued responses first, then streams "ok" once the gate is open."""

    def __init__(self, first: list[httpx.Response]) -> None:
        self.first = first
        self.now = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.first:
            return self.first.pop(0)
        self.now += 1
        try:
            await self.gate.wait()
        finally:
            self.now -= 1
        return stream_ok("openai")

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def _refusal(limit: int) -> httpx.Response:
    return status(429, body=evren_429(limit), headers={"Retry-After": "0"})


async def _request(cfg: Config) -> None:
    provider = _maybe_wrap_with_retry(OpenAIProvider(cfg), cfg, None)
    assert await drain(provider.stream_with_tools(MESSAGES, "m")) == "ok"


async def _in_flight(server: Server, cfg: Config, requests: int) -> int:
    """Start ``requests`` at once, count the ones the server holds, then let all finish."""
    server.gate.clear()
    tasks = [asyncio.create_task(_request(cfg)) for _ in range(requests)]
    await asyncio.sleep(0.1)
    count = server.now
    server.gate.set()
    await asyncio.gather(*tasks)
    return count


def _setup(monkeypatch, limit: int, refusal_limit: int) -> tuple[Server, Config]:
    server = Server([_refusal(refusal_limit)])
    patch_openai(monkeypatch, server)
    cfg = Config(provider=f"evren-pool-{next(_names)}", driver="openai", base_url=EVREN,
                 api_key="k", model="m", max_concurrent_requests=limit)
    return server, cfg


@pytest.mark.asyncio
async def test_a_refusal_lowers_the_pool_and_a_completion_raises_it(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=0, refusal_limit=2)

    await _request(cfg)  # refused (limit 2), retried, completed: 2 + 1

    assert await _in_flight(server, cfg, 5) == 3


@pytest.mark.asyncio
async def test_the_pool_never_grows_past_the_configured_limit(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=4, refusal_limit=2)

    for _ in range(5):  # refused once, then five completions: 2 + 5 > 4
        await _request(cfg)

    assert await _in_flight(server, cfg, 7) == 4
