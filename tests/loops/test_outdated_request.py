"""A request that nobody wants any more (Context 2, A19): the turn was cancelled, or its
conversation cleared, while the request was measured or answered.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import gc

import pytest

from ayder_cli.context.conversation import SkillText
from ayder_cli.context.facts import ContextOverflow
from ayder_cli.loops.chat_loop import TurnOutcome
from ayder_cli.providers.base import AIProvider, rendered_chars
from ayder_cli.providers.request_slots import RequestSlots
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from tests.conversations import history
from tests.loops.turn_fakes import (
    Late,
    LimitedProvider,
    Stall,
    chunk,
    delta,
    escape,
    make_loop,
    run_turn,
)

SKILL, COMMAND = "Keep it tidy.", "sweep the floor"
REPLIES = {
    "text": chunk("STALE"),
    "reasoning": chunk(reasoning="STALE"),
    "call": chunk(calls=[delta("c1", "read_file", '{"file_path": "STALE"}')]),
}
FAILURE = RuntimeError("STALE")
ENDS = ("its task", "cancelled", "about to be cleared", "cleared")


class Turn:
    """A turn whose request loads a skill and names a command."""

    def __init__(self, provider: LimitedProvider) -> None:
        self.kept: list[str] = []  # each skill that is told to stay
        self.loop = make_loop(
            provider, messages=[{"role": "system", "content": "sys"}],
            skills_changed=lambda: self.kept.append("tidy"),
        )
        text = f"{SKILL}\n\n{COMMAND}"
        self.loop.conversation.append(
            {"role": "user", "content": text}, load=SkillText("tidy", 0, len(SKILL)),
            request=(len(text) - len(COMMAND), len(text)),
        )

    def ends(self, how: str) -> None:
        """What Ctrl+C or an agent's deadline does, which only cancel the task; what Esc does,
        /clear at once, and /clear with a new question behind it."""
        self.loop.cb.cancelled = how != "its task"
        if how == "about to be cleared":
            self.loop.conversation.invalidate()
        elif how == "cleared":
            self.loop.conversation.clear("anew")
            self.loop.conversation.ask("The new question?")
        self.then = history(self.loop)

    def check(self, how: str) -> None:
        """Nothing came of the request, and the turn did not end another one's."""
        loop, now = self.loop, self.loop.conversation.snapshot
        assert loop.registry.calls == []
        assert loop.outcome == TurnOutcome("cancelled")
        assert "STALE" not in str(loop.cb.calls) and history(loop) == self.then
        assert (loop.facts.snapshot.reply, now.measured) == (None, None)
        if how == "cleared":
            assert (now.pending, self.kept) == (0, [])
        else:
            assert now.open_request is None


def _unseen(run) -> list[dict]:
    """What asyncio reports of errors that nobody looked at, once ``run()`` and its tasks are
    gone."""
    reports: list[dict] = []

    async def watched() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, report: reports.append(report))
        await run()

    asyncio.run(watched())
    FAILURE.__traceback__ = None  # or it keeps the task that it ended
    gc.collect()
    return reports


@pytest.mark.parametrize("reply", [*REPLIES, "failure"])
@pytest.mark.parametrize("how", ENDS)
def test_a_late_reply_goes_nowhere(how, reply):
    """Baseline regression: a server that does not heed the cancellation answers. The reply is
    shown, stored and counted, after /clear in the new conversation, whose question it closes.
    Where only the task is cancelled, the call runs too, a second request follows, and whoever
    cancelled the turn sees it end as if nobody had. A late failure is reported as a crash."""
    held = Stall()
    held.release = Late()
    late = REPLIES.get(reply, FAILURE)
    turn = Turn(LimitedProvider([held, late], [chunk("STALE, too")]))

    async def run() -> None:
        task = asyncio.create_task(turn.loop.run())
        await held.entered.wait()
        turn.ends(how)
        task.cancel()
        held.release.set()
        await asyncio.wait({task})
        turn.check(how)
        assert turn.loop.llm.calls == 1 and task.cancelled()

    assert _unseen(run) == []


@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
def test_a_late_summary_goes_nowhere(fails):
    """Baseline regression, /compact cancelled by its task alone: the late summary is put in
    place. A server that fails instead of answering hides the cancellation in the same way."""
    held = Stall()
    held.release = Late()
    late = FAILURE if fails else chunk("STALE")
    loop = make_loop(LimitedProvider([chunk("Fine.")], summaries=([held, late],)))
    loop.conversation.append({"role": "assistant", "content": "z" * 4000})
    before = loop.conversation.snapshot

    async def run() -> None:
        task = asyncio.create_task(loop.compact())
        await held.entered.wait()
        task.cancel()
        held.release.set()
        await asyncio.wait({task})
        assert (loop.conversation.snapshot, loop.llm.kinds) == (before, ["summary"])
        assert loop.cb.system == ["The compaction was interrupted."] and task.cancelled()

    assert _unseen(run) == []


