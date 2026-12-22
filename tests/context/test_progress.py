"""When an automatic fold may be tried again (step 5).

A forecast that brings nothing stops, a summary that fails is not asked for before every request,
and real progress arms both again. Everything runs on a 4,096-token window at four characters a
token, see ``kit``.

Environment: local-faked. Layer: unit. Every test: new interface.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from ayder_cli.context.facts import ContextOverflow
from tests.context.kit import (
    Model, answered, ask, body_chars, calls, compactor, filled, part, result, system_of, usage,
    user, window,
)


class Turn:
    """A turn at the loop's boundary: a compaction if one is due, the request, the next batch."""

    def __init__(self, fixed: int, *, cap: int | None = None, reply: int = 500) -> None:
        module = part("conversation")
        assert hasattr(module.Conversation, "sent"), "nobody counts the requests that were sent"
        self.conversation = module.Conversation(system_of(4 * (fixed - 100)))
        self.model = Model()
        self.sizes: list[int | str] = []
        budget = part("budget")
        self.budget = budget.Budget(self.conversation, body_chars, budget.Caps(output=cap))
        self.folding = compactor(self.conversation, self.model, budget=self.budget)
        self.reply = reply
        self.batches = 0
        self.conversation.learn(window(4096))
        self.asks()

    def asks(self, tokens: int = 100) -> None:
        ask(self.conversation, filled(user(""), 4 * tokens)["content"])

    def answers(self, *sizes: int | str) -> None:
        """Each fold, in however many pieces, leaves this many tokens of what it folds, or gets
        the text given."""
        self.sizes += sizes

    def _summary(self, view: list) -> str:
        assert self.sizes, "a summary request nobody expected"
        if isinstance(self.sizes[0], str):
            return self.sizes[0]
        now = self.conversation.snapshot
        end = next(e for e in range(now.covered + 1, len(now) + 1) if now.view(e) == view[:-1])
        return "s" * (4 * self.sizes[0] - body_chars(now.folded(end, "").view(end)))

    def request(self) -> bool:
        """Whether a summary was asked for before the next request, which is then sent."""
        before = len(self.model.requests)
        self.model.script = [self._summary] * 9
        asyncio.run(self.folding.automatic())
        self.conversation.sent()
        asked = len(self.model.requests) > before
        if asked:
            self.sizes.pop(0)
        return asked

    def batch(self, tokens: int, *, ratio: int = 4000) -> None:
        """The model replies with a call, whose result comes back: ``tokens`` more in all."""
        self.batches += 1
        self.conversation.accept_request()
        counted = usage(1000, self.reply, request_chars=ratio)
        self.conversation.measure(counted, 0, self.conversation.revision)
        name = f"n{self.batches}"
        self.conversation.append(filled(calls(name), 160))
        self.conversation.append(filled(result(name, ""), 4 * tokens - 160))

    def requests(self, *batches: int) -> list[bool]:
        """After each batch: whether a summary came before the next request."""
        asked = []
        for tokens in batches:
            self.batch(tokens)
            asked.append(self.request())
        return asked


@pytest.mark.parametrize("cap", [None, 800], ids=["longest-reply", "user-cap"])
def test_a_repeating_forecast_stops(cap):
    """2,700 fixed and a summary of 300, then the same batch of 650 again and again."""
    turn = Turn(2700, cap=cap)
    turn.answers(3000, 3000, 3000, 3000)
    assert turn.request() is False
    assert turn.requests(650, 650) == ([False, True] if cap is None else [True, True])
    first = turn.requests(650, 650, 650)
    # One request after a fold that brought nothing, the next is not worth asking for. Only the
    # window itself, at 4,300 tokens, still starts one.
    assert first == ([True, False, True] if cap is None else [False, True, False])


@pytest.mark.parametrize("cap", [None, 800], ids=["longest-reply", "user-cap"])
def test_a_result_that_leaves_no_room_stops_the_forecast(cap):
    turn = Turn(2700, cap=cap)
    turn.answers(3700)
    turn.request()
    assert turn.requests(1250, 100, 100) == [True, False, False]


def test_a_second_forecast_much_later_keeps_the_next():
    turn = Turn(2700)
    turn.answers(3000, 3010, 3020, 3030)
    turn.request()
    asked = turn.requests(900, *[80] * 30)
    fired = [i for i, summary in enumerate(asked) if summary]
    # Longer than ten requests apart, and each summary a little longer than the one before.
    assert len(fired) == 4 and all(b - a > 5 for a, b in zip(fired, fired[1:]))


