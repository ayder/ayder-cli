"""One session's limits lookup: ordered, awaitable, and retired with its model (Context 1, step 8).

The drivers here answer a lookup only when the test says so, in any order, and a stubborn one
goes on after it was cancelled, as a blocking client does. Every wait ends on an event.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import importlib.util
from unittest.mock import MagicMock

import httpx2
import pytest

from ayder_cli.context.facts import UNKNOWN_LIMITS, Limits, Stop, Usage
from tests.providers.facts_suite import ChatServer, make_provider, wrap
from tests.providers.llm_http_fakes import patch_openai

REPLY = Usage(120, 8, None, 64, Stop.END, 400)


def _served(window: int) -> Limits:
    return Limits(window, None, None, {"window": "loaded by the server"})


def _session(provider, model="m", **settings):
    found = importlib.util.find_spec("ayder_cli.providers.facts_session")
    assert found is not None, "no owner for a session's lookups"
    from ayder_cli.providers.facts_session import FactsSession

    return FactsSession(provider, model, **settings)


class Lookup:
    """One call of a driver's ``limits``, open until the test answers it."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.finished = asyncio.Event()
        self._answer = asyncio.get_running_loop().create_future()

    async def result(self, stubborn: bool) -> Limits:
        try:
            while True:
                try:
                    return await asyncio.shield(self._answer)
                except asyncio.CancelledError:
                    if not stubborn:
                        raise
        finally:
            self.finished.set()

    async def release(self, limits: Limits) -> None:
        """Answer, and return once the call has handed the answer over."""
        self._answer.set_result(limits)
        await self.finished.wait()


class HeldDriver:
    """Only what a lookup needs of a driver; it need not inherit from AIProvider."""

    def __init__(self, *, stubborn: bool = True) -> None:
        self._stubborn = stubborn
        self.calls = 0
        self.entered: asyncio.Queue[Lookup] = asyncio.Queue()

    async def limits(self, model: str) -> Limits:
        self.calls += 1
        lookup = Lookup(model)
        self.entered.put_nowait(lookup)
        return await lookup.result(self._stubborn)


async def _parked(session) -> asyncio.Task:
    """A task that waits for the session's limits, returned once it waits."""
    entered = asyncio.Event()

    async def wait():
        entered.set()
        return await session.wait(session.snapshot.epoch)

    task = asyncio.create_task(wait())
    await entered.wait()
    assert session.is_waiting(task)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [_served(32768), UNKNOWN_LIMITS], ids=["known", "unknown"])
async def test_switch_epoch_rejects_late_results(late):
    """New interface. A → B → A: the answers of the first A and of B arrive after the second A's,
    although both lookups were cancelled."""
    a, b = HeldDriver(), HeldDriver()
    session = _session(a, "a")
    assert (a.calls, session.snapshot.pending) == (0, False)  # construction asks for nothing

    session.start()
    first = await a.entered.get()
    waiter = await _parked(session)
    epoch = session.snapshot.epoch
    session.record_reply(epoch, REPLY)
    assert session.snapshot.reply == REPLY

    session.switch(b, "b")
    assert (session.snapshot.limits, session.snapshot.reply) == (UNKNOWN_LIMITS, None)
    assert session.snapshot.pending
    assert await waiter == UNKNOWN_LIMITS  # the model it waited for is gone; A never answered
    assert not session.is_waiting(waiter)
    second = await b.entered.get()

    session.switch(a, "a")
    third = await a.entered.get()
    await third.release(_served(8192))
    await second.release(late)
    await first.release(late)
    session.record_reply(epoch, REPLY)  # a reply of the first A

    assert [first.model, second.model, third.model] == ["a", "b", "a"]
    assert session.snapshot.limits == _served(8192)
    assert (session.snapshot.pending, session.snapshot.reply) == (False, None)
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("new", [_served(8192), UNKNOWN_LIMITS], ids=["known", "unknown"])
@pytest.mark.parametrize("old_first", [False, True], ids=["new-first", "old-first"])
async def test_new_sequence_wakes_waiters(old_first, new):
    """New interface. The first request loaded the model with another window: whoever waits on the
    first lookup gets the second one's answer, in either order of arrival."""
    driver = HeldDriver()
    session = _session(driver, driver="ollama")
    session.start()
    initial = await driver.entered.get()
    waiter = await _parked(session)

    session.request_ended(session.snapshot.epoch)
    reloaded = await driver.entered.get()
    if old_first:
        await initial.release(_served(32768))
        assert session.snapshot.pending
        assert not waiter.done()
    await reloaded.release(new)
    assert await waiter == new  # the first lookup may still be open here
    if not old_first:
        await initial.release(_served(32768))

    assert session.snapshot.limits == new
    assert not session.snapshot.pending
    await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, lookups", [("ollama", 2), ("openai", 1), (MagicMock().driver, 1)],
    ids=["ollama", "openai", "loose-mock"],
)
async def test_first_request_asks_again_once(name, lookups):
    """New interface. The window read before the model was loaded stops counting at once, the reply
    stays, and only the first request of an Ollama model asks again."""
    driver = HeldDriver()
    session = _session(driver, driver=name)
    session.start()
    await (await driver.entered.get()).release(_served(32768))
    epoch = session.snapshot.epoch
    session.record_reply(epoch, REPLY)

    session.request_ended(epoch)
    if lookups == 2:
        assert (session.snapshot.limits, session.snapshot.pending) == (UNKNOWN_LIMITS, True)
        await (await driver.entered.get()).release(_served(8192))
    session.request_ended(epoch)

    assert session.snapshot.limits == _served(8192 if lookups == 2 else 32768)
    assert (session.snapshot.pending, session.snapshot.reply) == (False, REPLY)
    await session.aclose()
    assert driver.calls == lookups


