"""A summary request that does not fit, and messages that cannot be made shorter (step 6).

The sizes are those of the spec's cases, in tokens at four characters each, see ``kit``.

Environment: local-faked. Layer: unit. Every test: new interface, but for seven cases of
``test_nothing_changes_after_any_measurement_that_ends_the_turn`` (preservation), named there.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from ayder_cli.context.facts import ContextOverflow, Limits, Stop
from tests.context.kit import (
    Ends, Talk, ask, body_chars, calls, filled, part, reply, result, usage, user, window,
)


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
    assert done.status is module.Status.FULL and done.folded == 0
    assert talk.now.checkpoint == held
    assert "3,085" in done.reason and "4,096" in done.reason
    assert talk.budget.admits_prompt(talk.now.prefix())


# ---- what does not fit comes after messages that no summary makes shorter ----------------------


def _greeted(system: int = 1000, held: int = 0) -> Talk:
    """A conversation that begins with "Hi" and "Hello!", behind a checkpoint of ``held`` tokens."""
    talk = Talk(system, 4096)
    if held:
        talk.says(900)
        talk.folds(held)
    ask(talk.conversation, "Hi")
    talk.conversation.accept_request()
    talk.conversation.append(reply("Hello!"))
    talk.conversation.close_request()
    return talk


@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_what_comes_before_the_note_is_kept(way):
    """Baseline regression (R13): nothing is folded. The checkpoint there was, the skill and the
    open request are each in the new one once, and a result still names its call. The request is
    one of the messages, so it is still there when its turn is over."""
    module = part("compaction")
    talk = _greeted(held=60)
    earlier = talk.now.checkpoint.summary
    skill = "How to tidy up."
    talk.conversation.append(user(f"{skill} Now."), load=part("conversation").SkillText("tidy", 0, len(skill)))
    ask(talk.conversation, 'Say "both".\nThen stop.')
    talk.conversation.accept_request()
    talk.batch(60, "glob")
    end, raw = talk.batch(8000, "grep", "read_file") + 1, talk.now.read()
    talk.answers(600)
    done = getattr(talk, way)()

    assert done.status is module.Status["STOPPED" if way == "automatic" else "DONE"]
    assert len(talk.ends()) == 1 and (talk.now.covered, talk.now.read()) == (end, raw)
    held = talk.now.checkpoint
    assert held.summary.startswith(f"{earlier}\n\n") and held.summary_usage is None
    assert held.text.count(skill) == held.text.count('Say "both".\nThen stop.') == 1
    quoted = held.summary[len(earlier):held.summary.index("[Not summarized")].strip().split("\n\n")
    result_text = quoted.pop().removeprefix("tool (glob):\n")
    assert quoted == [
        "[Messages kept word for word]", "user:\nHi", "assistant:\nHello!",
        "user:\n[Skill 'tidy'] Now.", 'user:\nSay "both".\nThen stop.',
        "assistant:\nglob: glob({})",
    ]
    assert set(result_text) == {"x"} and "x" * 1000 not in held.text
    assert "grep(), read_file()" in done.reason and "8,000 tokens" in done.reason
    assert talk.budget.admits_prompt(talk.now.prefix())
    talk.conversation.close_request()
    talk.conversation.refresh()
    assert talk.now.checkpoint == held


def test_a_request_behind_the_checkpoint_stays_pinned():
    """Baseline regression (R13), in a turn that was folded once: nothing is folded any more."""
    module = part("compaction")
    talk = Talk(1000, 4096)
    asked = ask(talk.conversation, "Read them all.")
    talk.conversation.accept_request()
    talk.batch(900, "ls")
    talk.folds(80)
    talk.batch(60, "glob")
    end = talk.batch(8000) + 1
    talk.answers(600)
    assert talk.automatic().status is module.Status.STOPPED
    held = talk.now.checkpoint
    assert (held.covered, held.pinned) == (end, asked) and "assistant:\nglob: glob({})" in held.text
    assert held.text.count("Read them all.") == 1


def test_a_request_is_passed_over_with_its_batch():
    """Baseline regression (R13): the summary that was not shorter ended between the two."""
    talk = _greeted()
    asked = talk.asks(10, accepted=True)
    end = talk.batch(8000) + 1
    talk.says(10)
    talk.says(10)
    talk.answers(300)
    talk.automatic()
    assert (talk.ends(), talk.now.covered) == ([asked + 1], end)
    note = 'Hello!\n\n[Not summarized, for its length: the request "x'
    assert note in talk.now.checkpoint.summary


def test_a_request_without_an_answer_is_passed_over_alone():
    """Baseline regression (R13): the one after it is the open one, and stays a message."""
    talk = _greeted()
    asked = talk.asks(8000, accepted=True) + 1
    assert ask(talk.conversation, "Then only the first.") == asked
    talk.conversation.accept_request()
    talk.batch(60)
    talk.answers(300)
    talk.automatic()
    assert (talk.ends(), talk.now.covered) == ([2], asked)
    assert talk.now.checkpoint.pinned is None


def test_an_idle_fold_passes_over_each():
    """Baseline regression (R13): it ends at the first greeting. No bound but the messages."""
    module = part("compaction")
    talk = _greeted()
    talk.batch(8000, "grep")
    talk.asks(10, accepted=True)
    talk.says(10)
    end = talk.batch(6000, "read_file") + 1
    talk.answers(300, 900)
    done = talk.manual()
    assert (done.status, talk.now.covered, talk.ends()) == (module.Status.DONE, end, [2, end - 2])
    summary = talk.now.checkpoint.summary
    assert summary.index("Hello!") < summary.index("~8,000") < summary.index("~6,000")


def _only_the_instruction(talk: Talk) -> None:
    talk.says(3040)
    talk.answers(300)


def _cut_by_the_cap_before(talk: Talk) -> None:
    talk.says(1900)
    talk.says(100)
    talk.budget.caps = part("budget").Caps(output=1200)
    talk.answers(cut(Stop.OUTPUT_CAP, completion=1200), 300)


def _no_limit_known(talk: Talk) -> None:
    talk.conversation.retarget(("p", "other"))
    talk.batch(8000)
    talk.answers(refusal(), 300)


def _not_counted(talk: Talk) -> None:
    talk.switches(4096)
    talk.batch(8000)
    talk.answers(lambda chars: part("compaction").Summary("s" * 1200))


def _no_size_between(talk: Talk) -> None:
    """The batch fits by itself, and not with the greeting before it."""
    talk.batch(3090)
    talk.answers(300)


def _what_was_just_asked(talk: Talk) -> None:
    talk.asks(8000)
    talk.answers(300)


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize("build", [
    _only_the_instruction, _cut_by_the_cap_before, _no_limit_known, _not_counted,
    _no_size_between, _what_was_just_asked,
])
def test_nothing_is_passed_over_without_proof(build, way):
    """Preservation (R13): the summary was not shorter, and the figures do not show that one of the
    messages after it is too long for the context by itself."""
    module = part("compaction")
    talk = _greeted()
    talk.conversation.measure(usage(1000, 100), 4000, talk.conversation.revision)
    build(talk)
    before, script = talk.now.view(), len(talk.model.script)
    done = getattr(talk, way)()
    if done is None:  # nothing is over a line that nobody knows, or that no fold helps with
        assert build in (_no_limit_known, _what_was_just_asked)
        return
    assert (done.status, done.folded) == (module.Status.FAILED, 0)
    assert done.reason == "the summary is not shorter than what it would replace"
    assert (talk.now.view(), len(talk.ends())) == (before, script)


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize("held", [0, 60])
def test_no_note_where_what_comes_before_it_takes_the_room(held, way):
    """Baseline regression (R13): the reason names what does not fit, not the greeting."""
    module = part("compaction")
    talk = _greeted(held=held)
    talk.asks(20, accepted=True)
    talk.says(3070 - held)  # fits with the question before it
    talk.batch(8000)
    before = talk.now
    talk.answers(600)
    done = getattr(talk, way)()
    assert (done.status, done.folded, len(talk.ends())) == (module.Status.STOPPED, 0, 1)
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())
    assert "read_file" in done.reason and "8,000 tokens" in done.reason
    assert "no prompt would fit" in done.reason


def test_a_quoted_request_is_not_pinned_by_the_next_note():
    """Baseline regression (R13): two batches in a row do not fit. The first note's summary quotes
    the open request, and the second goes on from it. A summary that a model writes afterwards
    says it anew, so the request is pinned from then on."""
    module = part("compaction")
    talk = _greeted()
    asked = ask(talk.conversation, "Do first and last.")
    talk.conversation.accept_request()
    for tokens, name in ((60, "glob"), (8000, "grep"), (8000, "read_file")):
        end = talk.batch(tokens, name) + 1
    talk.answers(600)
    done = talk.manual()
    held = talk.now.checkpoint
    assert (done.status, held.covered) == (module.Status.DONE, end)
    assert held.text.count("Do first and last.") == 1 and held.text.count("[Not summarized") == 2

    end = talk.batch(900, "ls") + 1
    talk.answers(100)
    assert talk.manual().status is module.Status.DONE
    held = talk.now.checkpoint
    assert (held.covered, held.pinned) == (end, asked)
    assert held.text.count("Do first and last.") == 1


def test_a_pinned_request_stays_pinned_by_two_notes():
    """Preservation: here a model wrote the summary before them, so nothing quotes the request."""
    module = part("compaction")
    talk = Talk(1000, 4096)
    asked = ask(talk.conversation, "Do first and last.")
    talk.conversation.accept_request()
    talk.batch(900, "ls")
    talk.folds(80)
    talk.batch(8000, "grep")
    end = talk.batch(8000, "read_file") + 1
    talk.answers()
    assert talk.manual().status is module.Status.DONE
    held = talk.now.checkpoint
    assert (held.covered, held.pinned) == (end, asked)
    assert held.text.count("Do first and last.") == 1


def _parts(*parts: Any) -> dict[str, Any]:
    return {"role": "user", "content": list(parts)}


@pytest.mark.parametrize("message", [
    pytest.param(_parts({"type": "text", "text": "See"}, {"type": "image_url", "image_url": {"url": "u"}}), id="image"),
    pytest.param(_parts({"type": "text", "text": "See", "citations": ["c"]}), id="more-than-text"),
    pytest.param(_parts({"type": "text", "text": ["See"]}), id="text-is-a-list"),
    pytest.param(_parts("See"), id="no-part"),
    pytest.param({"role": "user", "content": {"text": "See"}}, id="no-list"),
    pytest.param({"role": "user", "content": {}}, id="empty-object"),
    pytest.param({"role": "user", "content": False}, id="false"),
    pytest.param({"role": "user", "content": 0}, id="zero"),
    pytest.param({**user("See"), "images": ["aGk="]}, id="beside-the-content"),
])
@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_nothing_is_dropped_that_cannot_be_quoted(way, message):
    """Baseline regression (R13): what came before the batch is lost, or the fold crashes."""
    module = part("compaction")
    talk = _greeted(held=60)
    talk.conversation.append(message)
    talk.batch(8000)
    before = talk.now
    talk.answers(600)
    done = getattr(talk, way)()
    assert (done.status, done.folded) == (module.Status.STOPPED, 0)
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())
    assert "read_file" in done.reason and "8,000 tokens" in done.reason
    assert "some messages before it cannot be quoted" in done.reason


def _call(**changes: Any) -> dict[str, Any]:
    """The message of ``calls("glob")``, with the call's parts as in ``changes``. None: without."""
    message = calls("glob")
    [call] = message["tool_calls"]
    for name, value in changes.items():
        inside = call if name == "id" else call["function"]
        if value is None:
            del inside[name]
        else:
            inside[name] = value
    return message


