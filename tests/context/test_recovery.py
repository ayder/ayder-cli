"""One ordinary request from the check before it to the last word on a refusal (step 7).

``Server`` stands for the provider: it counts four characters a token, refuses what is longer
than its limit, in one of the ways the drivers report, and answers the rest. ``Loop`` stands for
the chat loop: it sends when it is told to and says what became of it.

Environment: local-faked. Layer: unit. Every test: new interface, but for those that keep what
worked before a fix beside it (preservation), and say so: a view that is still too long without
its skill, the ``nothing`` case of the check after a fold that failed, and five cases of
``test_nothing_is_sent_after_any_measurement_that_ends_the_turn``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ayder_cli.context.facts import ContextOverflow
from tests.context.kit import (
    Ends, Talk, ask, body_chars, calls, filled, part, reply, result, usage, user, window,
)


class Server:
    def __init__(self, limit: int, names: str = "prompt") -> None:
        self.limit = limit
        self.for_requests: int | None = None  # its limit for these, where that is another
        self.says: int | None = None  # the limit it names, where that is another
        self.names = names
        self.summaries: list[str] = []  # what to answer to the first summary requests
        self.asked: list[tuple[str, int]] = []  # each request: its kind and its tokens
        self.refused = 0
        self.dense = ""  # a text of which it counts five characters a token

    def takes(self, kind: str, view: list[dict[str, Any]]) -> Any:
        chars = body_chars(view)
        dense = sum(len(self.dense) for message in view if message["content"] == self.dense)
        tokens = -(-(chars - dense) // 4) + -(-dense // 5)
        self.asked.append((kind, tokens))
        limit = self.limit
        if kind == "request" and self.for_requests is not None:
            limit = self.for_requests
        if tokens <= limit:
            return usage(tokens, 10, request_chars=chars)
        self.refused += 1
        limit = limit if self.says is None else self.says
        figures: dict[str, Any] = {"request_chars": chars}
        if self.names == "prompt":
            figures |= {"window": limit, "request": tokens}
        elif self.names == "total":
            figures |= {
                "window": limit, "request": tokens + 800, "request_is_prompt_only": False
            }
        elif self.names == "window":
            figures |= {"window": limit}
        raise ContextOverflow(f"too long: {self.names}", **figures)

    def of(self, kind: str) -> list[int]:
        return [tokens for asked, tokens in self.asked if asked == kind]


class Loop:
    def __init__(self, talk: Talk, server: Server) -> None:
        self.talk, self.server = talk, server
        self.told: list[str] = []
        self.ends: list[int] = []
        module = part("recovery")
        self.next = module.Next
        talk.folding.summarize = self._summary
        self.requests = module.Requests(talk.folding, tell=self.told.append)

    async def _summary(self, view: list[dict[str, Any]]) -> Any:
        now = self.talk.now
        self.ends.append(next(
            e for e in range(now.covered + 1, len(now) + 1) if now.view(e) == view[:-1]
        ))
        counted = self.server.takes("summary", view)
        text = self.server.summaries.pop(0) if self.server.summaries else "They talked."
        return part("compaction").Summary(text, counted)

    async def sends(self) -> Any:
        """What the loop does for one request. None when it was answered."""
        conversation = self.talk.conversation
        verdict = await self.requests.prepare()
        while verdict.next is self.next.SEND:
            revision = conversation.revision
            try:
                counted = self.server.takes("request", conversation.snapshot.view())
            except ContextOverflow as refusal:
                verdict = await self.requests.refused(refusal, revision)
                continue
            conversation.accept_request()
            conversation.measure(counted, 0, revision)
            return None
        return verdict

    def request(self) -> Any:
        return asyncio.run(self.sends())

    def turn(self, text: str) -> Any:
        """The user asks, and the server answers with words or not at all."""
        ask(self.talk.conversation, text)
        if verdict := self.request():
            return verdict
        self.talk.conversation.append(reply("Fine."))
        self.talk.conversation.close_request()
        return None


def _skill_prompt(talk: Talk, skill: int, command: int) -> int:
    """``/skill tidy <command>``: the skill's text and the command in one message."""
    message = filled(user("k" * 4 * skill + "do it "), 4 * (skill + command))
    load = part("conversation").SkillText("tidy", 0, 4 * skill)
    text = message["content"]
    return talk.conversation.append(message, request=(4 * skill, len(text)), load=load)


