"""A summary request that does not fit, and messages that cannot be made shorter (step 6).

The sizes are those of the spec's cases, in tokens at four characters each, see ``kit``.

Environment: local-faked. Layer: unit. Every test: new interface.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from ayder_cli.context.facts import ContextOverflow, Limits, Stop
from tests.context.kit import (
    Model, ask, body_chars, calibrate, calls, compactor, filled, part, reply, result, system_of,
    usage, user, window,
)


class Talk:
    """A conversation built from sizes, with a model that follows a script."""

    def __init__(
        self, system: int, limit: int | None = None, *, cap: int | None = None,
        counted: bool = True,
    ) -> None:
        self.conversation = part("conversation").Conversation(system_of(4 * system), ("p", "m"))
        budget = part("budget")
        self.budget = budget.Budget(self.conversation, body_chars, budget.Caps(output=cap))
        self.model = Model()
        self.folding = compactor(self.conversation, self.model, budget=self.budget)
        if counted:
            calibrate(self.conversation)
        if limit:
            self.conversation.learn(window(limit))

    @property
    def now(self) -> Any:
        return self.conversation.snapshot

    @property
    def size(self) -> float:
        return body_chars(self.now.view()) / 4

    def asks(self, tokens: int, *, accepted: bool = False) -> int:
        index = ask(self.conversation, filled(user(""), 4 * tokens)["content"])
        if accepted:
            self.conversation.accept_request()
        return index

    def says(self, tokens: int) -> int:
        """A reply that ends its turn."""
        self.conversation.close_request()
        return self.conversation.append(filled(reply(""), 4 * tokens))

    def batch(self, tokens: int, *names: str) -> int:
        """Calls with their results, the last of which holds what is left of ``tokens``."""
        names = names or ("read_file",)
        messages = [calls(*names), *(result(name, "") for name in names)]
        used = sum(body_chars([m, m]) - body_chars([m]) for m in messages[:-1])
        for message in [*messages[:-1], filled(messages[-1], 4 * tokens - used)]:
            index = self.conversation.append(message)
        return index

    def folds(self, tokens: int) -> None:
        """Everything so far is behind a checkpoint of this size."""
        end = len(self.now)
        self.conversation.install(self.now.folded(end, self._text(end, tokens)).checkpoint)

    def switches(self, limit: int) -> None:
        self.conversation.retarget(("p", "smaller"))
        self.conversation.learn(window(limit))

    def ends(self) -> list[int]:
        """Up to which message each summary request went."""
        return [end for end, _ in self._asked]

    def answers(self, *items: Any) -> None:
        """What the model says to each summary request: a checkpoint of so many tokens, or an
        exception, or a function of the size of the request that returns a ``Summary``."""
        self._asked: list[tuple[int, int]] = []

        def item(answer: Any) -> Any:
            def given(view: Any) -> Any:
                now, size = self.now, body_chars(view)
                end = next(
                    e for e in range(now.covered + 1, len(now) + 1) if now.view(e) == view[:-1]
                )
                self._asked.append((end, -(-size // 4)))
                if isinstance(answer, int):
                    counted = usage(size, 4, request_chars=4 * size)  # four characters each
                    return part("compaction").Summary(self._text(end, answer), counted)
                return answer(size) if callable(answer) else answer
            return given

        self.model.script = [item(answer) for answer in items]

    def _text(self, end: int, tokens: int) -> str:
        empty = self.now.folded(end, "").view(end)
        return "s" * (4 * tokens - body_chars(empty) + body_chars(self.now.view()[:1]))

    def automatic(self) -> Any:
        return asyncio.run(self.folding.automatic())

    def manual(self) -> Any:
        return asyncio.run(self.folding.manual())


def cut(stop: Stop, *, to: int | None = None, prompt: Any = True, completion: Any = None) -> Any:
    """A reply cut off with ``stop``: after ``completion`` tokens, or where the prompt and it
    reach ``to``. ``prompt`` says whether the server counted the request."""
    def reached(chars: int) -> Any:
        asked = -(-chars // 4) if prompt else None
        wrote = to - asked if to else completion
        return part("compaction").Summary("They had", usage(asked, wrote, stop=stop))
    return reached


def refusal(limit: int | None = None) -> Any:
    """The server refuses the request. With a ``limit`` it names that and what it counted."""
    def refused(chars: int) -> ContextOverflow:
        if limit is None:
            return ContextOverflow("prompt too long")
        asked = -(-chars // 4)
        return ContextOverflow("too long", window=limit, request=asked, request_chars=chars)
    return refused


# ---- eight units ----------------------------------------------------------------------------


def _eight(talk: Talk) -> int:
    """Eight units, the fifth of which loads a skill and the last of which is the open request.
    Returns where the first four end."""
    talk.asks(100, accepted=True)
    talk.batch(100, "a", "b")
    talk.batch(100, "c")
    talk.says(100)
    half = len(talk.now)
    skill = "How to tidy up."
    talk.conversation.append(user(skill), load=part("conversation").SkillText("tidy", 0, len(skill)))
    talk.says(100)
    talk.says(100)
    ask(talk.conversation, "And the open one.")
    return half


@pytest.mark.parametrize("finish", ["completes", "cancelled"])
@pytest.mark.parametrize("why", ["refused", Stop.LENGTH, Stop.WINDOW, Stop.OUTPUT_CAP])
def test_eight_then_four_and_four(why, finish):
    module = part("compaction")
    talk = Talk(1000, 1950)
    half, end = _eight(talk), len(talk.now)
    talk.conversation.measure(usage(1000, 400), 4000, talk.conversation.revision)

    async def run() -> None:
        reached, go = asyncio.Event(), asyncio.Event()

        async def held() -> str:
            reached.set()
            await go.wait()
            return "All of it."

        first = refusal() if why == "refused" else cut(why, completion=9)
        talk.answers(first, lambda chars: module.Summary("They began."), lambda chars: held())
        task = asyncio.create_task(talk.folding.automatic())
        waiting = asyncio.create_task(reached.wait())
        await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
        assert talk.ends() == [end, half, end]

        # The first four are behind a checkpoint. The open request and the skill come after it.
        assert talk.now.covered == half and talk.now.checkpoint.pinned is None
        assert "tidy" not in talk.now.checkpoint.text and "open one" not in talk.now.checkpoint.text
        assert talk.model.requests[2][:-1] == talk.now.view()
        assert talk.folding.seen == []

        if finish == "cancelled":
            task.cancel()
            await asyncio.wait({task})
            assert task.cancelled()
        go.set()
        await asyncio.wait({task})

    asyncio.run(run())
    (done,) = talk.folding.seen
    if finish == "cancelled":
        assert done.status is module.Status.INTERRUPTED
        assert talk.now.covered == half and talk.now.checkpoint.summary == "They began."
        # A fold that did not end is not what the next one is compared with.
        assert talk.now.progress.last_compacted_size is None
    else:
        assert done.status is module.Status.DONE and done.folded == end
        assert talk.now.checkpoint.summary == "All of it."
        text = talk.now.checkpoint.text
        assert text.count("How to tidy up.") == text.count("And the open one.") == 1


# ---- the smallest piece, and nothing proves that it cannot fit --------------------------------


def _plain(cap: int | None = None, **more: Any) -> Talk:
    talk = Talk(1000, 4096, cap=cap, **more)
    talk.says(2000)
    talk.asks(1500)
    return talk


def _fused(cap: int | None = None) -> Talk:
    """The skill's 1,800 tokens are in the closed request, and count once."""
    talk = Talk(1000, 4096, cap=cap)
    message = filled(user("k" * 7200 + "do "), 4 * 1980)
    text = message["content"]
    load = part("conversation").SkillText("tidy", 0, 7200)
    talk.conversation.append(message, request=(7200, len(text)), load=load)
    talk.says(20)
    talk.asks(1150)
    return talk