@pytest.mark.parametrize("reply", ["text", "call"])
@pytest.mark.parametrize("how", ["cancelled", "cleared"])
def test_a_receiver_that_ends_the_turn_gets_no_more_of_it(how, reply):
    """Baseline regression: the reply that ends the thinking has text or a call, too. Ending the
    turn from ``on_thinking_stop`` does not keep that from being shown."""
    turn = Turn(LimitedProvider([chunk(reasoning="Hm."), REPLIES[reply]]))
    turn.loop.cb.raises["on_thinking_stop"] = lambda: turn.ends(how)

    run_turn(turn.loop)

    shown = turn.loop.cb.of("on_thinking_stop", "on_assistant_content", "on_tool_start")
    assert shown == [("on_thinking_stop", ())]
    turn.check(how)


def test_a_receiver_that_ends_the_turn_between_two_calls():
    """Baseline regression: one chunk names two calls. The turn ends as the first is shown, and
    the second is shown all the same. The first is still finished."""
    both = chunk(calls=[
        delta("c1", "read_file", '{"file_path": "a.py"}', index=0),
        delta("c2", "read_file", '{"file_path": "STALE"}', index=1),
    ])
    turn = Turn(LimitedProvider([both]))
    turn.loop.cb.raises["on_tool_start"] = lambda *call: turn.ends("cleared")

    run_turn(turn.loop)

    turn.check("cleared")
    assert list(turn.loop.cb.starts_by_key()) == list(turn.loop.cb.completes_by_key())
    assert len(turn.loop.cb.of("on_tool_start")) == 1


@pytest.mark.parametrize("reply", ["text", "reasoning", "call"])
@pytest.mark.parametrize("how", ["cancelled", "cleared"])
def test_a_receiver_that_ends_the_turn_ends_the_stream(how, reply):
    """Baseline regression: the turn that a receiver ended goes on to wait for the next chunk, and
    what is shown as running stays so for as long as the server takes."""
    held = Stall()
    chunks = {
        "text": chunk("Hm."), "reasoning": chunk(reasoning="Hm."),
        "call": chunk(calls=[
            delta("c1", "read_file", '{"file_path": "a.py"}', index=0),
            delta("c2", "read_file", '{"file_path": "STALE"}', index=1),
        ]),
    }
    receiver = {"text": "on_assistant_content", "reasoning": "on_thinking_content", "call": "on_tool_start"}
    turn = Turn(LimitedProvider([chunks[reply], held, chunk("STALE")]))
    turn.loop.cb.raises[receiver[reply]] = lambda *shown: turn.ends(how)

    async def run() -> None:
        task, asked = asyncio.create_task(turn.loop.run()), asyncio.create_task(held.entered.wait())
        await asyncio.wait({task, asked}, return_when=asyncio.FIRST_COMPLETED)
        assert not held.entered.is_set()
        await task
        asked.cancel()

    asyncio.run(run())
    turn.check(how)
    assert list(turn.loop.cb.starts_by_key()) == list(turn.loop.cb.completes_by_key())


# ---- a retry that nobody waits for ---------------------------------------------------------------


class Pause:
    """The wait before a retry. ``then`` happens in it, and without one it does not end."""

    def __init__(self, then=None) -> None:
        self.entered, self.then = asyncio.Event(), then

    async def __call__(self, seconds: float) -> None:
        self.entered.set()
        if self.then is None:
            await asyncio.Event().wait()
        self.then()


class Counted(RequestSlots):
    """Any number of slots. ``then`` happens as the ``nth`` is asked for."""

    def __init__(self, nth: int = 0, then=lambda: None) -> None:
        super().__init__()
        self.nth, self.then, self.asked = nth, then, 0

    def hold(self, limit_from=None):
        self.asked += 1
        if self.asked == self.nth:
            self.then()
        return super().hold(limit_from)


def _retried(server: AIProvider, pause: Pause, slots: RequestSlots | None) -> RetryingProvider:
    config = RetryConfig(jitter=False, retry_on_names=("ConnectionError",))
    return RetryingProvider(server, config, sleep=pause, slots=slots)


