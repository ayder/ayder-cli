"""One fold: a summary request, and the checkpoint that takes the messages' place (step 4).

Environment: local-faked. Layer: unit. Every test: new interface.
"""

from __future__ import annotations

import asyncio
from functools import partial

import pytest

from ayder_cli.context.facts import Stop
from tests.context.kit import (
    Model, answered, ask, body_chars, calibrate, calls, compactor, filled, part, result,
    summary_that, system_of, usage, user, window,
)


def _working(*, system: int = 4000, limit: int = 4096):
    """An accepted request with one batch behind it. At a ``limit`` of 4,096 tokens they fit with
    the instruction for a summary, and not with another reply as long as the last one."""
    part("compaction")
    conversation = part("conversation").Conversation(system_of(system))
    ask(conversation, "sort the books")
    conversation.accept_request()
    conversation.append(calls("read_file", "shell"))
    conversation.append(filled(result("read_file", ""), 5600))
    conversation.append(filled(result("shell", ""), 5600))
    conversation.measure(usage(1000, 300), 4000, conversation.revision)
    conversation.learn(window(limit))
    return conversation


def test_unsplit_snapshot_and_pin():
    conversation = _working()
    before = conversation.snapshot.view()
    model = Model("Half of them are sorted.", "All are sorted.")
    folding = compactor(conversation, model)

    done = asyncio.run(folding.automatic())

    # The request that was about to be sent, and one message more.
    assert model.requests[0][:-1] == before
    assert model.requests[0][-1]["role"] == "user"
    first = conversation.snapshot.view()
    assert first[0] == before[0] and len(first) == 2
    text = first[1]["content"]
    assert first[1]["role"] == "user"
    assert text.count("Half of them are sorted.") == text.count("sort the books") == 1
    assert done.before + 300 > 4096 > done.after == folding.budget.size(first)
    assert folding.seen == [done]
    assert asyncio.run(folding.automatic()) is None  # below the line again

    # Two more requests repeat it unchanged.
    for name in ("next", "last"):
        conversation.append(calls("shell", prefix=name))
        conversation.append(result("shell", "ok", prefix=name))
        view = conversation.snapshot.view()
        assert view[:2] == first
    answered(conversation, "All sorted.")
    assert conversation.snapshot.view()[:len(view)] == view

    # The turn is over: the next fold carries the summary on, and the request no longer.
    asyncio.run(folding.manual())
    second = model.requests[1]
    assert sum("Half of them are sorted." in message["content"] for message in second) == 1
    assert not any("sort the books" in message["content"] for message in second)
    idle = conversation.snapshot.view()
    assert len(idle) == 2 and "All are sorted." in idle[1]["content"]
    assert not any(old in idle[1]["content"] for old in ("Half of them", "sort the books"))


def test_nothing_to_fold():
    """An empty tail, or the open request alone, which has to stay as it is."""
    part("compaction")
    conversation = part("conversation").Conversation(system_of(400))
    folding = compactor(conversation, Model())
    status = part("compaction").Status
    assert asyncio.run(folding.manual()).status is status.NOTHING

    ask(conversation, "x" * 20_000)
    calibrate(conversation)
    conversation.learn(window(5500))
    conversation.measure(usage(1000, 5000), 4000, conversation.revision)  # over by the forecast
    assert asyncio.run(folding.automatic()) is None
    assert asyncio.run(folding.manual()).status is status.NOTHING


@pytest.mark.parametrize("earlier", [False, True], ids=["first", "with-a-checkpoint"])
@pytest.mark.parametrize("wrong", ["no text", "equal", "longer"])
def test_reject_empty_or_larger(wrong, earlier):
    module = part("compaction")
    conversation = _working(limit=100_000)
    if earlier:
        conversation.install(conversation.snapshot.folded(4, "They are half sorted.").checkpoint)
        conversation.append(filled(calls("shell", prefix="2"), 8000))
        conversation.append(filled(result("shell", "", prefix="2"), 8000))
    held, end = conversation.snapshot, len(conversation.snapshot)
    old = body_chars(held.view())
    longest = summary_that(conversation, end, lambda new: body_chars(new.view()) < old)
    text = {"no text": " \n", "longer": longest + "ss"}.get(wrong, longest + "s")

    counted = usage(700, 90, request_chars=2800)
    model = Model(module.Summary(text, counted), module.Summary(longest, counted))
    folding = compactor(conversation, model)
    failed = asyncio.run(folding.manual())
    assert failed.status is module.Status.FAILED and failed.reason
    assert conversation.snapshot.view() == held.view()
    assert conversation.snapshot.checkpoint == held.checkpoint
    # The server counted a real request, whatever became of its reply. How long the model's
    # replies are is known from those to the user, until a fold: a summary is none.
    assert folding.budget.tokens(2800) == 700
    assert folding.budget.room == (0 if earlier else 300)

    assert asyncio.run(folding.manual()).status is module.Status.DONE  # one letter less
    assert conversation.snapshot.checkpoint.summary_usage == counted
    assert folding.budget.room == 0


def test_a_server_that_counts_nothing():
    module = part("compaction")
    conversation = part("conversation").Conversation("system")
    ask(conversation, "a" * 4000)
    answered(conversation, "b" * 4000)
    folding = compactor(conversation, Model("They talked."))
    assert asyncio.run(folding.automatic()) is None
    done = asyncio.run(folding.manual())
    assert (done.status, done.before, done.after) == (module.Status.DONE, None, None)
    assert "— → —" in done.line


