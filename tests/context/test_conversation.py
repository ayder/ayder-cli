"""The conversation: raw messages that never move, and the view derived from them (step 1).

Environment: local-faked. Layer: unit. Every test: new interface.
"""

from __future__ import annotations

import json

import pytest

from ayder_cli.core.skills import read_skill_info, render_skill_block
from tests.context.kit import answered, ask, calls, part, reply, result, user


def _block(folder, name: str, body: str) -> str:
    """The load block ayder renders from a real skill file."""
    skill = folder / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(f"---\ndescription: d\n---\n{body}", encoding="utf-8")
    block = render_skill_block(read_skill_info(skill, "project"))
    assert isinstance(block, str)
    return block


def _load(conversation, module, name: str, block: str, *, command: str = "") -> int:
    """``/skill <name> [command]``: the block and the command in one user message."""
    text = f"{block}\n\n{command}" if command else block
    return conversation.append(
        user(text),
        request=(len(text) - len(command), len(text)) if command else None,
        load=module.SkillText(name, 0, len(block)),
    )


def _saved(conversation, module):
    """The conversation as a session file gives it back."""
    return module.Conversation.restore(json.loads(json.dumps(conversation.capture())))


def test_raw_tail_survives_holes(tmp_path):
    module = part("conversation")
    conversation = module.Conversation("system")
    ask(conversation, "first task")
    answered(conversation, "done")
    conversation.install(conversation.snapshot.folded(2, "They did the first task.").checkpoint)

    refused = ask(conversation, "far too long")
    conversation.exclude_request()
    nudge = conversation.append(user("[system] an agent finished"))
    batch = conversation.append(calls("skill", "read_file"))
    block = _block(tmp_path, "tidy", "Keep it tidy.")
    load = conversation.append(
        result("skill", block), load=module.SkillText("tidy", 0, len(block))
    )
    sibling = conversation.append(result("read_file", "text of the file"))
    task = ask(conversation, "second task")

    tail = [
        user("[system] an agent finished"),
        calls("skill", "read_file"),
        result("skill", block),
        result("read_file", "text of the file"),
        user("second task"),
    ]
    assert [refused, nudge, batch, load, sibling, task] == [2, 3, 4, 5, 6, 7]
    snapshot = conversation.snapshot
    assert snapshot.view()[0] == {"role": "system", "content": "system"}
    assert snapshot.view()[2:] == tail
    assert [(skill.name, skill.index) for skill in snapshot.skills()] == [("tidy", load)]
    assert [(unit.start, unit.end) for unit in snapshot.units()] == [(3, 4), (4, 7), (7, 8)]

    # Nothing handed out reaches back into the conversation, and an append moves nothing.
    snapshot.view()[3]["tool_calls"].clear()
    handed_in = reply("on it")
    conversation.accept_request()
    conversation.append(handed_in)
    handed_in["content"] = "changed by its maker"
    assert conversation.snapshot.view()[2:] == [*tail, reply("on it")]
    assert snapshot.view()[2:] == tail
    raw = conversation.snapshot.read(refused)
    assert [index for index, _ in raw] == [2, 3, 4, 5, 6, 7, 8]
    assert [message for _, message in raw] == [user("far too long"), *tail, reply("on it")]


def test_pending_batch_is_no_unit():
    """A batch counts once every call has its result: before that nothing may fold it."""
    module = part("conversation")
    conversation = module.Conversation("system")
    ask(conversation, "look")
    conversation.append(calls("a", "b"))
    conversation.append(result("a", "1"))
    assert [tuple(unit) for unit in conversation.snapshot.units()] == [(0, 1)]
    conversation.append(result("b", "2"))
    assert [tuple(unit) for unit in conversation.snapshot.units()] == [(0, 1), (1, 4)]


def test_a_batch_stays_whole_around_another_message():
    """A notice came between the results. A summary up to it would leave a call unanswered."""
    conversation = part("conversation").Conversation("system")
    conversation.append(calls("a", "b"))
    conversation.append(result("a", "1"))
    conversation.append(user("[A notice]"))
    assert conversation.snapshot.units() == []
    conversation.append(result("b", "2"))
    conversation.append(reply("Done."))
    assert [tuple(unit) for unit in conversation.snapshot.units()] == [(0, 4), (4, 5)]


def test_a_result_without_its_call_is_no_unit():
    """A session file that was changed by hand: such a result goes with the message beside it."""
    module = part("conversation")
    conversation = module.Conversation("system")
    for message in (result("lost", "0"), calls("a"), result("a", "1"), result("a", "again")):
        conversation.append(message)
    restored = module.Conversation.restore(json.loads(json.dumps(conversation.capture())))
    assert [tuple(unit) for unit in restored.snapshot.units()] == [(0, 4)]
    alone = module.Conversation("system")
    alone.append(result("lost", "0"))
    assert alone.snapshot.units() == []