@pytest.mark.parametrize("stop", [Stop.OUTPUT_CAP, Stop.LENGTH])
@pytest.mark.parametrize("build", [_plain, _fused])
def test_minimum_keeps_what_the_reply_cap_cut(build, stop):
    module = part("compaction")
    talk = build(cap=32)
    before = talk.now.view()
    talk.answers(cut(stop, completion=32))
    done = talk.automatic()
    assert (done.status, done.folded) == (module.Status.FAILED, 0)
    assert talk.now.view() == before and len(talk.ends()) == 1
    assert stop.value in done.reason and "max_output_tokens 32" in done.reason
    assert "32 out" in done.reason and f"{talk._asked[0][1]:,} tokens in" in done.reason
    # The request goes out as it is, and the next one asks for no summary either.
    assert talk.automatic() is None

    talk.answers(cut(stop, completion=32))
    assert talk.manual().status is module.Status.STOPPED
    assert talk.now.view() == before


@pytest.mark.parametrize(
    ("answer", "limits", "known"),
    [
        pytest.param(cut(Stop.LENGTH, prompt=False), window(4096), "", id="no-counts"),
        pytest.param(cut(Stop.LENGTH), window(4096), " in", id="no-completion"),
        pytest.param(
            cut(Stop.LENGTH, prompt=False, completion=900), window(4096), "900 out", id="no-prompt"
        ),
        pytest.param(cut(Stop.LENGTH, completion=100), window(4096), "100 out", id="below-window"),
        pytest.param(
            cut(Stop.LENGTH, completion=2000), Limits(None, 4096, None, {}), "2,000 out",
            id="window-unknown",
        ),
    ],
)
def test_minimum_keeps_unproved_units(answer, limits, known):
    module = part("compaction")
    for way, status in (("automatic", "FAILED"), ("manual", "STOPPED")):
        talk = _plain()
        talk.conversation.learn(limits)
        if limits.window is None:
            talk = Talk(1000)
            talk.conversation.learn(limits)
            talk.says(2000)
            talk.asks(1500)
        before = talk.now.view()
        talk.answers(answer)
        done = getattr(talk, way)()
        assert done.status is module.Status[status] and len(talk.ends()) == 1
        assert talk.now.view() == before and known in done.reason and "None" not in done.reason