MALFORMED = {
    "no-arguments": _call(arguments=None),
    "arguments-parsed": _call(arguments={"file_path": "a.py"}),
    "no-name": _call(name=None),
    "name-is-no-text": _call(name=["glob"]),
    "no-id": _call(id=None),
    "id-is-no-text": _call(id={"n": 1}),
    "no-function": {**_call(), "tool_calls": [{"id": "glob", "type": "function"}]},
    "function-is-text": {**_call(), "tool_calls": [{"id": "glob", "function": "glob"}]},
    "call-is-text": {**_call(), "tool_calls": ["glob"]},
    "calls-are-no-list": {**_call(), "tool_calls": {"id": "glob"}},
}


@pytest.mark.parametrize("message", MALFORMED.values(), ids=MALFORMED)
@pytest.mark.parametrize("where", ["quoted", "too-long", "alone"])
@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_a_call_of_another_shape_stays(way, where, message):
    """Baseline regression (R13): a resumed file holds a call that is not like the ones ayder
    keeps, before the batch that is too long, or it is that batch, behind a greeting or alone.
    The fold ends in a crash. Now everything stays, and the reason says so."""
    module = part("compaction")
    talk = Talk(1000, 4096) if where == "alone" else _greeted(held=60)
    if where == "alone":
        talk.folds(60)
    talk.conversation.append(json.loads(json.dumps(message)))
    if where == "quoted":
        talk.conversation.append(result("glob", "a.py"))
        talk.batch(8000)
    else:
        talk.conversation.append(filled(result("glob", ""), 4 * 8000))
    before = talk.now
    talk.answers(600)
    done = getattr(talk, way)()
    assert (done.status, done.folded) == (module.Status.STOPPED, 0)
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())
    assert talk.now.read() == before.read()
    reason = "some messages before it cannot be quoted" if where == "quoted" else "what they are"
    assert "~8,0" in done.reason and reason in done.reason