# ---- what is stored is too long, or what was just asked ----------------------------------------


@pytest.mark.parametrize("known", ["reported", "refused"])
@pytest.mark.parametrize("idle_first", [False, True])
def test_stored_excess_vs_staged_prompt(idle_first, known):
    """5,000 tokens of summary on a window of 4,096. Nothing that comes after it is to blame."""
    part("recovery")
    talk = Talk(1000, 200_000)
    talk.says(9000)
    talk.folds(5000)
    talk.conversation.retarget(("p", "smaller"))
    if known == "reported":
        talk.conversation.learn(window(4096))
    loop = Loop(talk, Server(100_000 if known == "reported" else 4096))
    held = talk.now.checkpoint
    if idle_first and known == "reported":
        done = asyncio.run(loop.requests.compact())
        assert done.status is part("compaction").Status.FULL and talk.folding.seen == [done]
        assert "5,000" in done.line and "4,096" in done.line
    asked = ask(talk.conversation, "Hello?")
    verdict = loop.request()
    assert verdict.next is loop.next.STOP
    assert "5,000" in verdict.reason and "4,096" in verdict.reason
    assert loop.server.of("summary") == []
    assert len(loop.server.of("request")) == (0 if known == "reported" else 1)
    assert talk.now.checkpoint == held and talk.now.excluded == frozenset()
    assert talk.now.open_request is None and talk.now.view()[-1] == user("Hello?")
    assert talk.now.read(asked)[0][1] == user("Hello?")

    # A model that takes it goes on where this one stopped.
    talk.conversation.retarget(("p", "larger"))
    talk.conversation.learn(window(200_000))
    loop.server.limit = 200_000
    assert loop.turn("And now?") is None


def test_a_refusal_takes_back_what_was_folded_for_the_prompt():
    """The fold before the request put the skill and the command behind the checkpoint. The
    server then says it takes 4,096 tokens, not 8,192."""
    part("recovery")
    talk = Talk(1000, 8192)
    talk.says(900)
    talk.folds(500)
    for _ in range(3):
        talk.says(1000)
    talk.conversation.measure(usage(1000, 700), 4000, talk.conversation.revision)
    prompt = _skill_prompt(talk, 3200, 100)
    before = talk.now
    loop = Loop(talk, Server(8192))
    loop.server.for_requests = 4096
    verdict = loop.request()

    assert verdict.next is loop.next.STOP and "tidy" in verdict.reason and "4,096" in verdict.reason
    assert len(loop.server.of("request")) == 1 and loop.ends == [len(before)]
    assert talk.now.checkpoint == before.checkpoint and talk.now.progress == before.progress
    assert talk.now.excluded == {prompt} and talk.now.skills() == []
    assert talk.now.open_request is None and talk.now.read() == before.read()
    assert talk.budget.window == 4096  # what the refusal said stays

    loop.server.limit = 4096
    assert loop.turn("Then without it.") is None
    assert "kkkk" not in str(talk.now.view())


def test_a_prompt_that_cannot_fit_is_not_sent():
    part("recovery")
    talk = Talk(1000, 4096)
    talk.says(900)
    talk.folds(500)
    prompt = _skill_prompt(talk, 3200, 100)
    loop = Loop(talk, Server(100_000))
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and "tidy" in verdict.reason and "4,096" in verdict.reason
    assert loop.server.asked == [] and talk.now.excluded == {prompt}
    assert loop.turn("Then without it.") is None


def test_a_skill_makes_way_for_the_next_prompt():
    """Another model has no room for the skill beside the summary; without it there is."""
    part("recovery")
    talk = Talk(1000, 200_000)
    text = "k" * 8000
    load = part("conversation").SkillText("tidy", 0, len(text))
    talk.conversation.append(user(text), load=load)
    talk.says(2000)
    talk.folds(3500)
    talk.switches(4096)
    loop = Loop(talk, Server(4096))
    assert loop.turn("Go on.") is None
    assert len(loop.told) == 1 and "tidy" in loop.told[0]
    assert loop.server.of("summary") == [] and talk.now.skills() == []


# ---- what is asked for after a refusal ---------------------------------------------------------