@pytest.mark.parametrize("why", ["refused", "cut"])
def test_minimum_keeps_a_unit_behind_an_unmeasured_checkpoint(why):
    """No ratio: whether the checkpoint or the unit takes the room cannot be told."""
    module = part("compaction")
    talk = Talk(1000, 4096, cap=32, counted=False)
    talk.says(100)
    talk.folds(50)
    talk.says(2000)
    before = talk.now.view()
    talk.answers(refusal() if why == "refused" else cut(Stop.LENGTH, prompt=False, completion=32))
    done = talk.manual()
    assert done.status is module.Status.STOPPED and talk.now.view() == before
    assert ("prompt too long" if why == "refused" else "32 out") in done.reason


@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_minimum_keeps_what_only_the_instruction_pushes_over(way):
    module = part("compaction")
    talk = Talk(1000, 4096)
    talk.conversation.measure(usage(1000, 400), 4000, talk.conversation.revision)
    talk.says(3050)
    talk.asks(20)
    before = talk.now.view()
    talk.answers()
    done = getattr(talk, way)()
    assert done.status is module.Status["FAILED" if way == "automatic" else "STOPPED"]
    assert talk.now.view() == before and "4,096" in done.reason
    if way == "automatic":
        assert talk.automatic() is None


# ---- a unit that is proven not to fit ----------------------------------------------------------


def _large_batch() -> tuple[Talk, list[int], list[str]]:
    talk = Talk(1000, 4096)
    talk.asks(100, accepted=True)
    last = talk.batch(8000, "grep", "read_file")
    talk.answers()
    return talk, [last + 1], ["grep", "read_file", "8,000 tokens"]


def _closed_request_before_a_batch() -> tuple[Talk, list[int], list[str]]:
    talk = Talk(14_950, 32_768)
    ask(talk.conversation, filled(user("Look at the log. "), 200)["content"])
    last = talk.batch(17_600)
    talk.says(150)
    talk.asks(100)
    talk.answers(cut(Stop.LENGTH, to=32_768))
    return talk, [last + 1], ["request", "read_file", "17,600 tokens"]


def _large_closed_request() -> tuple[Talk, list[int], list[str]]:
    talk = Talk(14_950, 200_000)
    talk.asks(20_000)
    last = talk.says(300)
    talk.switches(32_768)
    talk.asks(100)
    talk.answers(refusal())
    return talk, [last + 1], ["request", "20,000 tokens", "reply"]


def _large_closed_request_behind_a_checkpoint() -> tuple[Talk, list[int], list[str]]:
    talk = Talk(1000, 200_000)
    talk.says(900)
    talk.folds(500)
    talk.asks(3000)
    last = talk.says(200)
    talk.switches(4096)
    talk.asks(50)
    talk.answers(refusal(4096))
    return talk, [last + 1], ["request", "3,000 tokens", "reply"]


def _window_cut(cap: int | None, checkpoint: int, batch: int, stop: Stop) -> Any:
    def build() -> tuple[Talk, list[int], list[str]]:
        talk = Talk(15_000, 32_768, cap=cap)
        talk.says(6000)
        talk.folds(checkpoint)
        last = talk.batch(batch)
        talk.says(700)
        talk.asks(200)
        talk.answers(cut(stop, to=32_768))
        return talk, [last + 1], ["read_file", f"{batch:,} tokens"]
    return build


def _second_piece(first: int, prompt: int) -> Any:
    def build() -> tuple[Talk, list[int], list[str]]:
        talk = Talk(1000, 4096)
        one = talk.says(1200)
        two = talk.says(2050)
        if prompt:
            talk.asks(prompt)
        talk.answers(first)
        return talk, [one + 1, two + 1], ["reply", "2,050 tokens"]
    return build