def _holds(talk: Talk, where: str, **content: Any) -> None:
    """Messages of 8,000 tokens, one of which has the ``content``: a reply, what calls two tools,
    or the first of the two results."""
    if where == "reply":
        rest = [{"role": "assistant", "reasoning_content": "z" * 32_000, **content}]
    else:
        rest = [calls("glob", "ls"), result("glob", "a.py"), filled(result("ls", ""), 4 * 8000)]
        changed = rest[where == "result"]
        del changed["content"]
        changed.update(content)
    for message in rest:
        talk.conversation.append(message)


@pytest.mark.parametrize("content", [False, {}, 0], ids=["false", "empty-object", "zero"])
@pytest.mark.parametrize("where", ["reply", "calls", "result"])
@pytest.mark.parametrize("greeted", [True, False], ids=["greeted", "alone"])
@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_a_note_does_not_hide_content_of_another_kind(way, greeted, where, content):
    """Baseline regression (R13, J121): the messages that are too long hold what is no content. A
    note takes their place and says nothing of it."""
    module = part("compaction")
    talk = _greeted(held=60) if greeted else Talk(1000, 4096)
    if not greeted:
        talk.folds(60)
    _holds(talk, where, content=content)
    before = talk.now
    talk.answers(600)
    done = getattr(talk, way)()
    assert (done.status, done.folded) == (module.Status.STOPPED, 0)
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())
    assert talk.now.read() == before.read()
    assert "no note can say what they are" in done.reason