@pytest.mark.parametrize("names", ["prompt", "total", "window", "nothing"])
def test_refusal_candidate_sequence(names):
    """Eight messages of 1,000 tokens, refused at 4,096. What was refused is not sent again."""
    part("recovery")
    talk = Talk(115, counted=False)
    for _ in range(8):
        talk.says(1000)
    loop = Loop(talk, Server(4096, names))
    ask(talk.conversation, filled(user(""), 400)["content"])
    assert loop.request() is None

    first, *rest = loop.server.asked
    assert first == ("request", 8215)
    assert [kind for kind, _ in rest] == ["summary"] * (len(rest) - 1) + ["request"]
    sizes = loop.server.of("summary")
    known = names != "nothing"
    if names == "prompt":
        assert loop.ends[0] == 2 and loop.server.refused == 1  # nothing else was too long
    else:
        # No count of the prompt: half of the messages at first, then half of those.
        assert loop.ends[:2] == [4, 2] and max(sizes) < 8215
        assert loop.server.refused == 2 or not known
    assert talk.budget.window == (4096 if known else None)
    assert not known or "refusal" in talk.budget.window_source
    assert len(talk.folding.seen) == 1 and talk.now.pending is None


@pytest.mark.parametrize("batches", [1, 2])
def test_a_refused_batch_is_not_sent_again(batches):
    """The turn's request was answered with calls. A refusal without figures comes after them."""
    part("recovery")
    talk = Talk(500, counted=False)
    asked = talk.asks(100, accepted=True)
    ends = [talk.batch(1000) + 1 for _ in range(batches)]
    loop = Loop(talk, Server({1: 1500, 2: 2400}[batches], "nothing"))
    verdict = loop.request()
    if batches == 2:
        assert loop.ends == ends and verdict is None
        return
    # The request and its batch are what was refused, so nothing smaller is left to ask for.
    assert loop.server.of("summary") == [] and loop.server.of("request") == [1600]
    assert verdict.next is loop.next.STOP and "read_file" in verdict.reason
    assert talk.now.covered == ends[0] and talk.now.excluded == frozenset()
    assert talk.now.request_text(asked) in talk.now.checkpoint.text
    assert loop.turn("Go on.") is None


def test_no_summary_where_the_fixed_part_fills_the_window():
    part("recovery")
    talk = Talk(3000, counted=False)
    talk.says(500)
    talk.asks(100)
    loop = Loop(talk, Server(2000))
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and "2,000" in verdict.reason
    assert loop.server.asked == [("request", 3600)] and talk.now.view()[-1]["role"] == "user"


def test_no_summary_where_an_answered_request_fills_the_window():
    """It stays word for word, so a summary of what came after it changes too little."""
    part("recovery")
    talk = Talk(1000, counted=False)
    talk.asks(1500, accepted=True)
    talk.batch(300)
    loop = Loop(talk, Server(2500))
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and "2800" in verdict.reason and "2500" in verdict.reason
    assert loop.server.asked == [("request", 2800)] and talk.now.excluded == frozenset()


def test_a_note_leaves_the_prompt_alone():
    """The reply before it is what does not fit. The prompt is there when the next one comes."""
    part("recovery")
    talk = Talk(1000, counted=False)
    talk.says(8000)
    ask(talk.conversation, "What was that?")
    loop = Loop(talk, Server(4096))
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and "reply" in verdict.reason
    assert len(loop.server.asked) == 1 and talk.now.excluded == frozenset()
    assert loop.turn("Go on.") is None
    assert user("What was that?") in talk.now.view()


def test_nothing_known_and_nothing_accepted():
    """Neither the request nor the smallest summary request gets through, and no figure says
    why. The conversation goes back to what the server last took."""
    part("recovery")
    talk = Talk(500, counted=False)
    talk.says(300)
    talk.folds(100)
    talk.says(1000)
    before = talk.now
    prompt = talk.asks(50)
    loop = Loop(talk, Server(0, "nothing"))
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and "too long" in verdict.reason
    assert [kind for kind, _ in loop.server.asked] == ["request", "summary"]
    assert talk.now.excluded == {prompt} and talk.now.view() == before.view()


def test_a_cap_that_leaves_no_room_is_told_once():
    part("recovery")
    talk = Talk(1000, 4096, cap=4000)
    loop = Loop(talk, Server(4096))
    assert loop.turn("Hello.") is None and loop.turn("Again.") is None
    assert len(loop.told) == 1 and "max_output_tokens" in loop.told[0]