@pytest.mark.parametrize("late", ["failure", "nothing"])
@pytest.mark.parametrize("kind", ["request", "summary"])
def test_a_cancelled_request_is_not_tried_again(kind, late):
    """Baseline regression: after the cancellation the server's answer is one that is asked for
    again. The user reads that, and the turn waits for as long as the server names."""
    held, pause, slots = Stall(), Pause(), Counted()
    held.release = Late()
    items = [held, *([ConnectionError("reset")] if late == "failure" else [])]
    server = LimitedProvider(items, summaries=(items,))
    loop = make_loop(_retried(server, pause, slots))
    loop.conversation.append({"role": "assistant", "content": "z" * 4000})

    async def run() -> None:
        task = asyncio.create_task(loop.run() if kind == "request" else loop.compact())
        await held.entered.wait()
        task.cancel()
        held.release.set()
        asleep = asyncio.create_task(pause.entered.wait())
        await asyncio.wait({task, asleep}, return_when=asyncio.FIRST_COMPLETED)
        assert not pause.entered.is_set() and task.cancelled()
        asleep.cancel()

    asyncio.run(run())
    assert loop.cb.system == ([] if kind == "request" else ["The compaction was interrupted."])
    assert (server.kinds, slots.asked) == ([kind], 1)


@pytest.mark.parametrize("when", ["notice", "pause"])
def test_a_turn_that_ends_between_two_attempts_makes_no_other(when):
    """Baseline regression: the receiver of the notice ends the turn, which waits all the same, or
    the turn ends in the wait and still asks for a slot."""
    server, slots = LimitedProvider([ConnectionError("reset")]), Counted()
    pause = Pause(lambda: when == "notice" or turn.ends("cleared"))
    turn = Turn(server)
    turn.loop.llm = _retried(server, pause, slots)
    if when == "notice":
        turn.loop.cb.raises["on_system_message"] = lambda text: turn.ends("cleared")

    run_turn(turn.loop)

    assert pause.entered.is_set() == (when == "pause")
    assert (server.calls, slots.asked) == (1, 1)
    turn.check("cleared")


# ---- a request that waited for its slot ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["request", "summary"])
@pytest.mark.parametrize("signal", ["flag", "model", "conversation", "task"])
async def test_each_signal_keeps_a_queued_request_here(signal, kind):
    """Baseline regression (M:48, R4), but for the request with its conversation or its task gone:
    once there is a slot the request goes out and counts, though nobody wants its answer. A
    summary counts before it has a slot."""
    server = LimitedProvider([chunk("STALE")], summaries=("STALE",))
    slots = RequestSlots(1)
    loop = make_loop(RetryingProvider(server, RetryConfig(), slots=slots))
    loop.conversation.append({"role": "assistant", "content": "z" * 4000})
    before, waiting = loop.conversation.snapshot.checkpoint, len(slots._waiters)

    async with slots.hold():
        task = asyncio.create_task(loop.run() if kind == "request" else loop.compact())
        while len(slots._waiters) == waiting:
            await asyncio.sleep(0)
        if signal == "flag":
            loop.cb.cancelled = True
        elif signal == "model":
            loop.facts.switch(loop.llm, "other")
        elif signal == "conversation":
            loop.conversation.invalidate()
        else:
            task.cancel()
    await asyncio.wait({task})

    progress = loop.conversation.snapshot.progress
    assert (server.calls, progress.requests_since_compaction, loop.context.allowance.made) == (0, 0, 0)
    assert task.cancelled() == (signal == "task") and slots.in_use == 0
    assert loop.conversation.snapshot.checkpoint == before and "STALE" not in str(loop.cb.calls)
    if kind == "request":
        assert loop.outcome == TurnOutcome("cancelled")
    else:
        assert loop.cb.system == ["The compaction was interrupted."]


# With these messages the first request is refused by a server that holds 1,500 tokens, and a
# summary comes next.
EARLIER = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "z" * 3200}] * 2
HOLDS = {"request": 8192, "summary": 1500}


@pytest.mark.parametrize("wrappers", [1, 2])
@pytest.mark.parametrize("when", ["its slot", "nothing", "failure"])
@pytest.mark.parametrize("kind", HOLDS)
@pytest.mark.parametrize("error", [ConnectionError, ContextOverflow])
def test_a_receiver_that_fails_once_is_not_tried_again(error, kind, when, wrappers):
    """Baseline regression (J121, J123), but for the first error after a failure of the driver
    with one wrapper: ``is_cancelled`` fails once, with an error as a provider may have it, when
    there is a slot or the driver's answer is one to ask for again. A retry is told and waited
    for, and goes out, or the conversation is folded for a refusal that never was."""
    answer = [ConnectionError("the server's")] if when == "failure" else []
    server = LimitedProvider(answer, [chunk("Fine.")], holds=HOLDS[kind], summaries=(answer,))
    nth, pause, slots = 1 if kind == "request" else 2, Pause(lambda: None), Counted()
    provider = _retried(server, pause, slots)
    loop = make_loop(
        provider if wrappers == 1 else _retried(provider, pause, None),
        messages=[*EARLIER, {"role": "user", "content": "go"}],
    )

    def fails() -> None:
        if (slots.asked, server.calls) == (nth, nth - (when == "its slot")):
            del loop.cb.raises["is_cancelled"]
            raise error("no such widget")

    loop.cb.raises["is_cancelled"] = fails
    run_turn(loop)

    assert not pause.entered.is_set() and "retrying" not in str(loop.cb.system)
    sent = [] if when == "its slot" else [kind]
    assert server.kinds == (["refused request"] if kind == "summary" else []) + sent
    assert (loop.outcome.status, loop.outcome.stage) == ("failed", "ui")
    assert "no such widget" in loop.outcome.message
    assert loop.conversation.snapshot.checkpoint is None