@pytest.mark.parametrize("content", [
    pytest.param({}, id="without"),
    pytest.param({"content": None}, id="none"),
    pytest.param({"content": ""}, id="no-text"),
    pytest.param({"content": []}, id="no-parts"),
    pytest.param({"content": [{"type": "text", "text": "See"}]}, id="text-part"),
    pytest.param({"content": [{"type": "image_url", "image_url": {"url": "u"}}]}, id="image"),
])
@pytest.mark.parametrize("where", ["reply", "calls", "result"])
@pytest.mark.parametrize("greeted", [True, False], ids=["greeted", "alone"])
def test_a_note_stands_for_messages_with_and_without_text(greeted, where, content):
    """Preservation (R13, M:206): what a message may hold does not keep it from making way."""
    module = part("compaction")
    talk = _greeted(held=60) if greeted else Talk(1000, 4096)
    if not greeted:
        talk.folds(60)
    _holds(talk, where, **content)
    talk.answers(600)
    done = talk.manual()
    assert (done.status, talk.now.covered) == (module.Status.DONE, len(talk.now.read()))
    said = "a reply" if where == "reply" else "glob(), ls() with what came back"
    assert said in talk.now.checkpoint.text


@pytest.mark.parametrize("content", [
    pytest.param({}, id="without"),
    pytest.param({"content": None}, id="none"),
    pytest.param({"content": []}, id="no-parts"),
    pytest.param({"content": [{"type": "text", "text": "See"}]}, id="text-part"),
    pytest.param({"content": [{"type": "image_url", "image_url": {"url": "u"}}]}, id="image"),
])
@pytest.mark.parametrize("greeted", [True, False], ids=["greeted", "alone"])
@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_a_request_that_is_no_text_is_described(way, greeted, content):
    """Baseline regression (R13, M:206, J123): the batch that is too long has its request with it,
    and the file holds that request without a text. The fold crashes, or the note quotes the
    parts as Python writes them. Now it says what it is and how long."""
    module = part("compaction")
    talk = _greeted(held=60) if greeted else Talk(1000, 4096)
    if not greeted:
        talk.folds(60)
    asked = talk.asks(100)
    talk.conversation.accept_request()
    talk.batch(8000)
    talk.conversation.close_request()
    saved = json.loads(json.dumps(talk.conversation.capture()))
    del saved["messages"][asked]["content"]
    saved["messages"][asked].update(content)
    talk = Talk(1000, 4096, conversation=part("conversation").Conversation.restore(saved))
    before = talk.now
    talk.answers(600)
    done = getattr(talk, way)()
    assert done.status is module.Status["DONE" if way == "manual" else "STOPPED"]
    assert (talk.now.covered, talk.now.read()) == (len(before), before.read())
    text = talk.now.checkpoint.text
    assert "ot summarized, for its length: a request of the user, " in text
    assert " tokens, and read_file() with what came back, " in text
    assert before.checkpoint.summary in text and ("user:\nHi\n\n" in text) == greeted