@pytest.mark.parametrize(
    ("names", "known", "again"),
    [("nothing", 4096, True), ("prompt", 4096, True), ("prompt", 3900, False)],
    ids=["no-figure", "smaller-window", "same-window"],
)
def test_a_failed_fold_before_the_request(names, known, again):
    """It brought nothing. Only a refusal that says something new is worth another."""
    part("recovery")
    talk = Talk(1000, known)
    for _ in range(3):
        talk.says(1000)
    talk.conversation.measure(usage(1000, 500), 4000, talk.conversation.revision)
    prompt = talk.asks(10)
    loop = Loop(talk, Server(3900, names))
    loop.server.summaries = [""]
    verdict = loop.request()
    assert len(talk.folding.seen) == (2 if again else 1)
    if again:
        assert verdict is None
    else:
        assert verdict.next is loop.next.STOP and talk.now.excluded == {prompt}


# ---- a prompt that is refused for good ---------------------------------------------------------


@pytest.mark.parametrize("fused", [False, True], ids=["prompt", "skill-and-command"])
@pytest.mark.parametrize("history", [0, 6], ids=["first", "later"])
def test_refused_replay_rolls_back_only_pending(history, fused):
    """Whatever is sent is refused, before the recovery and after it."""
    part("recovery")
    talk = Talk(500, counted=False)
    for _ in range(history):
        talk.says(100)
    prompt = _skill_prompt(talk, 40, 20) if fused else talk.asks(60)
    raw = talk.now.read()
    loop = Loop(talk, Server(100_000, "nothing"))
    loop.server.for_requests = 0
    verdict = loop.request()

    assert verdict.next is loop.next.STOP and "too long: nothing" in verdict.reason
    # One replay after a recovery, none where there was nothing to fold.
    assert len(loop.server.of("request")) == (2 if history else 1)
    assert loop.ends == ([3, 7] if history else [])
    # The first piece holds what was answered long ago and stays. The second held the prompt.
    assert talk.now.covered == (3 if history else 0)
    assert talk.now.excluded == {prompt} and talk.now.skills() == []
    assert talk.now.open_request is None and talk.now.read() == raw

    loop.server.for_requests = None
    assert loop.turn("Hi.") is None
    view = str(talk.now.view())
    assert "do it" not in view and "kkkk" not in view
    restored = part("conversation").Conversation.restore(
        talk.conversation.capture(), talk.now.system
    )
    assert restored.snapshot.view() == talk.now.view()


def test_an_answered_request_is_not_excluded():
    """Its batch was refused, and so was the replay after the recovery."""
    part("recovery")
    talk = Talk(500, counted=False)
    talk.asks(100, accepted=True)
    for _ in range(3):
        talk.batch(200)
    loop = Loop(talk, Server(100_000, "nothing"))
    loop.server.for_requests = 0
    verdict = loop.request()
    assert verdict.next is loop.next.STOP and len(loop.server.of("request")) == 2
    assert talk.now.excluded == frozenset() and talk.now.open_request is None
    loop.server.for_requests = None
    assert loop.turn("Hi.") is None


@pytest.mark.parametrize("when", ["before-the-request", "after-the-refusal"])
def test_taken_back_after_the_fold(when):
    """The user takes the prompt back when the fold that holds it is there already, or while the
    recovery asks for its second piece. The skill stays, the command goes."""
    part("recovery")
    talk = Talk(500, 4096 if when == "before-the-request" else None)
    for _ in range(6):
        talk.says(500)
    talk.conversation.measure(usage(1000, 700), 4000, talk.conversation.revision)
    _skill_prompt(talk, 40, 20)
    before = talk.now
    loop = Loop(talk, Server(100_000, "nothing"))

    async def run() -> None:
        if when == "before-the-request":
            assert (await loop.requests.prepare()).next is loop.next.SEND
            assert talk.now.covered == len(talk.now)
            return
        stop: list[bool] = []
        talk.folding.stopped = lambda: bool(stop)
        summarize = talk.folding.summarize

        async def second_is_too_late(view: Any) -> Any:
            if loop.ends:
                stop.append(True)
            return await summarize(view)

        talk.folding.summarize = second_is_too_late
        loop.server.for_requests = 0
        assert (await loop.sends()).next is loop.next.CANCELLED
        assert len(loop.server.of("request")) == 1

    asyncio.run(run())
    talk.conversation.abandon_request()
    assert talk.now.covered == (0 if when == "before-the-request" else 3)
    if when == "before-the-request":
        assert talk.now.progress == before.progress and talk.now.checkpoint is None
    assert [skill.name for skill in talk.now.skills()] == ["tidy"]
    assert "do it" not in str(talk.now.view())