@pytest.mark.parametrize("cut", ["LENGTH", "OUTPUT_CAP"])
def test_a_summary_that_was_cut_is_not_installed(cut):
    module = part("compaction")
    conversation = part("conversation").Conversation("system")
    ask(conversation, "a" * 4000)
    held = conversation.snapshot.view()
    conversation.close_request()  # one unit: there is nothing smaller to try
    partial = module.Summary("They are", usage(10, 5, stop=Stop[cut]))
    done = asyncio.run(compactor(conversation, Model(partial)).manual())
    assert done.status not in (module.Status.DONE, module.Status.NOTHING)
    assert conversation.snapshot.view() == held


@pytest.mark.parametrize("keep", [0, 1])
def test_supplied_exchange_boundary(keep):
    module = part("compaction")
    conversation = part("conversation").Conversation(system_of(400))
    ask(conversation, "first")
    answered(conversation, "done")
    ask(conversation, "far too long")
    conversation.exclude_request()
    ask(conversation, "second")
    conversation.accept_request()
    conversation.append(calls("read_file", "context"))
    conversation.append(result("read_file", "text"))
    conversation.append(result("context", "cleared"))
    calibrate(conversation)
    conversation.learn(window(4096))
    folding = compactor(conversation, Model())

    # A summary the model hands over may be longer than what it replaces, not than the context.
    held = conversation.snapshot
    assert folding.supply("s" * 17_000, keep).status is module.Status.FAILED
    assert conversation.snapshot == held

    done = folding.supply("s" * 2000, keep)
    assert done.status is module.Status.DONE and len(folding.seen) == 2
    _, checkpoint, *kept = conversation.snapshot.view()
    assert checkpoint["content"].count("second") == (0 if keep else 1)
    assert kept == ([] if not keep else [
        user("second"), calls("read_file", "context"),
        result("read_file", "text"), result("context", "cleared"),
    ])
    assert conversation.snapshot.checkpoint.summary_usage is None
    assert [index for index, _ in conversation.snapshot.read(2)] == [2, 3, 4, 5, 6]


first = partial(asyncio.wait, return_when=asyncio.FIRST_COMPLETED)


def _held(conversation, summary, meanwhile):
    """Hold the summary request, do ``meanwhile`` to the conversation, then let it answer."""
    async def scenario():
        asked, answer = asyncio.Event(), asyncio.Event()

        async def item():
            asked.set()
            await answer.wait()
            return summary

        stopped = []
        folding = compactor(conversation, Model(lambda view: item()), stopped=lambda: bool(stopped))
        task = asyncio.create_task(folding.manual())
        await first({task, asyncio.create_task(asked.wait())})
        meanwhile(stopped)
        answer.set()
        return folding, await task

    return asyncio.run(scenario())


@pytest.mark.parametrize("change", ["cleared", "about to be cleared", "another model", "cancelled"])
def test_late_summary_discarded(change):
    module = part("compaction")
    conversation = _working()
    before = conversation.snapshot

    def meanwhile(stopped):
        if change == "cleared":
            conversation.clear("anew")
            ask(conversation, "hello")
        elif change == "about to be cleared":
            assert hasattr(conversation, "invalidate"), "nothing tells a late reply it is late"
            sent = conversation.revision
            assert conversation.invalidate() == conversation.revision > sent
            assert conversation.snapshot == before  # a snapshot of it can still be saved
        elif change == "another model":
            conversation.retarget(("other", "m"))
        else:
            stopped.append(True)
        meanwhile.left = conversation.snapshot

    late = module.Summary("Late.", usage(50, 5, request_chars=4000))
    _, done = _held(conversation, late, meanwhile)
    assert done.status is module.Status.INTERRUPTED
    assert conversation.snapshot == meanwhile.left


@pytest.mark.parametrize("case", ["fits", "fitted the old one", "shorter by one letter"])
def test_a_new_system_prompt_during_the_summary(case):
    """``/addir`` gives the conversation another system prompt while the request is out. What
    comes back is judged beside the new one, the old view as well as the new."""
    module = part("compaction")
    conversation = _working(limit=4096 if "fit" in case else 100_000)
    end, old = len(conversation.snapshot), body_chars(conversation.snapshot.view())
    longer = conversation.snapshot.system + "d" * 1600
    if "fit" in case:
        added = 1600 if case == "fits" else 0
        summary = summary_that(
            conversation, end,
            lambda new: body_chars([*new.view(), user("x")]) + added < 4 * 4096,
        )
    else:
        summary = summary_that(conversation, end, lambda new: body_chars(new.view()) < old)
    fits = case != "fitted the old one"
    counted = usage(1000, 9, request_chars=4000)
    folding, done = _held(
        conversation, module.Summary(summary, counted), lambda _: conversation.set_system(longer)
    )
    assert done.status is (module.Status.DONE if fits else module.Status.FAILED)
    view = conversation.snapshot.view()
    assert view[0]["content"] == longer
    assert (len(view) == 2) is fits
    assert done.after == folding.budget.size(view)


def test_a_cancelled_task_leaves_the_conversation():
    module = part("compaction")
    conversation = _working()
    held = conversation.snapshot

    async def scenario():
        asked = asyncio.Event()

        async def never():
            asked.set()
            await asyncio.Event().wait()

        folding = compactor(conversation, Model(lambda view: never()))
        task = asyncio.create_task(folding.automatic())
        await first({task, asyncio.create_task(asked.wait())})
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return folding

    folding = asyncio.run(scenario())
    assert conversation.snapshot.view() == held.view()
    assert [done.status for done in folding.seen] == [module.Status.INTERRUPTED]


def test_a_provider_failure_is_raised():
    module = part("compaction")
    conversation = _working()
    held = conversation.snapshot
    folding = compactor(conversation, Model(ConnectionError("gone")))
    with pytest.raises(ConnectionError):
        asyncio.run(folding.automatic())
    assert conversation.snapshot.view() == held.view()
    assert [done.status for done in folding.seen] == [module.Status.INTERRUPTED]
