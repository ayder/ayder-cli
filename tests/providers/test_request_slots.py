"""Requests on one profile share a pool of ``max_concurrent_requests`` slots.

The main chat and every agent build their own provider through
``_maybe_wrap_with_retry``; the pool is per profile, so together they never have
more requests in flight than the profile allows. A request gives its slot back
while it waits to retry, and waiting for a slot is not a stall.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest

from ayder_cli.application.runtime_factory import _maybe_wrap_with_retry
from ayder_cli.core.config import Config, RetryConfigSection
from ayder_cli.providers.base import AIProvider, NormalizedStreamChunk
from ayder_cli.providers.retry import ProviderStallTimeout

_names = itertools.count()


def _config(limit: int, **retry) -> Config:
    # A fresh profile name per test: pools are process-wide.
    return Config(provider=f"slots-test-{next(_names)}", driver="openai",
                  base_url="http://localhost:1/v1", api_key="k", model="m",
                  max_concurrent_requests=limit, retry=RetryConfigSection(**retry))


class Busy(Exception):
    """A retryable failure, named in the test's retry_on_names."""


class FakeProvider(AIProvider):
    """Streams one "ok" chunk after ``hold`` seconds; counts requests in flight."""

    def __init__(self, tracker: dict, hold: float = 0.0, fail_first: bool = False,
                 chunks: int = 1, label: str = "") -> None:
        self.tracker, self.hold, self.fail_first = tracker, hold, fail_first
        self.chunks, self.label = chunks, label

    async def chat(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError

    async def list_models(self):  # pragma: no cover - not used
        return []

    async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        t = self.tracker
        t["now"] += 1
        t["max"] = max(t["max"], t["now"])
        try:
            if self.fail_first:
                self.fail_first = False
                t["events"].append(f"{self.label} busy")
                raise Busy()
            for _ in range(self.chunks):
                await asyncio.sleep(self.hold)
                yield NormalizedStreamChunk(content="ok")
        finally:
            t["now"] -= 1


def _tracker() -> dict:
    return {"now": 0, "max": 0, "events": []}


async def _run(provider, label: str, events: list[str]) -> None:
    async for _ in provider.stream_with_tools([{"role": "user", "content": "hi"}], "m"):
        pass
    events.append(f"{label} done")


@pytest.mark.asyncio
async def test_main_chat_and_agents_share_the_profile_limit():
    cfg = _config(2)
    tracker = _tracker()
    main = _maybe_wrap_with_retry(FakeProvider(tracker, hold=0.05), cfg, None)
    agent = _maybe_wrap_with_retry(FakeProvider(tracker, hold=0.05), cfg, None)

    await asyncio.gather(*(_run(p, "r", tracker["events"]) for p in (main, main, agent)))

    assert tracker["max"] == 2


@pytest.mark.asyncio
async def test_a_request_waiting_to_retry_gives_its_slot_back():
    cfg = _config(1, retry_on_names=["Busy"], initial_delay_seconds=0.3,
                  max_delay_seconds=0.3, jitter=False)
    tracker = _tracker()
    first = _maybe_wrap_with_retry(FakeProvider(tracker, fail_first=True, label="A"), cfg, None)
    second = _maybe_wrap_with_retry(FakeProvider(tracker, label="B"), cfg, None)

    async def second_after_first_failed():
        await asyncio.sleep(0.05)
        await _run(second, "B", tracker["events"])

    await asyncio.gather(_run(first, "A", tracker["events"]), second_after_first_failed())

    assert tracker["events"] == ["A busy", "B done", "A done"]


@pytest.mark.asyncio
async def test_waiting_for_a_slot_is_not_a_stall():
    # Retry off: a stall raises at once instead of being retried, and the pool
    # still applies (the provider is wrapped for the pool alone).
    cfg = _config(1, enabled=False).model_copy(update={"request_timeout_seconds": 0.2})
    tracker = _tracker()
    streaming = _maybe_wrap_with_retry(FakeProvider(tracker, hold=0.15, chunks=3), cfg, None)
    waiting = _maybe_wrap_with_retry(FakeProvider(tracker, hold=0.01), cfg, None)

    async def waiting_after_first_started():
        await asyncio.sleep(0.02)
        await _run(waiting, "B", tracker["events"])

    try:
        await asyncio.gather(_run(streaming, "A", tracker["events"]), waiting_after_first_started())
    except ProviderStallTimeout:
        pytest.fail("a request waiting for a slot was treated as a stall")

    assert tracker["events"] == ["A done", "B done"]