# ---- no message is too long by itself, and the first ones are shorter than a summary ------------


def _medium(batches: int = 3, tokens: int = 1400, **more: Any) -> Talk:
    """A greeting, and batches that fit one or two at a time. The greeting is messages 0 and 1,
    and each batch has two."""
    talk = _greeted(**more)
    for name in "abcdef"[:batches]:
        talk.batch(tokens, name)
    return talk


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize("held", [0, 60])
def test_a_size_between_is_folded(held, way):
    """Baseline regression (R14): the fold gives up at the greeting. The greeting alone was sent,
    and six batches did not fit, nor three, nor two; one does. Then the rest goes as ever."""
    module = part("compaction")
    talk = _medium(6, 2000, held=held)
    first, raw = talk.now.covered, talk.now.read()
    talk.answers(300, 200, 200, 200, 200, 200, 200)
    done = getattr(talk, way)()
    assert talk.ends() == [first + n for n in (2, 4, 6, 8, 10, 12, 14)]
    assert (done.status, talk.now.covered) == (module.Status.DONE, len(raw))
    assert talk.now.read() == raw and talk.now.compactions == (2 if held else 1)


NOT_SHORTER = "the summary is not shorter than what it would replace"


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize(
    ("second", "third", "reason"),
    [
        pytest.param(cut(Stop.WINDOW), 1500, NOT_SHORTER, id="window"),
        pytest.param(cut(Stop.LENGTH, to=4096), 1500, NOT_SHORTER, id="window-filled"),
        pytest.param(refusal(4000), 1500, NOT_SHORTER, id="refused"),
        pytest.param(cut(Stop.OUTPUT_CAP, completion=32), 1500, "32 out", id="reply-cap"),
        pytest.param(cut(Stop.LENGTH, prompt=False), 1500, "stop: length", id="inconclusive"),
        pytest.param(cut(Stop.WINDOW), lambda chars: part("compaction").Summary(""),
                     "the model wrote no summary", id="no-text"),
    ],
)
def test_a_search_in_vain_leaves_everything(second, third, reason, way):
    """Baseline regression (R14): the greeting with two batches is tried, then with one. Three did
    not fit. That none of it helped proves nothing about a batch, so none gets a note."""
    module = part("compaction")
    talk = _medium()
    before = talk.now
    talk.answers(300, second, third)
    done = getattr(talk, way)()
    assert talk.ends() == [2, 6, 4]
    stopped = way == "manual" and ("out" in reason or "stop" in reason)
    assert done.status is module.Status["STOPPED" if stopped else "FAILED"]
    assert reason in done.reason
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())