@pytest.mark.asyncio
async def test_cancel_one_waiter_and_close():
    """New interface. Cancelling one waiter leaves the lookup to the other; closing ends a pending
    lookup, and its late answer goes nowhere."""
    driver = HeldDriver()
    session = _session(driver, driver="ollama")
    session.start()
    lookup = await driver.entered.get()
    cancelled, waiter = await _parked(session), await _parked(session)

    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not session.is_waiting(cancelled)
    assert session.is_waiting(waiter)
    await lookup.release(_served(32768))
    assert await waiter == _served(32768)
    assert driver.calls == 1

    epoch = session.snapshot.epoch
    session.request_ended(epoch)
    pending, last = await driver.entered.get(), await _parked(session)
    before = asyncio.all_tasks()
    closing = asyncio.create_task(session.aclose())
    assert await last == UNKNOWN_LIMITS  # closing wakes it, the lookup is still open
    assert not closing.done()
    await pending.release(_served(8192))
    await closing
    session.record_reply(epoch, REPLY)

    assert (session.snapshot.limits, session.snapshot.reply) == (UNKNOWN_LIMITS, None)
    assert not session.snapshot.pending
    assert not {task for task in before if not task.done()} - {asyncio.current_task()}


class Failing:
    calls = 0

    async def limits(self, model):
        self.calls += 1
        raise ValueError("plugin bug")


class CancellingItself(Failing):
    async def limits(self, model):
        self.calls += 1
        raise asyncio.CancelledError


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
@pytest.mark.parametrize(
    "case", ["sdk-401", "plugin-error", "plugin-cancel", "old-plugin", "timeout", "no-timeout"]
)
async def test_probe_failure_is_unknown(monkeypatch, loguru_caplog, case, wrapped):
    """New interface. A lookup that fails leaves the limits unknown, after one request, and only a
    plugin's own fault is logged. Without a configured timeout the lookup stays open."""
    server = ChatServer(httpx2, listing=httpx2.Response(401, json={"error": {"message": "no"}}))
    patch_openai(monkeypatch, server)
    seconds = 0.01 if case == "timeout" else 0
    held = HeldDriver(stubborn=False)
    driver = {
        "sdk-401": lambda: make_provider("openai"),
        "plugin-error": Failing,
        "plugin-cancel": CancellingItself,
        "old-plugin": MagicMock,
    }.get(case, lambda: held)()
    # A loose runtime's settings are mocks: neither a driver's name nor a number.
    settings = (
        {"driver": MagicMock(), "timeout": MagicMock()} if case == "old-plugin"
        else {"timeout": seconds}
    )
    session = _session(
        wrap(driver, request_timeout_seconds=seconds) if wrapped else driver, **settings
    )
    session.start()
    expected = UNKNOWN_LIMITS
    if case == "no-timeout":
        lookup, waiter = await held.entered.get(), await _parked(session)
        await lookup.release(expected := _served(8192))
        assert await waiter == expected

    assert await session.wait(session.snapshot.epoch) == expected
    assert (session.snapshot.limits, session.snapshot.pending) == (expected, False)
    asked = len(server.lookups) if case == "sdk-401" else getattr(driver, "calls", 0)
    assert case == "old-plugin" or asked == 1
    logged = loguru_caplog.only("ERROR").messages
    assert logged == (["Model limits lookup failed"] if case == "plugin-error" else [])
    await session.aclose()
