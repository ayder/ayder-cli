"""A batch's results share what is left of the context, in the order of the calls (step 3).

Environment: local-faked. Layer: unit. Every test: new interface.

Sizes are real request bodies at four characters a token, see ``kit``.
"""

from __future__ import annotations

import json

import pytest

from ayder_cli.context.facts import Limits
from tests.context.kit import (
    answered, ask, body_chars, calibrate, calls, filled, part, result, system_of, usage, user,
)

COLD = "cut by the old rules"


def _window(tokens: int) -> Limits:
    return Limits(tokens, None, None, {"window": "model list"})


def _turn(*names: str, checkpoint: int = 0, space: int | None = None, measured: bool = True):
    """An 8,192-token window during a turn that called ``names``: 2,000 tokens are fixed, 200
    are the calls and 500 the room for a reply, which leaves 5,492, or ``space``."""
    budget, module = part("budget"), part("conversation")
    fixed = 2000 if space is None else 8192 - 700 - space
    conversation = module.Conversation(system_of(4 * (fixed - 100)))
    if checkpoint:
        ask(conversation, "earlier")
        answered(conversation, "done")
        bare = body_chars(conversation.snapshot.folded(2, "").view())
        summary = "s" * (4 * checkpoint - (bare - body_chars(conversation.snapshot.view()[:1])))
        conversation.install(conversation.snapshot.folded(2, summary).checkpoint)
    ask(conversation, filled(user(""), 400)["content"])
    conversation.accept_request()
    if measured:
        conversation.measure(usage(1000, 500), 4000, conversation.revision)
    conversation.append(filled(calls(*names), 800))
    conversation.learn(_window(8192))
    return conversation, budget.Budget(conversation, body_chars)


def _settle(budget, *results):
    settlement = part("settlement")
    return settlement.settle(budget, results, lambda done: done.content if done.load else COLD)


def _done(name, chars, *, skill=False, outcome="RAN", unloads=()):
    """The outcome of a call whose tool message takes ``chars`` of the request body."""
    settlement, module = part("settlement"), part("conversation")
    text = filled(result(name, ""), chars)["content"]
    return settlement.ToolResult(
        name, name, text, settlement.Outcome[outcome],
        load=module.SkillText(name, 0, len(text)) if skill else None, unloads=unloads,
    )


def _answers(conversation) -> dict[str, str]:
    """What the model reads for each call. Every call has one answer, in the batch's order."""
    view = conversation.snapshot.view()
    start = max(i for i, message in enumerate(view) if message.get("tool_calls"))
    ids = [message["tool_call_id"] for message in view[start + 1:]]
    assert ids == [call["id"] for call in view[start]["tool_calls"]]
    return {message["tool_call_id"]: message["content"] for message in view[start + 1:]}


def _active(conversation) -> list[str]:
    return [skill.name for skill in conversation.snapshot.skills()]


@pytest.mark.parametrize("skill", [False, True], ids=["results", "loads"])
def test_siblings_consume_space_once(skill):
    part("settlement")
    conversation, budget = _turn("a", "b", "c")
    first, second = _done("a", 16_000, skill=skill), _done("b", 16_000, skill=skill)
    # 1,492 tokens are left after the first: too little for the second, whose notice counts too.
    exact = conversation.snapshot.view()
    settled = _settle(budget, first, second, _done("c", 80))

    answers = _answers(conversation)
    assert answers["a"] == first.content and COLD not in answers.values()
    assert "1,492 of 8,192 tokens" in answers["b"]
    assert ("not loaded" in answers["b"]) is skill and ("This call ran" in answers["b"]) is not skill
    assert _active(conversation) == (["a"] if skill else [])
    assert [item.withheld for item in settled] == [False, True, False]
    assert [item.loaded for item in settled] == [skill and "a" or None, None, None]
    spent = body_chars(conversation.snapshot.view()) - body_chars(exact)
    assert spent == 16_000 + 80 + body_chars([user(""), result("b", answers["b"])]) - body_chars(
        [user("")]
    )


def test_one_result_against_the_whole_space():
    part("settlement")
    conversation, budget = _turn("a")
    whole = _done("a", 5492 * 4)
    assert not _settle(budget, whole)[0].withheld  # it fits to the last character

    conversation, budget = _turn("a")
    assert _settle(budget, _done("a", 5492 * 4 + 1))[0].withheld

    conversation, budget = _turn("a")
    long = part("settlement").ToolResult("a", "a", "x" * 30_000, whole.outcome)
    _settle(budget, long)
    notice = _answers(conversation)["a"]
    for figure in ("30,000 characters", "~7,500 tokens", "5,492 of 8,192 tokens"):
        assert figure in notice

    # A checkpoint of 3,000 tokens leaves 2,492: what fits beside the skills alone does not fit.
    conversation, budget = _turn("a", checkpoint=3000)
    _settle(budget, _done("a", 16_000, skill=True))
    assert "2,492 of 8,192 tokens" in _answers(conversation)["a"]
    assert _active(conversation) == []


def test_a_spent_space_stays_spent():
    """What a notice takes counts, and nothing after it slips in because it is short."""
    part("settlement")
    conversation, budget = _turn("a", "b", "c", space=30)
    settled = _settle(budget, _done("a", 4000), _done("b", 4000), _done("c", 80))
    assert [item.withheld for item in settled] == [True, True, True]
    assert "30 of 8,192" in settled[0].content
    assert " 0 of 8,192" in settled[2].content