@pytest.mark.parametrize(
    ("second", "again"),
    [
        pytest.param(3000, True, id="room-again"),
        pytest.param(3700, False, id="smaller-but-still-no-room"),
        pytest.param(3800, False, id="no-smaller"),
    ],
)
def test_forecast_rearms_only_on_progress(second, again):
    """The first fold leaves no room for the longest reply. The window starts the second, and
    what that one leaves decides about the next."""
    turn = Turn(2700)
    turn.answers(3800, second, 3000)
    turn.request()
    assert turn.requests(1250, *[60] * 5) == [True, *[False] * 4, True]
    turn.batch(4096 - second - 200)
    assert turn.request() is again


SKILL = "k" * 400


def _failing(*, over: bool):
    """A turn whose summaries never hold any text, with a skill in it, after a turn whose fold
    had a longer request to carry. The forecast failed, and with ``over`` the window did too."""
    turn = Turn(2300)
    turn.asks(500)
    turn.answers(3000)
    turn.request()
    assert turn.requests(1000) == [True]
    answered(turn.conversation, "done")
    text = part("conversation").SkillText("tidy", 0, len(SKILL))
    turn.conversation.append(user(SKILL), load=text)
    turn.asks()
    turn.answers(*[""] * 9)
    turn.request()
    assert turn.requests(500) == [True]  # which also lets the earlier request go: 3,218 are left
    # Not on the next request, although the earlier turn's fold carried more than this turn does.
    assert turn.requests(400) == [False]
    if over:
        assert turn.requests(600) == [True]
        assert turn.requests(60) == [False]
    return turn


@pytest.mark.parametrize("over", [False, True], ids=["forecast", "window"])
def test_a_failed_summary_waits_for_a_change(over):
    """Longer or shorter tokens, and more messages, are no reason to try again."""
    turn = _failing(over=over)
    for ratio in (4100, 3990, 4050):
        turn.batch(60, ratio=ratio)
        assert turn.request() is False


def _unload(turn):
    turn.conversation.unload(["tidy"])


def _cover(turn):
    snapshot = turn.conversation.snapshot
    first = snapshot.units()[0]
    turn.conversation.install(snapshot.folded(first.end, snapshot.checkpoint.summary).checkpoint)
    turn.batch(60)


def _ask(turn):
    answered(turn.conversation, "done")
    turn.asks(101)


def _raise(turn):
    turn.conversation.learn(window(4100))


def _switch(turn):
    turn.conversation.retarget(("other", "m"))
    turn.conversation.learn(window(4096))
    turn.batch(60)


def _refuse(turn):
    turn.conversation.refused(ContextOverflow("too long"), turn.conversation.revision)


@pytest.mark.parametrize(
    ("change", "window_again", "forecast_again"),
    [
        pytest.param(_unload, True, True, id="less-is-fixed"),
        pytest.param(_raise, True, True, id="higher-limit"),
        pytest.param(_switch, True, True, id="another-model"),
        pytest.param(_cover, True, False, id="more-is-covered"),
        pytest.param(_ask, True, False, id="new-turn"),
        pytest.param(_refuse, True, False, id="refused"),
    ],
)
@pytest.mark.parametrize("over", [False, True], ids=["forecast", "window"])
def test_hard_retry_key_ignores_ratio_drift(change, window_again, forecast_again, over):
    turn = _failing(over=over)
    turn.batch(60, ratio=4050)
    assert turn.request() is False
    change(turn)
    assert turn.request() is (window_again if over else forecast_again)


def test_progress_is_compared_exactly():
    """99,999,999 / 399,999,997 tokens after 100,000,000 / 400,000,001: less, by so little that
    both are the same floating-point number. It is progress all the same."""
    module, budget = part("conversation"), part("budget")
    conversation = module.Conversation("system")
    answered(conversation, "a reply")
    chars = body_chars(conversation.snapshot.view())
    conversation.measure(
        usage(100_000_000, request_chars=400_000_001 * chars), 0, conversation.revision
    )
    line = budget.Budget(conversation, body_chars)
    conversation.decided(line.completed(None, 0), (None, None))
    conversation.decided(line.failed(budget.Trigger.ROOM, 0), (None, None))
    assert conversation.snapshot.progress.room_suppressed

    saved = json.loads(json.dumps(conversation.capture()))
    resumed = module.Conversation.restore(saved, "system")
    assert resumed.snapshot.progress == conversation.snapshot.progress
    resumed.measure(usage(99_999_999, request_chars=399_999_997 * chars), 0, resumed.revision)
    assert not budget.Budget(resumed, body_chars).completed(None, 0).room_suppressed


def test_clear_starts_anew():
    turn = _failing(over=True)
    turn.sizes.clear()
    turn.conversation.clear(turn.conversation.snapshot.system)
    turn.asks()
    assert turn.request() is False
    turn.answers("")
    assert turn.requests(1500, 60) == [True, False]