def test_a_reset_during_the_recovery_ends_the_turn():
    part("recovery")
    talk = Talk(500, counted=False)
    for _ in range(4):
        talk.says(100)
    talk.asks(50)
    loop = Loop(talk, Server(300, "nothing"))

    async def cleared(view: Any) -> Any:
        talk.conversation.clear("anew")
        return part("compaction").Summary("Late.", usage(5, 5, request_chars=20))

    talk.folding.summarize = cleared
    assert loop.request().next is loop.next.CANCELLED
    assert talk.now.view() == [{"role": "system", "content": "anew"}]


# ---- what changed since the last look ----------------------------------------------------------


def _skill_and_command(talk: Talk) -> list[Any]:
    """An answered request whose batch loaded a skill of 16,000 characters and ran a command."""
    talk.asks(100, accepted=True)
    talk.conversation.append(calls("skill", "shell"))
    text = "k" * 16_000
    load = part("conversation").SkillText("tidy", 0, len(text))
    talk.conversation.append(result("skill", text), load=load)
    talk.conversation.append(result("shell", "two books are missing"))
    return [message for _, message in talk.now.read(3)]


@pytest.mark.parametrize("again", ["answered", "refused"])
def test_a_batch_without_its_skill_is_sent_as_it_is(again):
    """The first refusal names the window, and the skill makes way. That refusal was about the
    batch with the skill in it. What is left fits, and the command's output is part of it."""
    talk = Talk(1000, counted=False)
    shell = _skill_and_command(talk)
    loop = Loop(talk, Server(4096))
    if again == "refused":
        loop.server.for_requests, loop.server.says = 0, 4096
    verdict = loop.request()
    assert loop.server.of("summary") == [] and len(loop.told) == 1
    sizes = loop.server.of("request")
    assert len(sizes) == 2 and sizes[0] > 4096 > sizes[1]
    assert talk.now.checkpoint is None and talk.now.view()[-1:] == shell
    if again == "answered":
        assert verdict is None
    else:
        assert verdict.next is loop.next.STOP and talk.now.excluded == frozenset()


def test_a_view_still_too_long_without_its_skill():
    """Preservation: what is left is folded in pieces, and nothing of it is given up."""
    talk = Talk(1000, counted=False)
    talk.says(1500)
    talk.says(1500)
    _skill_and_command(talk)
    loop = Loop(talk, Server(4096))
    assert loop.request() is None
    assert len(loop.told) == 1 and loop.server.refused == 1
    assert loop.ends == [1, len(talk.now)] and len(loop.server.of("request")) == 2
    assert "Not summarized" not in str(talk.now.view())


@pytest.mark.parametrize("names", ["total", "window"])
def test_a_view_over_the_estimate_is_folded_before_the_replay(names):
    """The refusal of another model's server names its window and not the length of the prompt,
    so the length is still an estimate. Without the skill it is over the window by that."""
    talk = Talk(1000, 200_000)
    talk.says(1500)
    talk.says(1500)
    _skill_and_command(talk)
    talk.says(60)
    talk.conversation.retarget(("p", "other"))
    loop = Loop(talk, Server(4096, names))
    assert loop.turn("Go.") is None
    assert len(loop.told) == 1 and loop.server.refused == 1
    assert loop.server.of("summary") and len(loop.server.of("request")) == 2
    assert talk.now.excluded == frozenset()


@pytest.mark.parametrize(("names", "summaries"), [("prompt", 0), ("nothing", 1)])
def test_a_batch_beside_a_closed_request_in_the_checkpoint(names, summaries):
    """The checkpoint still carries a request of 2,000 tokens whose turn is over. A refusal is
    the moment to drop it, and says nothing about the batch without it."""
    from ayder_cli.context.settlement import Outcome, ToolResult, settle

    talk = Talk(1000, 200_000)
    talk.asks(2000, accepted=True)
    talk.batch(2000)
    talk.folds(2800)
    talk.conversation.close_request()
    talk.conversation.retarget(("p", "other"))
    loop = Loop(talk, Server(4096, names))
    talk.asks(100)
    assert loop.request() is None
    talk.conversation.append(calls("read_file"))
    read = ToolResult("read_file", "read_file", "r" * 2000, Outcome.RAN)
    settle(talk.budget, [read], cold=lambda call: call.content)
    assert loop.request() is None
    assert loop.server.refused == 1 and len(loop.server.of("request")) == 3
    # Where the figures show that it fits, it is sent. Where there are none, it is folded first.
    assert len(loop.server.of("summary")) == summaries
    assert talk.now.checkpoint.pinned != 0 and "Not summarized" not in str(talk.now.view())