@pytest.mark.parametrize("receiver", [
    "on_thinking_content", "on_assistant_content", "on_tool_start", "is_cancelled",
])
def test_an_overflow_from_a_receiver_is_not_the_servers(receiver):
    """Baseline regression (J123): it is raised while the reply comes in. The turn folds the
    conversation for it and asks again."""
    call = delta("c1", "read_file", '{"file_path": "a.py"}')
    reply = [chunk(reasoning="Hm."), chunk("Fine."), chunk(calls=[call])]
    server = LimitedProvider(reply, [chunk("Fine.")], holds=8192)
    loop = make_loop(server, messages=[*EARLIER, {"role": "user", "content": "go"}])

    def fails(*shown) -> None:
        if server.calls:
            del loop.cb.raises[receiver]
            raise ContextOverflow("no such widget")

    loop.cb.raises[receiver] = fails
    run_turn(loop)

    assert (server.kinds, loop.conversation.snapshot.checkpoint) == (["request"], None)
    assert (loop.outcome.status, loop.outcome.stage) == ("failed", "ui")
    assert "no such widget" in loop.outcome.message


@pytest.mark.parametrize("kind", ["request", "summary"])
def test_a_receiver_that_fails_after_the_wait_is_not_the_provider(kind):
    """Baseline regression: ``is_cancelled`` fails once there is a slot. The request goes out, and
    for a summary the provider gets the blame."""
    server = LimitedProvider([chunk("Fine.")], holds=HOLDS[kind])
    slots = Counted(1 if kind == "request" else 2)
    loop = make_loop(
        RetryingProvider(server, RetryConfig(), slots=slots),
        messages=[*EARLIER, {"role": "user", "content": "go"}],
    )
    slots.then = lambda: loop.cb.raises.update(is_cancelled=RuntimeError("no such widget"))

    run_turn(loop)

    assert server.kinds == ([] if kind == "request" else ["refused request"])
    assert (loop.outcome.status, loop.outcome.stage) == ("failed", "ui")


class Measuring(LimitedProvider):
    """Calls ``then`` while it measures a request for the ``nth`` time."""

    def __init__(self, nth: int = 0, then=lambda: None) -> None:
        super().__init__([chunk("STALE")])
        self.nth, self.then, self.measured, self.sent_after = nth, then, 0, 0

    def request_chars(self, model, messages, tools=None, options=None) -> int:
        self.measured += 1
        if self.measured == self.nth:
            self.then()
        return rendered_chars(messages, tools)

    def answer(self, messages, tools):
        self.sent_after = self.measured
        return super().answer(messages, tools)


@pytest.mark.parametrize("how", ENDS)
def test_a_turn_that_ends_at_the_last_measurement_sends_nothing(how):
    """Baseline regression: the request goes out all the same, with the system prompt and the
    question of before, and its reply is stored in the conversation there is now."""
    undisturbed = Measuring()
    run_turn(Turn(undisturbed).loop)
    provider = Measuring(undisturbed.sent_after)
    turn = Turn(provider)

    def ends() -> None:
        turn.ends(how)
        if how == "its task":
            asyncio.current_task().cancel()

    provider.then = ends
    escaped = escape(run_turn, turn.loop)

    assert isinstance(escaped, asyncio.CancelledError if how == "its task" else type(None))
    assert provider.calls == 0
    turn.check(how)
    assert turn.loop.conversation.snapshot.progress.requests_since_compaction == 0


def test_a_failing_receiver_is_not_the_providers_fault():
    """Baseline regression: ``is_cancelled`` fails when it is asked right before the request goes
    out. The turn ends as if the provider had failed, which nobody has asked yet."""
    undisturbed = Measuring()
    run_turn(Turn(undisturbed).loop)
    provider = Measuring(undisturbed.sent_after)
    turn = Turn(provider)
    provider.then = lambda: turn.loop.cb.raises.update(is_cancelled=RuntimeError("no such widget"))

    run_turn(turn.loop)

    assert (turn.loop.outcome.status, turn.loop.outcome.stage) == ("failed", "ui")
    assert provider.calls == 0
