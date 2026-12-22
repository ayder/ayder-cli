"""RetryingProvider passes facts and refusals through unchanged (Context 1, step 2).

The wrapper forwards the driver's optional methods, never sends a refused request again whatever
the settings name as retryable, and closes the driver's stream with its own before it gives the
request slot back.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import gc

import httpx
import pytest

from ayder_cli.context.facts import ContextOverflow, Limits, Stop, Usage
from ayder_cli.providers.base import (
    AIProvider,
    NormalizedStreamChunk,
    provider_limits,
    provider_request_chars,
)
from ayder_cli.providers.request_slots import RequestSlots
from ayder_cli.providers.retry import (
    RetryConfig,
    RetryingProvider,
    RetryVerdict,
    classify_error,
)
from tests.providers.llm_http_fakes import RecordingSleep

UNKNOWN = Limits(None, None, None, {})
SERVED = Limits(8192, None, 1024, {"window": "a field", "max_output": "another"})


class IteratorWithoutAclose:
    """A plugin's hand-written async iterator: only the iteration protocol."""

    def __init__(self, items):
        self._items = iter(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        for item in self._items:
            if isinstance(item, BaseException):
                raise item
            return item
        raise StopAsyncIteration


class Scripted(AIProvider):
    """Replays one list per attempt; an exception in it is raised where it stands."""

    def __init__(self, *attempts, iterator=False):
        self.attempts, self.iterator, self.calls = attempts, iterator, 0

    async def chat(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError

    def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
        items = self.attempts[self.calls]
        self.calls += 1
        source = IteratorWithoutAclose(items)
        return source if self.iterator else self._generate(source)

    async def _generate(self, source):
        async for item in source:
            yield item


class Reporting(Scripted):
    """A driver with limits and its own way to count a request."""

    async def limits(self, model):
        return SERVED if model == "served" else UNKNOWN

    def request_chars(self, model, messages, tools=None, options=None):
        return 1000 * len(messages) + 10 * len(tools or []) + len(options or {})


def _wrap(inner, *, on_reconnect=None, sleep=None, slots=None, timeout=0.0, **retry):
    retry.setdefault("max_attempts", 2)
    return RetryingProvider(
        inner,
        RetryConfig(initial_delay_seconds=0.0, jitter=False, **retry),
        on_reconnect=on_reconnect,
        sleep=sleep or RecordingSleep(),
        slots=slots,
        request_timeout_seconds=timeout,
    )


async def _collect(provider):
    """The chunks of one stream and the refusal that ended it, or None."""
    chunks = []
    try:
        async for chunk in provider.stream_with_tools([], "m"):
            chunks.append(chunk)
    except ContextOverflow as exc:
        return chunks, exc
    return chunks, None


@pytest.mark.asyncio
async def test_wrapper_forwards_driver_facts():
    """Baseline regression: the wrapper answers with the defaults instead of the driver."""
    inner = Reporting()
    slots = RequestSlots(1)
    wrapped = _wrap(inner, slots=slots)
    request = ("served", [{"role": "user"}] * 3, [{"type": "function"}], {"max_output_tokens": 1})

    async with slots.hold():  # the only slot is taken: a lookup needs none
        limits = await provider_limits(wrapped, "served")

    assert limits == SERVED
    assert provider_request_chars(wrapped, *request) == 3011


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["late-answer", "late-error"])
async def test_lookup_timer_does_not_wait_for_the_driver(fails):
    """Baseline regression: a driver that goes on after its cancellation holds the caller up, who
    then gets what it comes to. Nobody hears of that now, asyncio's own report included."""
    cancelled, release = asyncio.Event(), asyncio.Event()
    reported = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _, context: reported.append(context["message"])
    )

    class Stubborn(Scripted):
        async def limits(self, model):
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
            if fails:
                raise ValueError("too late")
            return SERVED

    asked = asyncio.create_task(provider_limits(_wrap(Stubborn(), timeout=0.01), "m"))
    await cancelled.wait()
    answered = asked.done()
    release.set()
    await asyncio.wait(asyncio.all_tasks() - {asyncio.current_task()})
    gc.collect()  # asyncio reports an error nobody took when its task is freed

    assert (answered, await asyncio.gather(asked, return_exceptions=True)) == (True, [UNKNOWN])
    assert reported == []