def test_only_a_closed_request_in_the_checkpoint_to_drop():
    """Nothing but the prompt comes after the checkpoint, so there is nothing to summarize."""
    talk = Talk(1000, counted=False)
    talk.asks(2000, accepted=True)
    talk.folds(3500)
    talk.conversation.close_request()
    loop = Loop(talk, Server(4096, "nothing"))
    assert loop.turn("Go.") is None
    assert [kind for kind, _ in loop.server.asked] == ["request", "request"]


def test_a_prompt_the_figures_misjudge_is_sent():
    """The prompt's text is lighter than the rest. After the fold the figures still say it is
    too long, by a hundred tokens; the server is the one to ask."""
    talk = Talk(1000, counted=False)
    talk.says(2500)
    prompt = filled(user(""), 4 * 2900)["content"]
    index = ask(talk.conversation, prompt)
    loop = Loop(talk, Server(4096))
    loop.server.dense = prompt
    loop.server.summaries = ["s" * 1100]
    assert loop.request() is None
    assert [kind for kind, _ in loop.server.asked] == ["request", "summary", "request"]
    assert talk.budget.size(talk.now.view()) > 0 and loop.ends == [1]
    assert talk.now.excluded == frozenset() and talk.now.read(index)[0][1] == user(prompt)


@pytest.mark.parametrize("change", ["system", "ratio", "nothing"])
def test_the_prefix_is_checked_again_after_a_fold_that_failed(change):
    """While the summary was out, ``/addir`` made the system prompt longer, or the server's count
    showed that everything is. The summary so far leaves no room any more. Where neither
    changed (preservation), the request goes out as it is."""
    talk = Talk(1000, 4096, cap=500)
    talk.says(3000)
    talk.folds(2400)
    talk.says(300)
    prompt = talk.asks(50)
    held = talk.now.checkpoint
    loop = Loop(talk, Server(100_000))

    async def fails(view: Any) -> Any:
        chars = body_chars(view)
        if change == "system":
            talk.conversation.set_system(talk.now.system + "d" * 2800)
        tokens = chars // 3 if change == "ratio" else chars // 4
        return part("compaction").Summary("", usage(tokens, 5, request_chars=chars))

    talk.folding.summarize = fails
    verdict = loop.request()
    assert len(talk.folding.seen) == 1
    if change == "nothing":
        assert verdict is None and len(loop.server.of("request")) == 1
        return
    assert verdict and verdict.next is loop.next.STOP and "summary so far" in verdict.reason
    assert loop.server.asked == [] and talk.now.checkpoint == held
    assert talk.now.excluded == frozenset() and talk.now.view()[-1] == talk.now.read(prompt)[0][1]


def test_a_closed_request_stays_in_the_checkpoint_until_a_fold():
    """It is part of what the server has cached. Only a compaction rewrites that."""
    talk = Talk(1000, 200_000)
    talk.asks(2000, accepted=True)
    talk.folds(3500)
    talk.says(60)
    talk.switches(4096)
    held = talk.now.checkpoint
    loop = Loop(talk, Server(4096))
    verdict = loop.turn("Go.")
    assert verdict and verdict.next is loop.next.STOP and "3,500" in verdict.reason
    assert talk.now.checkpoint == held and loop.server.asked == []

    done = asyncio.run(loop.requests.compact())
    assert done.status is part("compaction").Status.DONE
    assert loop.turn("Go.") is None


@pytest.mark.parametrize("when", ["before-the-request", "after-the-refusal"])
def test_nothing_is_sent_after_a_cancel(when):
    talk = Talk(1000, 4096)
    talk.asks(50)
    before = talk.now
    loop = Loop(talk, Server(4096))
    if when == "before-the-request":
        talk.folding.stopped = lambda: True
        verdict = loop.request()
        assert verdict and verdict.next is loop.next.CANCELLED
        assert loop.server.asked == [] and talk.folding.seen == [] and talk.now == before
        return

    async def late() -> Any:
        assert (await loop.requests.prepare()).next is loop.next.SEND
        talk.folding.stopped = lambda: True
        refusal = ContextOverflow("too long", window=10)
        return await loop.requests.refused(refusal, talk.conversation.revision)

    assert asyncio.run(late()).next is loop.next.CANCELLED
    assert talk.now.view() == before.view() and talk.budget.window == 4096