def test_truth_under_one_token():
    settlement = part("settlement")
    said = {
        "RAN": "This call ran", "DENIED": "denied", "INVALID": "not valid",
        "SKIPPED": "skipped", "UNKNOWN": "interrupted",
    }
    assert set(settlement.Outcome.__members__) == set(said)
    conversation, budget = _turn(*said, space=1)
    settled = _settle(budget, *(_done(name, 2000, outcome=name) for name in said))

    assert all(item.withheld for item in settled)
    answers = _answers(conversation)
    for name, words in said.items():
        assert words in answers[name]
        assert ("This call ran" in answers[name]) is (name == "RAN")
        assert ("did not run" in answers[name]) is (name in ("DENIED", "INVALID", "SKIPPED"))


def test_an_unload_counts_without_its_answer():
    part("settlement")
    conversation, budget = _turn("a", "b", space=1100)
    _settle(budget, _done("a", 4000, skill=True), _done("b", 4000, unloads=["a"]))
    assert "This call ran" in _answers(conversation)["b"]
    assert _active(conversation) == []


@pytest.mark.parametrize("missing", ["limit", "count", "space"])
def test_cold_rules_without_figures_or_space(missing):
    """Nothing to calculate with, or no space to begin with: the old rules cut the results."""
    part("settlement")
    conversation, budget = _turn("a", "s", measured=missing != "count")
    if missing == "limit":
        conversation.retarget(("other", "m"))
    elif missing == "space":
        budget.caps = part("budget").Caps(output=7000)
    load = _done("s", 400, skill=True)
    settled = _settle(budget, _done("a", 400_000), load)
    assert _answers(conversation) == {"a": COLD, "s": load.content}
    assert [item.withheld for item in settled] == [False, False]
    assert settled[1].loaded == "s"


@pytest.mark.parametrize(
    ("checkpoint", "skill_chars", "fits"),
    [
        pytest.param(3000, 16_000, False, id="far-over"),  # 1,900 + 3,000 + 4,000 > 8,192
        pytest.param(0, 4 * 6292, False, id="equal"),  # 1,900 + 6,292 == 8,192
        pytest.param(0, 25_167, False, id="no-prompt-beside-it"),  # 8,191.75
        pytest.param(0, 4 * 6292 - 30, False, id="equal-with-a-prompt"),  # the shortest takes 7.5
        pytest.param(0, 4 * 6292 - 31, True, id="fits"),
    ],
)
def test_persistent_load_strict_fit(checkpoint, skill_chars, fits):
    """A skill stays: it has to leave space for a prompt in every request to come, whatever the
    reply cap forecasts."""
    settlement, module = part("settlement"), part("conversation")
    budget_module = part("budget")
    text = filled(user(""), skill_chars)["content"]

    def conversation_with_checkpoint():
        conversation = module.Conversation(system_of(4 * 1900))
        if checkpoint:
            ask(conversation, "earlier")
            answered(conversation, "done")
            bare = body_chars(conversation.snapshot.folded(2, "").view()) - 4 * 1900
            summary = "s" * (4 * checkpoint - bare)
            conversation.install(conversation.snapshot.folded(2, summary).checkpoint)
        return conversation

    # Known limits: the load is refused before anything is activated.
    conversation = conversation_with_checkpoint()
    calibrate(conversation)
    conversation.learn(_window(8192))
    budget = budget_module.Budget(conversation, body_chars, budget_module.Caps(output=3100))
    refusal = settlement.load_refusal(budget, "big", text)
    assert (refusal is None) is fits
    if refusal:
        assert "'big'" in refusal and "of 8,192 tokens" in refusal

    # Limits that arrive late: the skill of a batch, beside a sibling, resumed from a file.
    conversation = conversation_with_checkpoint()
    conversation.append(calls("big", "sibling"))
    conversation.append(result("big", text), load=module.SkillText("big", 0, len(text)))
    conversation.append(result("sibling", "ok"))
    calibrate(conversation)
    conversation = module.Conversation.restore(
        json.loads(json.dumps(conversation.capture())), conversation.snapshot.system
    )
    budget = budget_module.Budget(conversation, body_chars)
    assert settlement.drop_unfitting(budget) == []
    conversation.learn(_window(8192))
    assert [skill.name for skill in settlement.drop_unfitting(budget)] == ([] if fits else ["big"])
    answers = _answers(conversation)
    assert answers["sibling"] == "ok"
    assert (answers["big"] == text) is fits
    if not fits:
        ask(conversation, "short")
        assert budget.size(conversation.snapshot.view()) < 8192


@pytest.mark.parametrize(
    ("system", "dropped"),
    [
        pytest.param(1000, [], id="all-fit"),
        pytest.param(3000, ["new"], id="the-newest-is-enough"),
        pytest.param(6000, ["new", "old"], id="both"),
        pytest.param(8190, [], id="no-skill-would-help"),
    ],
)
def test_late_limits_drop_only_what_helps(system, dropped):
    settlement, module, budget_module = part("settlement"), part("conversation"), part("budget")
    conversation = module.Conversation(system_of(4 * system))
    for name in ("old", "new"):
        text = filled(user(name), 12_000)["content"]
        conversation.append(user(text), load=module.SkillText(name, 0, len(text)))
    calibrate(conversation)
    conversation.learn(_window(8192))
    # The pending request brings a skill of its own, which is not in the way of what is there.
    conversation.append(
        user("pending\n\ngo"), request=(9, 11), load=module.SkillText("pending", 0, 7)
    )
    budget = budget_module.Budget(conversation, body_chars)
    assert [skill.name for skill in settlement.drop_unfitting(budget)] == dropped
    left = [name for name in ("old", "new", "pending") if name not in dropped]
    assert _active(conversation) == left