def _large_reply(checkpoint: int, answer: Any) -> Any:
    def build() -> tuple[Talk, list[int], list[str]]:
        talk = Talk(1000, 200_000)
        if checkpoint:
            talk.says(9000)
            talk.folds(checkpoint)
        last = talk.says(8000)
        talk.switches(4096)
        talk.answers(answer)
        return talk, [last + 1], ["reply", "8,000 tokens"]
    return build


PROVEN = {
    "i-batch-after-the-open-request": _large_batch,
    "ii-batch-after-a-closed-request": _closed_request_before_a_batch,
    "iii-closed-request": _large_closed_request,
    "iii-closed-request-and-checkpoint": _large_closed_request_behind_a_checkpoint,
    "iv-length": _window_cut(None, 1500, 16_000, Stop.LENGTH),
    "iv-length-below-the-cap": _window_cut(4096, 3500, 13_600, Stop.LENGTH),
    "iv-window": _window_cut(None, 1500, 16_000, Stop.WINDOW),
    "v-second-piece": _second_piece(1100, 0),
    "v-second-piece-and-prompt": _second_piece(1040, 50),
    "vi-reply": _large_reply(0, refusal()),
    "vi-reply-and-checkpoint": _large_reply(500, refusal(4096)),
    "vi-reply-and-large-checkpoint": _large_reply(3064, refusal(4096)),
}


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize("name", PROVEN)
def test_proven_excess_stubs_whole_unit(name, way):
    module = part("compaction")
    talk, ends, named = PROVEN[name]()
    held, raw, script = talk.now.checkpoint, talk.now.read(), len(talk.model.script)
    # Idle, the units after it are folded too, with the note in the request.
    talk.model.script += [lambda view: "The rest."] * (way == "manual")
    done = getattr(talk, way)()

    if way == "automatic":
        assert done.status is module.Status.STOPPED
        assert talk.now.covered == ends[-1] and len(talk.ends()) == script
        note = talk.now.checkpoint.summary
        earlier = held.summary if held else "s" * 100 if name.startswith("v-") else "[Not"
        assert note.startswith(earlier)
    else:
        assert done.status is module.Status.DONE
        left = [unit.start for unit in talk.now.units()]
        assert left in ([], [talk.now.open_request])
        note = talk.now.checkpoint.summary + str(talk.model.requests[script:])
    assert talk.ends() == ends[:script] and all(word in note for word in named)
    # What is there no longer blocks a prompt, and nothing is gone.
    assert talk.budget.admits_prompt(talk.now.prefix(request=False))
    assert talk.now.read() == raw
    for word in named:
        assert word in done.line
    talk.conversation.close_request()
    talk.asks(8)
    assert talk.budget.left(talk.now.view()) > 0


def test_minimum_estimate_gets_one_attempt():
    """The figures are another model's. It counted three times as many tokens."""
    module = part("compaction")
    talk = Talk(1000, 200_000)
    closed = talk.asks(3500)
    talk.conversation.close_request()
    talk.switches(4096)
    talk.asks(100)

    def fits(chars: int) -> Any:
        return module.Summary("They asked.", usage(chars // 12, 5, request_chars=chars))

    talk.answers(fits)
    done = talk.automatic()
    assert done.status is module.Status.DONE and done.folded == 1
    assert talk.ends() == [closed + 1]  # the closed request alone, not with the open one
    assert not talk.budget.estimated
    assert talk.now.checkpoint.summary == "They asked."


def test_a_note_names_what_is_gone():
    talk = Talk(1000, 4096)
    ask(talk.conversation, "Fix the parser.")
    talk.conversation.accept_request()
    batch = calls("write_file")
    batch["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"path": "src/parser.py", "content": "c" * 30_000}
    )
    talk.conversation.append(batch)
    talk.conversation.append(result("write_file", "Written."))
    talk.conversation.close_request()
    assert talk.manual().status is part("compaction").Status.DONE
    note = talk.now.checkpoint.summary
    assert 'the request "Fix the parser."' in note and 'path="src/parser.py"' in note
    assert "content=30,002 characters" in note and "cccc" not in note


def test_no_note_where_none_fits():
    """The checkpoint leaves room for a prompt and not for one more line."""
    module = part("compaction")
    talk = Talk(1000, 200_000)
    talk.says(9000)
    talk.folds(3085)
    talk.says(8000)
    talk.switches(4096)
    held = talk.now.checkpoint
    talk.asks(8)
    talk.answers(refusal(4096))
    done = talk.automatic()
    assert done.status is module.Status.STOPPED and done.folded == 0
    assert talk.now.checkpoint == held
    assert "3,085" in done.reason and "4,096" in done.reason
    assert talk.budget.admits_prompt(talk.now.prefix())