@pytest.mark.parametrize("resumed", [False, True], ids=["live", "resumed"])
def test_fused_request_projections(tmp_path, resumed):
    module = part("conversation")
    conversation = module.Conversation("system")
    tidy, big, huge = (_block(tmp_path, name, f"The {name} way.") for name in ("tidy", "big", "huge"))

    ask(conversation, "never mind")
    conversation.abandon_request()  # Esc
    _load(conversation, module, "tidy", tidy, command="clean the shelf")
    conversation.abandon_request()  # Esc again: the command goes, the skill stays
    kept = _load(conversation, module, "big", big, command="sort the books")
    answered(conversation, "sorted")
    conversation.deactivate([kept])
    _load(conversation, module, "huge", huge, command="paint it")
    conversation.exclude_request()  # refused for its length: both parts go

    if resumed:
        conversation = _saved(conversation, module)
    snapshot = conversation.snapshot
    assert snapshot.view()[-3:] == [user(tidy), user("sort the books"), reply("sorted")]
    assert user("never mind") not in snapshot.view()
    assert [skill.name for skill in snapshot.skills()] == ["tidy"]
    assert snapshot.latest is None
    assert [message["content"] for _, message in snapshot.read()] == [
        "never mind", f"{tidy}\n\nclean the shelf", f"{big}\n\nsort the books", "sorted",
        f"{huge}\n\npaint it",
    ]


@pytest.mark.parametrize("state, left", [
    ("closed", "[Skill 'tidy']\n\nSay \"tidy\"."),
    ("taken back", "[Skill 'tidy']"),
    ("does not fit", 'Say "tidy".'),
    ("refused", None),
    ("unloaded", None),
])
def test_a_quoted_message_leaves_out_an_active_skill(tmp_path, state, left):
    module = part("conversation")
    conversation = module.Conversation("sys", ("p", "m"))
    block = _block(tmp_path, "tidy", 'Say "tidy". Then tidy up.')
    index = _load(conversation, module, "tidy", block, command='Say "tidy".')
    whole = conversation.snapshot.view()[1:]
    match state:
        case "taken back":
            conversation.abandon_request()
        case "does not fit":
            conversation.deactivate([index])
        case "refused":
            conversation.exclude_request()
        case "closed" | "unloaded":
            answered(conversation, "Fine.")
            conversation.unload(["tidy"] if state == "unloaded" else [])
    now = conversation.snapshot

    quoted = now.quoted(index + 1)
    assert quoted == ([] if state == "refused" else whole if left is None else [user(left)])
    # The checkpoint that holds the quotes has the skill's text once.
    text = now.folded(index + 1, str(quoted)).checkpoint.text
    assert text.count("Then tidy up.") == (state not in ("does not fit", "refused"))


def test_checkpoint_uses_loaded_text(tmp_path):
    module = part("conversation")
    conversation = module.Conversation("system")
    tidy, plain = _block(tmp_path, "tidy", "Old text."), _block(tmp_path, "plain", "Plain text.")
    _load(conversation, module, "tidy", tidy)
    _load(conversation, module, "plain", plain)
    ask(conversation, "sort the books")
    conversation.accept_request()
    _block(tmp_path, "tidy", "New text.")  # its file changes on disk

    conversation.install(conversation.snapshot.folded(3, "Nothing yet.").checkpoint)
    frozen = conversation.snapshot.view()
    assert len(frozen) == 2
    for text in ("Nothing yet.", tidy, plain, "sort the books"):
        assert frozen[1]["content"].count(text) == 1

    # The unload counts although the tool's answer about it was withheld.
    conversation.append(calls("skill"))
    conversation.append(result("skill", "withheld"), unloads=["tidy"])
    rebuilt = conversation.snapshot.view()
    assert tidy not in rebuilt[1]["content"]
    for text in ("Nothing yet.", plain, "sort the books"):
        assert rebuilt[1]["content"].count(text) == 1

    # The turn ends, and the request it pinned stays where the server has it cached.
    answered(conversation, "sorted")
    ask(conversation, "and now the shelf")
    assert conversation.snapshot.view()[:4] == rebuilt
    assert conversation.snapshot.view()[4:] == [reply("sorted"), user("and now the shelf")]

    # The next fold starts without it.
    conversation.refresh()
    assert "sort the books" not in conversation.snapshot.view()[1]["content"]
    assert plain in conversation.snapshot.view()[1]["content"]
