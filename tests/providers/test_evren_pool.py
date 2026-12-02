"""An evren profile's request pool follows the limit evren reports.

A concurrency 429 sets the profile's pool to the reported limit N. The pool
grows by one only after N completed requests that took their slot after the
latest refusal, and never past ``max_concurrent_requests`` (no ceiling when 0).
The fake server holds requests open while the test counts how many are in
flight, so no completion changes the pool during a count.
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
    """Refuses the requests numbered in ``refuse`` (1-based, in arrival order) with an
    evren 429 reporting ``limit``; streams "ok" to the others once the gate is open."""

    def __init__(self, refuse: dict[int, int]) -> None:
        self.refuse = refuse
        self.arrived = 0
        self.now = 0
        self.gate = asyncio.Event()
        self.gate.set()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.arrived += 1
        if self.arrived in self.refuse:
            limit = self.refuse[self.arrived]
            return status(429, body=evren_429(limit), headers={"Retry-After": "0"})
        self.now += 1
        try:
            await self.gate.wait()
        finally:
            self.now -= 1
        return stream_ok("openai")

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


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


def _setup(monkeypatch, limit: int, refuse: dict[int, int]) -> tuple[Server, Config]:
    server = Server(refuse)
    patch_openai(monkeypatch, server)
    cfg = Config(provider=f"evren-pool-{next(_names)}", driver="openai", base_url=EVREN,
                 api_key="k", model="m", max_concurrent_requests=limit)
    return server, cfg


@pytest.mark.asyncio
async def test_a_refusal_sets_the_pool_to_the_reported_limit(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=0, refuse={1: 2})

    await _request(cfg)  # refused (limit 2), retried, completed: 1 of 2 counted

    assert await _in_flight(server, cfg, 5) == 2


@pytest.mark.asyncio
async def test_the_pool_grows_by_one_after_a_full_pool_of_completions(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=0, refuse={1: 2})

    await _request(cfg)
    await _request(cfg)  # 2 of 2 counted: the pool grows to 3

    assert await _in_flight(server, cfg, 5) == 3


@pytest.mark.asyncio
async def test_requests_in_flight_at_the_refusal_do_not_count(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=0, refuse={4: 2})
    server.gate.clear()
    early = [asyncio.create_task(_request(cfg)) for _ in range(3)]
    await asyncio.sleep(0.1)  # requests 1-3 are held by the server
    refused = asyncio.create_task(_request(cfg))  # request 4 is refused (limit 2)
    await asyncio.sleep(0.1)
    server.gate.set()
    await asyncio.gather(*early, refused)  # 1-3 do not count; 4's retry counts 1 of 2

    assert await _in_flight(server, cfg, 5) == 2


@pytest.mark.asyncio
async def test_the_pool_never_grows_past_the_configured_limit(monkeypatch):
    server, cfg = _setup(monkeypatch, limit=4, refuse={1: 2})

    for _ in range(12):  # refused once, then enough completions to pass 4 without a ceiling
        await _request(cfg)

    assert await _in_flight(server, cfg, 7) == 4