@pytest.mark.parametrize("second", [
    pytest.param(cut(Stop.WINDOW), id="window"),
    pytest.param(refusal(4000), id="refused"),
    pytest.param(cut(Stop.OUTPUT_CAP, completion=32), id="reply-cap"),
    pytest.param(1500, id="shorter"),
])
def test_a_search_goes_on_after_a_try(second):
    """Baseline regression (R14): a cut or refused try is followed by a smaller one, and one that
    does save something ends the search."""
    module = part("compaction")
    talk = _medium()
    talk.answers(300, second, 200, 200, 200)
    done = talk.manual()
    tried = [2, 6, 8] if second == 1500 else [2, 6, 4, 6, 8]
    assert talk.ends() == tried and done.status is module.Status.DONE


def test_a_search_by_refusals_alone():
    """Baseline regression (R14): a server that counts nothing and names no limit. What it refused
    is not asked for again."""
    module = part("compaction")
    talk = Talk(1000, counted=False)
    ask(talk.conversation, "Hi")
    talk.conversation.accept_request()
    talk.conversation.append(reply("Hello!"))
    talk.conversation.close_request()
    for name in "abc":
        talk.batch(1400, name)

    def writes(chars: int) -> Any:
        return lambda size: module.Summary("s" * chars)

    talk.answers(refusal(), writes(1200), refusal(), writes(800), writes(800))
    done = talk.manual()
    assert talk.ends() == [8, 2, 6, 4, 8] and done.status is module.Status.DONE


def test_a_search_ends_when_all_of_it_fits():
    """Baseline regression (R14): the window turns out to be larger while the second summary is
    written. What did not fit before does now, so no third one is asked for."""
    module = part("compaction")
    talk = _medium()

    def cut_off(chars: int) -> Any:
        talk.conversation.learn(window(8192))
        return cut(Stop.WINDOW)(chars)

    talk.answers(300, cut_off)
    done = talk.automatic()
    assert (talk.ends(), done.status, done.reason) == ([2, 6], module.Status.FAILED, NOT_SHORTER)


