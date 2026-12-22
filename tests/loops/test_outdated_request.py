"""A request that nobody wants any more (Context 2, A19): the turn was cancelled, or its
conversation cleared, while the request was measured or answered.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio

import pytest

from ayder_cli.context.conversation import SkillText
from ayder_cli.loops.chat_loop import TurnOutcome
from ayder_cli.providers.base import rendered_chars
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


@pytest.mark.parametrize("reply", REPLIES)
@pytest.mark.parametrize("how", ENDS)
def test_a_late_reply_goes_nowhere(how, reply):
    """Baseline regression: a server that does not heed the cancellation answers. The reply is
    shown, stored and counted, after /clear in the new conversation, whose question it closes.
    Where only the task is cancelled, the call runs too, a second request follows, and whoever
    cancelled the turn sees it end as if nobody had."""
    held = Stall()
    held.release = Late()
    turn = Turn(LimitedProvider([held, REPLIES[reply]], [chunk("STALE, too")]))

    async def run() -> None:
        task = asyncio.create_task(turn.loop.run())
        await held.entered.wait()
        turn.ends(how)
        task.cancel()
        held.release.set()
        await asyncio.wait({task})
        turn.check(how)
        assert turn.loop.llm.calls == 1 and task.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
def test_a_late_summary_goes_nowhere(fails):
    """Baseline regression, /compact cancelled by its task alone: the late summary is put in
    place. A server that fails instead of answering hides the cancellation in the same way."""
    held = Stall()
    held.release = Late()
    late = RuntimeError("reset") if fails else chunk("STALE")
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

    asyncio.run(run())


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
