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
from tests.loops.turn_fakes import Late, LimitedProvider, Stall, chunk, delta, make_loop, run_turn

SKILL, COMMAND = "Keep it tidy.", "sweep the floor"
REPLIES = {
    "text": chunk("STALE"),
    "reasoning": chunk(reasoning="STALE"),
    "call": chunk(calls=[delta("c1", "read_file", '{"file_path": "STALE"}')]),
}
ENDS = ("cancelled", "about to be cleared", "cleared")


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
        """What Esc does, /clear at once, and /clear with a new question behind it."""
        self.loop.cb.cancelled = True
        if how == "about to be cleared":
            self.loop.conversation.invalidate()
        elif how == "cleared":
            self.loop.conversation.clear("anew")
            self.loop.conversation.ask("The new question?")
        self.then = history(self.loop)

    def check(self, how: str) -> None:
        """Nothing came of the request, and the turn did not end another one's."""
        loop, now = self.loop, self.loop.conversation.snapshot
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
    shown, stored and counted, after /clear in the new conversation, whose question it closes."""
    held = Stall()
    held.release = Late()
    turn = Turn(LimitedProvider([held, REPLIES[reply]]))

    async def run() -> None:
        task = asyncio.create_task(turn.loop.run())
        await held.entered.wait()
        turn.ends(how)
        task.cancel()
        held.release.set()
        await task

    asyncio.run(run())
    turn.check(how)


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
    provider.then = lambda: turn.ends(how)

    run_turn(turn.loop)

    assert provider.calls == 0
    turn.check(how)
    assert turn.loop.conversation.snapshot.progress.requests_since_compaction == 0