def _denser(chars: int) -> Any:
    """9,000 characters from a server that now counts one token for eight."""
    counted = usage(-(-chars // 8), 2250, request_chars=chars)
    return part("compaction").Summary("s" * 9000, counted)


def _larger(talk: Talk, limit: int = 8192) -> Any:
    """The same text, and the window turns out to be larger."""
    def answered(chars: int) -> Any:
        talk.conversation.learn(window(limit))
        return part("compaction").Summary("s" * 9000, usage(-(-chars // 4), 2250, request_chars=chars))
    return answered


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize(("change", "ends"), [
    ("count", [2, 4, 8, 10, 12, 14]), ("window", [2, 4, 8, 14]),
])
def test_a_try_can_make_room_for_a_longer_one(change, ends, way):
    """Baseline regression (R14, J119): greeting, greeting with one batch, and all is lost. Two
    batches were too many by the figures alone, and by those of the last try they are not."""
    module = part("compaction")
    talk = _medium(6, 2000)
    changed = _denser if change == "count" else _larger(talk)
    talk.answers(300, changed, *[200] * 5)
    done = getattr(talk, way)()
    assert talk.ends() == ends
    assert (done.status, talk.now.covered) == (module.Status.DONE, 14)


@pytest.mark.parametrize("way", ["automatic", "manual"])
def test_what_was_sent_in_vain_stays_the_bound(way):
    """Preservation (R14): four batches are cut off by the reply's cap, and the answer to three
    says that five would fit. Four and more have had their try."""
    module = part("compaction")
    talk = _medium(6, 600)
    talk.answers(1500, cut(Stop.OUTPUT_CAP, completion=32), _larger(talk, 4400))
    done = getattr(talk, way)()
    assert talk.ends() == [6, 10, 8] and "32 out" in done.reason
    assert done.status is module.Status["STOPPED" if way == "manual" else "FAILED"]
    assert talk.now.checkpoint is None


@pytest.mark.parametrize("way", ["automatic", "manual"])
@pytest.mark.parametrize(
    ("first", "figures"),
    [
        pytest.param(cut(Stop.OUTPUT_CAP, completion=32), ["output_cap", "32 out"], id="reply-cap"),
        pytest.param(cut(Stop.LENGTH, prompt=False, completion=40), ["length", "40 out"], id="inconclusive"),
    ],
)
def test_a_cut_before_the_search_is_told(first, figures, way):
    """Baseline regression (R14, J119): the first request is cut off by something else than the
    window, and nothing after it helps. Only the last summary, too long, is told."""
    module = part("compaction")
    talk = _medium(6, 1400)
    before = talk.now
    talk.answers(first, 300, 1500)
    done = getattr(talk, way)()
    assert done.status is module.Status["STOPPED" if way == "manual" else "FAILED"]
    assert all(figure in done.reason for figure in ["cut off", *figures])
    assert (talk.now.checkpoint, talk.now.view()) == (before.checkpoint, before.view())


def test_a_search_can_show_that_a_batch_is_too_long():
    """Baseline regression (R13, R14): the refusal on the way names a smaller window, in which no
    batch fits. The first one then gets its note, with the greeting kept."""
    module = part("compaction")
    talk = _medium()
    talk.answers(300, refusal(2300))
    done = talk.automatic()
    assert (talk.ends(), done.status, talk.now.covered) == ([2, 6], module.Status.STOPPED, 4)
    held = talk.now.checkpoint.summary
    assert "assistant:\nHello!\n\n[Not summarized, for its length: a()" in held


def test_a_refused_prompt_leaves_what_a_search_folded():
    """Baseline regression (R14, R5): the last piece holds the prompt, and goes with it."""
    module = part("compaction")
    talk = _medium(2, 1600)
    asked = talk.asks(20)
    talk.answers(300, 200, 200)
    assert talk.automatic().status is module.Status.DONE
    assert (talk.ends(), talk.now.checkpoint.pinned) == ([2, 4, asked + 1], asked)
    talk.conversation.exclude_request()
    assert (talk.now.covered, talk.now.checkpoint.pinned) == (4, None)


# ---- between two pieces, and before the first --------------------------------------------------


def test_a_fold_that_got_somewhere_is_tried_again():
    """One of three replies is behind the checkpoint when the next summary fails. The view is
    still too long, and a fold did help."""
    module = part("compaction")
    talk = Talk(1000, 4096)
    for _ in range(3):
        talk.says(2000)

    def nothing(chars: int) -> Any:
        return module.Summary("")

    talk.answers(500, nothing)
    done = talk.automatic()
    assert (done.status, done.folded) == (module.Status.FAILED, 1)

    talk.answers(nothing)
    again = talk.automatic()
    assert again and (again.status, again.folded) == (module.Status.FAILED, 0)
    assert talk.automatic() is None  # this one brought nothing


def _too_long() -> Talk:
    talk = Talk(1000, 4096)
    talk.says(8000)
    return talk


def _no_room_for_a_reply() -> Talk:
    talk = Talk(1000, 4096)
    talk.conversation.measure(usage(1000, 600), 4000, talk.conversation.revision)
    talk.says(2700)
    return talk


def _closed_request_in_the_checkpoint() -> Talk:
    talk = Talk(1000, 4096)
    talk.asks(100, accepted=True)
    talk.folds(500)
    talk.conversation.measure(usage(1000, 600), 4000, talk.conversation.revision)
    talk.says(2200)
    return talk


@pytest.mark.parametrize("way", ["automatic", "manual", "supplied"])
@pytest.mark.parametrize(
    "build", [_too_long, _no_room_for_a_reply, _closed_request_in_the_checkpoint]
)
def test_nothing_happens_after_a_cancel(build, way):
    """The user had cancelled before the fold began, whether it would have asked the model,
    written a note itself, or been handed the summary."""
    module = part("compaction")
    talk = build()
    before = talk.now
    talk.folding.stopped = lambda: True
    talk.answers(*[300] * 3)
    done = talk.folding.supply("They talked.") if way == "supplied" else getattr(talk, way)()
    assert done.status is module.Status.INTERRUPTED and talk.folding.seen == [done]
    assert talk.ends() == [] and talk.now == before


@pytest.mark.parametrize("change", ["cancelled", "about-to-be-cleared"])
@pytest.mark.parametrize(
    ("way", "tokens", "sign"),
    [
        pytest.param("supplied", 500, "They talked.", id="supplied"),
        pytest.param("manual", 500, "A summary is about to", id="request"),
        pytest.param("manual", 8000, "Not summarized", id="note"),
        pytest.param("automatic", 8000, "Not summarized", id="note-in-a-turn"),
        pytest.param("supplied", 8000, "They talked." * 1334, id="supplied-too-long"),
        pytest.param("beside", 8000, "Not summarized", id="note-too-long"),
    ],
)
def test_nothing_happens_after_a_cancel_while_rendering(way, tokens, sign, change):
    """What measures a request belongs to the application. The turn is over by the time it
    returns for the first request, note or summary that holds ``sign``."""
    module = part("compaction")
    talk = Talk(1000, 4096)
    if way == "beside":  # a checkpoint that leaves no room for the longest note
        way = "manual"
        talk.says(3500)
        talk.folds(3064)
    talk.says(tokens)
    before = talk.now
    stopped, texts = [], set()
    talk.folding.stopped = lambda: bool(stopped)

    def render(view: Any) -> int:
        if found := [message["content"] for message in view if sign in message["content"]]:
            if not texts:
                stopped.append(True) if change == "cancelled" else talk.conversation.invalidate()
            texts.update(found)
        return body_chars(view)

    talk.budget.render = render
    talk.answers(300)
    done = talk.folding.supply(sign) if way == "supplied" else getattr(talk, way)()
    assert done.status is module.Status.INTERRUPTED and talk.folding.seen == [done]
    assert talk.ends() == [] and len(texts) == 1  # no shorter note is tried either
    assert talk.now.checkpoint == before.checkpoint and talk.now.progress == before.progress


def _supplied(summary: str) -> Any:
    def way(talk: Talk) -> Any:
        return talk.folding.supply(summary)
    return way


def _passes_over(talk: Talk) -> Any:
    talk.conversation.accept_request()
    talk.batch(8000)
    return talk.automatic()


def _searches(talk: Talk) -> Any:
    talk.conversation.accept_request()
    for name in "abc":
        talk.batch(1300, name)
    return talk.automatic()


@pytest.mark.parametrize("how", Ends.HOW)
@pytest.mark.parametrize(
    ("tokens", "way", "answers"),
    [
        pytest.param(500, _supplied("They talked."), [], id="supplied"),
        pytest.param(8000, _supplied("They talked." * 1334), [], id="supplied-too-long"),
        pytest.param(500, Talk.manual, [300], id="manual"),
        pytest.param(8000, Talk.manual, [], id="note"),
        pytest.param(3000, Talk.automatic, [300], id="automatic"),
        pytest.param(3000, Talk.automatic, [3500], id="longer-than-before"),
        pytest.param(10, _passes_over, [300], id="passes-over"),
        pytest.param(10, _searches, [300, 300, 300], id="searches"),
    ],
)
def test_nothing_changes_after_any_measurement_that_ends_the_turn(tokens, way, answers, how):
    """Every one of them, in turn, is the moment the turn ends.

    Preservation: ``supplied-too-long`` in all three ways, and ``automatic`` and
    ``longer-than-before`` when cancelled or about to be cleared. The others are regressions."""

    def run(nth: int) -> Ends:
        talk = Talk(1000, 4096)
        talk.asks(100, accepted=True)
        talk.says(tokens)
        talk.asks(200)
        talk.answers(*answers)
        ends = Ends(talk, how, nth, lambda: list(talk.ends()))
        way(talk)
        return ends

    count = run(0).count
    assert count and [nth for nth in range(1, count + 1) if not run(nth).quiet] == []
