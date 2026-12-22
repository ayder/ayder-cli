"""A compaction of an agent context never outlives whoever asked for it (Context 2, step 17, A43).

The main model's call leaves the event loop, and a worker thread hands it back to the registry.
The turn can be cancelled, the conversation cleared or the session closed at any point of that.
The tests hold each point with an event: the worker in a hook of the tool registry that it passes
before the tool, the driver in its lookup, its reply or its clean-up. Environment: local-faked.
Layer: unit.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from contextlib import AsyncExitStack, aclosing

import pytest

from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.base import PreparedDriver, rendered_chars
from ayder_cli.providers.facts_session import request_limits
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from ayder_cli.context.facts import Limits
from tests.agents.test_idle_compact import (
    LONG,
    compact,
    main_loop,
    sizes,
    snapshot,
    staffed,
    told,
    until_set,
)
from tests.agents.test_integration import KEPT, HoldCancellation, collect, kept_call, role
from tests.agents.test_worktree_isolation import _init_repo, needs_git
from tests.loops.turn_fakes import PARK_TIMEOUT, Late, LimitedProvider, Pool, Stall, chunk


def window(tokens):
    return Limits(tokens, None, None, {"window": "model list"})


LARGE = window(1_048_576)


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


class Handoff:
    """One call of the main model, whose worker waits before the tool until ``gate`` is set.
    ``answer`` is what the tool said, also when nobody was there to be told."""

    def __init__(self, registry, **args) -> None:
        self.loop = main_loop(registry, **args)
        self.gate, self.answer = threading.Event(), ""
        self.reached, self.over = asyncio.Event(), asyncio.Event()
        self._notify = asyncio.get_running_loop().call_soon_threadsafe
        self.loop.registry.add_pre_execute_callback(self._before)
        self.loop.registry.add_post_execute_callback(self._after)

    def _before(self, name, args) -> None:
        self._notify(self.reached.set)
        self.gate.wait(PARK_TIMEOUT)

    def _after(self, result) -> None:
        self.answer = str(result.result or result.error)
        self._notify(self.over.set)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["cancel", "clear", "finish"])
async def test_cancel_before_registration(tmp_path, monkeypatch, ended_by):
    """Baseline regression (A43): the worker gets to the registry after the turn was cancelled,
    /clear was accepted or the session closed. It is refused, nothing is sent and nothing is left
    behind: the next compaction of the context starts at once."""
    local = LimitedProvider([chunk("an answer")])
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    before = snapshot(registry, key)
    call = Handoff(registry, name="a")
    turn = asyncio.create_task(call.loop.run())
    await until_set(call.reached, turn)
    try:
        if ended_by == "cancel":
            turn.cancel()
            assert (await asyncio.gather(turn, return_exceptions=True)) and turn.done()
        elif ended_by == "clear":
            call.loop.conversation.invalidate()  # /clear does so at once, and then ends the turn
        else:
            [kept], _ = await registry.finish_session()
            assert kept.conversation.snapshot is before
    finally:
        call.gate.set()
    await until_set(call.over)
    await asyncio.gather(turn, return_exceptions=True)

    expected = "closing" if ended_by == "finish" else "wanted"
    assert expected in call.answer, call.answer
    assert local.kinds == ["request"] and snapshot(registry, key) is before
    if ended_by != "finish":
        assert set(await compact(registry, key=key)) == {"contexts"}


@pytest.mark.asyncio
@pytest.mark.timeout(20)  # two workers wait the registry's own 5 s for the event loop, side by side
async def test_cancel_before_registration_on_a_stalled_loop(tmp_path, monkeypatch):
    """Baseline regression (A43): the event loop is held up, here by a driver that takes long to
    build, and two workers give up on it. One had handed its call over already, the other had not.
    Neither compaction goes on after the loop does, and both contexts are free again."""
    local = LimitedProvider([chunk("an answer")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local)
    role(folder, KEPT, name="b")
    keys = {}
    for number, name in enumerate(("a", "b"), 1):
        keys[name] = await kept_call(request, LONG, name=name)
        await collect(request, number, "an answer")
    before = {name: snapshot(registry, key) for name, key in keys.items()}

    first, second = (Handoff(registry, name=name) for name in ("a", "b"))
    first.gate.set()
    left = threading.Barrier(3)
    for call in (first, second):
        call.loop.registry.add_post_execute_callback(lambda result: left.wait(15))
    build, builds = provider_orchestrator.create, []

    def slowly(cfg):
        if not builds:
            builds.append(cfg)
            second.gate.set()
            left.wait(15)  # until both have given up
        return build(cfg)

    monkeypatch.setattr(provider_orchestrator, "create", slowly)
    turns = [asyncio.create_task(second.loop.run())]
    await until_set(second.reached, *turns)
    turns.append(asyncio.create_task(first.loop.run()))
    await asyncio.gather(*turns)
    monkeypatch.setattr(provider_orchestrator, "create", build)

    assert all("did not answer" in told(call.loop).get("refused", "") for call in (first, second))
    assert len(builds) == 1 and local.kinds == ["request"] * 2
    assert {name: snapshot(registry, key) for name, key in keys.items()} == before
    for name, key in keys.items():
        assert set(await compact(registry, name, key)) == {"contexts"}


class Held(LimitedProvider):
    """Its lookups are open once ``lookup`` is set to a ``Stall``. ``open`` counts the lookups and
    replies that have not ended."""

    lookup: Stall | None = None
    open = 0

    async def limits(self, model: str) -> Limits:
        self.open += 1
        try:
            if self.lookup:
                self.lookup.entered.set()
                await self.lookup.release.wait()
            return await super().limits(model)
        finally:
            self.open -= 1

    async def stream_with_tools(self, *args, **options):
        self.open += 1
        try:
            async with aclosing(super().stream_with_tools(*args, **options)) as reply:
                async for piece in reply:
                    yield piece
        finally:
            self.open -= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["cancel", "clear", "finish"])
@pytest.mark.parametrize("at", ["lookup", "summary", "second-piece", "clean-up"])
async def test_cancel_joins_each_piece(tmp_path, monkeypatch, at, ended_by):
    """Baseline regression (A43): whoever ends it waits until the driver is done with it, and the
    context stays taken until then. A late reply counts for nothing, in the size either. A piece
    that was in place before stays, also in what a session keeps when it closes."""
    held = Stall()
    held.release = hold = HoldCancellation() if at == "clean-up" else Late()
    late = [held, chunk("TOO LATE")]
    script = {"lookup": ("TOO LATE",), "second-piece": ("THE FIRST PIECE", late)}.get(at, (late,))
    local = Held([chunk("an answer")], limits=LARGE, summaries=script)
    folder, registry, request = staffed(tmp_path, monkeypatch, local)
    role(folder, KEPT, name="b")
    key = await kept_call(request, "x" * 20_000)
    await collect(request, 1, "an answer")
    await kept_call(request, "y" * 20_000, name="b", key=key)
    await collect(request, 2, "an answer")
    if at == "lookup":
        local.lookup = held
    elif at == "second-piece":
        local.holds = local.sizes[-1] - 1000

    loop = main_loop(registry, name="a", context_id=key)
    turn = asyncio.create_task(loop.run())
    try:
        await until_set(held.entered, turn)
        before, asked = snapshot(registry, key), len(local.kinds)
        assert (before.covered > 0) == (at == "second-piece")
        if ended_by == "cancel":
            turn.cancel()
            ending = turn
        else:
            ends = registry.clear_session if ended_by == "clear" else registry.finish_session
            ending = asyncio.create_task(ends())
        if at == "clean-up":
            await until_set(hold.stopping, ending)
        # Whatever is asked for now goes through the registry's loop and back.
        reply = await request("call", name="b", task="again", context_id=key)
        assert "compact in progress" in reply
        assert not ending.done() and key in registry._contexts and local.open == 1
    finally:
        held.release.set()
        if at == "clean-up":
            hold.finish.set()
    done, = await asyncio.gather(ending, return_exceptions=True)
    assert local.open == 0
    await asyncio.gather(turn, return_exceptions=True)

    assert len(local.kinds) == asked
    if ended_by == "clear":
        assert done is None and not registry._contexts
        return
    kept = done[0][0].conversation.snapshot if ended_by == "finish" else snapshot(registry, key)
    assert kept is before and "TOO LATE" not in str(kept.view())
    if at == "second-piece":
        assert "THE FIRST PIECE" in kept.view()[1]["content"]
    if ended_by == "cancel":
        local.lookup, local.holds = None, None
        assert (await sizes(request))[("a", key)] is not None
        await kept_call(request, "go on", name="b", key=key)
        await collect(request, 3, "an answer")
        assert local.requests[-1][1:-1] == kept.view()[1:]


class Cancelling(Held):
    """The turn is cancelled from inside: as the last of a summary arrives, before anyone has
    taken it, or while the length of a note is asked for."""

    at_end = at_note = None

    async def stream_with_tools(self, *args, **options):
        async with aclosing(super().stream_with_tools(*args, **options)) as reply:
            async for piece in reply:
                yield piece
        if self.at_end and self.kinds[-1] == "summary":
            asyncio.get_running_loop().call_soon(self.at_end)

    def request_chars(self, model, messages, tools=None, options=None) -> int:
        if self.at_note and "[Not summarized" in str(messages):
            self.at_note()
        return rendered_chars(messages, tools)


@pytest.mark.asyncio
@pytest.mark.parametrize("instead", ["summary", "note"])
async def test_cancelled_right_before_it_is_in_place(tmp_path, monkeypatch, instead):
    """Baseline regression (A43): the turn has been cancelled and has not run since, so it could
    not say yet that it is over. What was about to take the place of the messages does not."""
    local = Cancelling([chunk("an answer")], limits=LARGE)
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await kept_call(request, "x" * 20_000)
    await collect(request, 1, "an answer")
    if instead == "note":
        local.named = window(local.sizes[0] - 1000)
    before, seen = snapshot(registry, key), []

    def cancel():
        seen.append((turn.cancelling(), turn.cancel(), snapshot(registry, key).covered))

    setattr(local, "at_end" if instead == "summary" else "at_note", cancel)
    turn = asyncio.create_task(main_loop(registry, name="a").run())
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert seen[0] == (0, True, 0)
    now = snapshot(registry, key)
    assert (now.covered, now.checkpoint, now.measured) == (0, None, before.measured)
    assert local.kinds == ["request", "summary"][: 1 + (instead == "summary")]
    assert not registry._compacting and local.open == 0
    local.at_end = local.at_note = None
    assert set(await compact(registry, key=key)) == {"contexts"}


# -- What was selected has changed ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["its lookup", "the first summary"])
async def test_a_conversation_that_changed_meanwhile(tmp_path, monkeypatch, during):
    """Baseline regression (A43): it is not the one any more that was there when the main model
    asked. No summary of it is asked for, and the one before it is compacted all the same."""
    held = Stall()
    first_summary = [held, chunk("They read the files.")]
    local = Held(
        [chunk("an answer")], limits=LARGE,
        summaries=(first_summary,) if during == "the first summary" else (),
    )
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    keys = []
    for number in range(1, 2 + (during == "the first summary")):
        keys.append(await kept_call(request, LONG))
        await collect(request, number, "an answer")
    if during == "its lookup":
        local.lookup = held
    *others, changed = keys
    loop = main_loop(registry, name="a")
    turn = asyncio.create_task(loop.run())
    try:
        await until_set(held.entered, turn)
        registry._contexts[changed].history.conversation.invalidate()
    finally:
        held.release.set()
    await turn
    reply = told(loop)
    assert snapshot(registry, changed).covered == 0, reply
    assert "interrupted" in reply["failures"][changed]
    assert list(reply["contexts"]) == others and local.kinds.count("summary") == len(others)


@pytest.mark.asyncio
async def test_a_late_limit_is_nobodys(tmp_path, monkeypatch):
    """Baseline regression (A43): the main conversation was cleared while the limits were looked
    up. The answer is not taken into the kept conversation either."""
    held = Stall()
    local = Held([chunk("an answer")], limits=LARGE)
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    local.lookup, local.named = held, window(4096)
    loop = main_loop(registry, name="a")
    turn = asyncio.create_task(loop.run())
    try:
        await until_set(held.entered, turn)
        before = snapshot(registry, key)
        loop.conversation.invalidate()
    finally:
        held.release.set()
    await turn
    now = snapshot(registry, key)
    assert (before.served.reported, now.served.reported) == (None, None)
    assert now is before and local.kinds == ["request"]


@pytest.mark.asyncio
async def test_the_next_context_is_not_touched(tmp_path, monkeypatch):
    """Baseline regression (R10, A43): the role names another model now, and the main conversation
    was cleared while the first context was summarized. The second one keeps its model, prompt and
    figures, and is not made ready for the other."""
    held = Stall()
    local = LimitedProvider([chunk("an answer")])
    remote = LimitedProvider([chunk("unused")], summaries=([held, chunk("TOO LATE")],))
    folder, registry, request = staffed(tmp_path, monkeypatch, local, remote)
    first = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    second = await kept_call(request, LONG)
    await collect(request, 2, "an answer")
    role(folder, KEPT + '\nprovider="remote"')
    before, size = snapshot(registry, second), (await sizes(request))[("a", second)]
    loop = main_loop(registry, name="a")
    turn = asyncio.create_task(loop.run())
    try:
        await until_set(held.entered, turn)
        loop.conversation.invalidate()
    finally:
        held.release.set()
    await turn
    now = snapshot(registry, second)
    assert (now.target, now.progress.largest_reply) == (("local", "L"), LimitedProvider.REPLY)
    assert now is before and (await sizes(request))[("a", second)] == size
    assert snapshot(registry, first).covered == 0 and remote.kinds == ["summary"]


# -- The checkout is gone ------------------------------------------------------------------------


class Preparing(PreparedDriver, Held):
    """Needs the limits for each request, as a driver whose API wants a reply cap, and sees to it
    itself where nobody did. ``waits`` is set when it asks for them once its lookups are open."""

    def __init__(self, *args, **options) -> None:
        super().__init__(*args, **options)
        self.waits = asyncio.Event()

    async def prepare(self, model, lookup, options=None):
        if self.lookup:
            self.waits.set()
        await request_limits(self, model, lookup)
        return self

    async def stream_with_tools(self, messages, model=None, *args, **options):
        await self.prepare(model, self.limits)
        async with aclosing(super().stream_with_tools(messages, model, *args, **options)) as reply:
            async for piece in reply:
                yield piece


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["lookup", "lookup before a note", "driver's wait", "summary"])
async def test_a_checkout_lost_meanwhile(tmp_path, monkeypatch, during):
    """Baseline regression (R9): the folder goes while the compaction waits, for the limits or for
    the summary. Nothing is asked for after that and nothing put in place, and no folder is made.
    With the folder back it can be compacted."""
    held = Stall()
    local = (Preparing if during == "driver's wait" else Held)(
        [chunk("an answer")], limits=LARGE, counts_from=int(during == "driver's wait"),
        summaries=([held, chunk("TOO LATE")],) if during == "summary" else (),
    )
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    _init_repo(tmp_path / "project")
    key = await kept_call(request, "x" * 20_000, branch_name="agent/x")
    await collect(request, 1, "an answer")
    if during != "summary":
        local.lookup = held
    if during == "lookup before a note":
        local.named = window(local.sizes[0] - 1000)
    checkout, aside = registry._contexts[key].checkout.path, tmp_path / "aside"
    loop = main_loop(registry, name="a")
    turn = asyncio.create_task(loop.run())
    try:
        await until_set(getattr(local, "waits", held.entered), turn)
        before = snapshot(registry, key)
        shutil.move(checkout, aside)
    finally:
        held.release.set()
    await turn
    reply = told(loop)
    assert snapshot(registry, key).covered == 0, reply
    assert "missing directory" in reply["failures"][key] and "agent/x" in reply["failures"][key]
    assert local.kinds == ["request", "summary"][: 1 + (during == "summary")]
    assert snapshot(registry, key) is before and not registry._compacting

    shutil.move(aside, checkout)
    local.lookup = None
    assert set(await compact(registry, key=key)) == {"contexts"}
    await registry.clear_session()


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("parked", ["slot", "backoff"])
async def test_a_checkout_lost_before_an_attempt(tmp_path, monkeypatch, parked):
    """Baseline regression (R9): the folder goes while the summary request waits for the profile's
    only slot, or for its second attempt after the connection was lost. The provider gets no
    request after that, and the slot is free again."""
    slots, pause = Pool(), Stall()

    async def back_off(_seconds):
        pause.entered.set()
        await pause.release.wait()

    server = LimitedProvider(
        [chunk("an answer")], limits=LARGE,
        summaries=([ConnectionError("connection lost")],) if parked == "backoff" else (),
    )
    local = RetryingProvider(
        server, RetryConfig(retry_on_names=("ConnectionError",)), sleep=back_off, slots=slots
    )
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    _init_repo(tmp_path / "project")
    key = await kept_call(request, "x" * 20_000, branch_name="agent/x")
    await collect(request, 1, "an answer")
    checkout, aside = registry._contexts[key].checkout.path, tmp_path / "aside"
    loop = main_loop(registry, name="a")
    async with AsyncExitStack() as others:
        if parked == "slot":
            await others.enter_async_context(slots.hold())
        turn = asyncio.create_task(loop.run())
        try:
            await until_set(slots.parked if parked == "slot" else pause.entered, turn)
            shutil.move(checkout, aside)
        finally:
            pause.release.set()
    await turn
    reply, attempts = told(loop), server.kinds.count("summary")
    assert attempts == (parked == "backoff"), reply
    assert snapshot(registry, key).covered == 0 and slots.in_use == 0
    assert "missing directory" in reply["failures"][key] and "agent/x" in reply["failures"][key]

    shutil.move(aside, checkout)
    assert set(await compact(registry, key=key)) == {"contexts"}
    assert server.kinds.count("summary") == attempts + 1
    await registry.clear_session()