@pytest.mark.asyncio
async def test_lookup_timer_yields_unknown():
    """Baseline regression: the configured timeout bounds one whole lookup, and its expiry is
    "unknown", not an error."""
    entered, ended = [], asyncio.Event()

    class Held(Scripted):
        async def limits(self, model):
            entered.append(model)
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

    limits = await provider_limits(_wrap(Held(), timeout=0.01), "m")

    assert (entered, limits) == (["m"], UNKNOWN)
    await ended.wait()  # the driver was told to stop


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0.0, 30.0], ids=["no-timer", "timer"])
async def test_driver_timeout_passes_through(timeout):
    """Baseline regression: a TimeoutError the driver raised itself is not the wrapper's to hide."""
    own = TimeoutError("the driver's own")

    class Failing(Scripted):
        async def limits(self, model):
            raise own

    seen = None
    try:
        await provider_limits(_wrap(Failing(), timeout=timeout), "m")
    except TimeoutError as exc:
        seen = exc

    assert seen is own


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ContextOverflow", "ayder_cli.ContextOverflow", "Exception"])
async def test_overflow_beats_retry_names(name, loguru_caplog):
    """Baseline regression: a refusal named as retryable, itself or by an ancestor, is sent again."""
    refusal = ContextOverflow("too long", window=4096, request=8215)
    inner = Scripted([refusal], [NormalizedStreamChunk(content="second attempt")])
    sleep, reconnects = RecordingSleep(), []

    chunks, error = await _collect(
        _wrap(inner, sleep=sleep, on_reconnect=lambda: reconnects.append(1), retry_on_names=(name,))
    )

    assert error is refusal
    assert (inner.calls, chunks, sleep.delays, reconnects) == (1, [], [], [])
    assert classify_error(refusal, (name,)) is RetryVerdict.FATAL
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []


@pytest.mark.asyncio
async def test_overflow_after_text_is_quiet(loguru_caplog):
    """Baseline regression: the wrapper logs a traceback for a refusal, an expected outcome."""
    refusal = ContextOverflow("too long")
    text = NormalizedStreamChunk(content="partial")

    chunks, error = await _collect(_wrap(Scripted([text, refusal])))

    assert (chunks, error) == ([text], refusal)
    assert [r["message"] for r in loguru_caplog.records if r["exception"]] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False], ids=["retry-on", "retry-off"])
@pytest.mark.parametrize("timeout", [0.0, 30.0], ids=["no-timer", "timer"])
async def test_close_propagates_through_wrapper(enabled, timeout):
    """Baseline regression: closing the outer stream leaves the driver's open until the garbage
    collector finds it, and frees the slot before that."""
    slots = RequestSlots(1)
    held_at_close = []

    class Streaming(Scripted):
        async def stream_with_tools(self, messages, model, tools=None, options=None, verbose=False):
            try:
                yield NormalizedStreamChunk(content="text")
                yield NormalizedStreamChunk(content="never read")
            finally:
                held_at_close.append(slots.in_use)

    stream = _wrap(
        Streaming(), slots=slots, timeout=timeout, enabled=enabled
    ).stream_with_tools([], "m")
    assert (await anext(stream)).content == "text"
    await stream.aclose()

    assert held_at_close == [1]  # closed by now, and while the slot was still held
    assert slots.in_use == 0


@pytest.mark.asyncio
async def test_empty_exhaustion_keeps_usage_and_facts():
    """Baseline regression: of an empty last attempt only its last event is passed on."""

    def attempt(n):
        return [
            NormalizedStreamChunk(usage={"total_tokens": n}),
            NormalizedStreamChunk(facts=Usage(n, 0, None, None, Stop.END)),
        ]

    inner = Scripted(attempt(1), attempt(2))
    chunks, _ = await _collect(_wrap(inner))

    assert inner.calls == 2
    assert [c.usage for c in chunks if c.usage is not None] == [{"total_tokens": 2}]
    assert [c.facts for c in chunks if c.facts is not None] == [Usage(2, 0, None, None, Stop.END)]


class OldChunk:
    """A plugin's own chunk type from before the facts: the five old fields, no sixth."""

    content, reasoning, tool_calls, raw_chunk = "", "", (), None

    def __init__(self, usage):
        self.usage = usage


@pytest.mark.asyncio
async def test_empty_exhaustion_takes_old_chunks():
    """Baseline regression: an old chunk type ends the last empty attempt with AttributeError."""
    last = OldChunk({"total_tokens": 7})
    chunks = []
    error = None
    try:
        async for chunk in _wrap(Scripted([last], [OldChunk(None), last])).stream_with_tools([], "m"):
            chunks.append(chunk)
    except Exception as exc:  # the outcome is what the test compares
        error = exc

    assert (chunks, error) == ([last], None)


@pytest.mark.asyncio
@pytest.mark.parametrize("iterator", [False, True], ids=["generator", "iterator-without-aclose"])
async def test_abandoned_attempt_has_no_facts(iterator):
    """Preservation: what a failed attempt reported before its error never reaches the consumer."""
    lost = NormalizedStreamChunk(
        usage={"total_tokens": 1}, facts=Usage(1, None, None, None, None)
    )
    reply = NormalizedStreamChunk(
        content="ok", usage={"total_tokens": 9}, facts=Usage(8, 1, None, None, Stop.END)
    )

    inner = Scripted([lost, httpx.ConnectError("gone")], [reply], iterator=iterator)
    chunks, error = await _collect(_wrap(inner))

    assert (inner.calls, chunks, error) == (2, [reply], None)