def _skill_that_makes_way() -> Loop:
    talk = Talk(1000, counted=False)
    _skill_and_command(talk)
    return Loop(talk, Server(4096))


def _fold_that_fails() -> Loop:
    talk = Talk(1000, 4096)
    talk.says(1500)
    talk.says(2000)
    talk.asks(20)
    loop = Loop(talk, Server(4096))
    loop.server.summaries = [""]
    return loop


def _estimate_of_another_model() -> Loop:
    talk = Talk(1000, 200_000)
    talk.says(1500)
    talk.says(1500)
    _skill_and_command(talk)
    talk.says(60)
    talk.conversation.retarget(("p", "other"))
    talk.asks(20)
    return Loop(talk, Server(4096, "total"))


def _reply_that_fits_nowhere() -> Loop:
    talk = Talk(1000, 4096)
    talk.says(8000)
    talk.asks(20)
    return Loop(talk, Server(4096))


def _prompt_that_fits_nowhere() -> Loop:
    talk = Talk(1000, 4096)
    talk.asks(5000)
    return Loop(talk, Server(4096))


def _checkpoint_without_room() -> Loop:
    talk = Talk(1000, 200_000)
    talk.says(4000)
    talk.folds(3500)
    talk.switches(4096)
    talk.asks(20)
    return Loop(talk, Server(4096))


def _refused_prompt_that_fits_nowhere() -> Loop:
    """Only the refusal names the window, so that a cleared conversation knows of none."""
    talk = Talk(1000, counted=False)
    talk.asks(5000)
    return Loop(talk, Server(4096))


def _refused_checkpoint_without_room() -> Loop:
    talk = Talk(1000, counted=False)
    talk.says(5500)
    talk.folds(4000)
    talk.asks(20)
    return Loop(talk, Server(4096))


@pytest.mark.parametrize("how", Ends.HOW)
@pytest.mark.parametrize(
    "build",
    [
        _skill_that_makes_way, _fold_that_fails, _estimate_of_another_model,
        _reply_that_fits_nowhere, _prompt_that_fits_nowhere, _checkpoint_without_room,
        _refused_prompt_that_fits_nowhere, _refused_checkpoint_without_room,
    ],
)
def test_nothing_is_sent_after_any_measurement_that_ends_the_turn(build, how):
    """Every one of them, in turn, is the moment the turn ends: no request and no summary goes
    out after it, no prompt is given up, no skill unloaded, and the verdict says so.

    Preservation: ``_reply_that_fits_nowhere`` when cancelled, and both ``_refused`` ones when
    cancelled or about to be cleared. The others are regressions."""

    def run(nth: int) -> tuple[Ends, Any]:
        loop = build()
        ends = Ends(
            loop.talk, how, nth, lambda: (list(loop.server.asked), list(loop.told))
        )
        verdict = loop.request()
        return ends, verdict and verdict.next

    count, missed = run(0)[0].count, []
    for nth in range(1, count + 1):
        ends, verdict = run(nth)
        if not ends.quiet or verdict is not part("recovery").Next.CANCELLED:
            missed.append(nth)
    assert count and missed == []


@pytest.mark.parametrize("how", Ends.HOW)
def test_compact_does_nothing_after_the_check_that_ends_it(how):
    """``/compact`` looks for a skill that has to make way before it folds."""

    def run(nth: int) -> tuple[Ends, Any]:
        talk = Talk(1000, counted=False)
        _skill_and_command(talk)
        talk.conversation.close_request()
        talk.conversation.learn(window(4096))
        talk.conversation.measure(usage(1000), 4000, talk.conversation.revision)
        loop = Loop(talk, Server(4096))
        ends = Ends(talk, how, nth, lambda: (list(loop.server.asked), list(loop.told)))
        return ends, asyncio.run(loop.requests.compact())

    count = run(0)[0].count
    assert count and [nth for nth in range(1, count + 1) if not run(nth)[0].quiet] == []
