"""The line a request may not cross, from what the server counted and named (step 2).

Environment: local-faked. Layer: unit. Every test: new interface.
"""

from __future__ import annotations

import json

import pytest

from ayder_cli.context.facts import UNKNOWN_LIMITS, ContextOverflow, Limits
from tests.context.kit import (
    ask, body_chars, calls, calibrate, filled, part, reply, result, system_of, usage, user,
)

LOADED = {"window": "loaded by the server"}
REPORTED = {"window": "model list"}


def _reported(window=None, max_input=None, source=REPORTED):
    return Limits(window, max_input, None, source)


@pytest.mark.parametrize(
    ("appended", "output_cap", "expected"),
    [
        pytest.param(8000, None, "ROOM", id="reply-seen-so-far"),  # 32,000 + 1,200 > 32,768
        pytest.param(4000, None, None, id="still-room"),
        pytest.param(6272, None, None, id="equal"),  # 31,568 + 1,200 == 32,768
        pytest.param(6276, None, "ROOM", id="one-token-more"),
        pytest.param(4000, 4096, "ROOM", id="room-set-by-the-user"),  # 31,000 + 4,096
        pytest.param(11072, None, "ROOM", id="equal-without-room"),  # 32,768 fits by itself
        pytest.param(11073, None, "HARD", id="over-by-itself"),
    ],
)
def test_line_from_wire_delta(appended, output_cap, expected):
    budget = part("budget")
    conversation = part("conversation").Conversation(system_of(4000))
    ask(conversation, "go")
    conversation.append(calls("read_file"))
    head = body_chars(conversation.snapshot.view())
    conversation.append(filled(result("read_file", ""), 120_000 - head))
    assert body_chars(conversation.snapshot.view()) == 120_000

    line = budget.Budget(conversation, body_chars, budget.Caps(output=output_cap))
    conversation.learn(_reported(32_768))
    assert line.trigger() is None  # nothing measured, no line
    conversation.accept_request()
    conversation.measure(usage(30_000, 1200, request_chars=120_000), 7, conversation.revision)
    conversation.append(filled(reply(""), appended))

    assert line.size(conversation.snapshot.view()) == (120_000 + appended) / 4
    assert line.trigger() is (expected and budget.Trigger[expected])


@pytest.mark.parametrize(
    ("fixed", "limits", "output_cap", "expected"),
    [
        # What no fold can remove reaches the window: the server decides.
        pytest.param(4096, _reported(4096), None, None, id="fixed-fills-the-window"),
        pytest.param(4095, _reported(4096), None, "HARD", id="fixed-below-the-window"),
        pytest.param(4096, _reported(None, 4096), None, "HARD", id="fixed-equals-max-input"),
        pytest.param(4097, _reported(None, 4096), None, None, id="fixed-over-max-input"),
        # A reply cap that never fits switches the forecast off, and nothing else.
        pytest.param(1000, _reported(9000), 8000, "ROOM", id="cap-fits-beside-fixed"),
        pytest.param(1000, _reported(9000), 8001, None, id="cap-never-fits"),
        pytest.param(1000, _reported(4096), 8001, "HARD", id="cap-never-fits-but-over"),
    ],
)
def test_fixed_part_vetoes(fixed, limits, output_cap, expected):
    budget = part("budget")
    conversation = part("conversation").Conversation(system_of(4 * (fixed - 100)))
    asked = filled(user(""), 400)["content"]
    ask(conversation, asked)
    conversation.accept_request()
    conversation.append(filled(calls("read_file"), 400))
    conversation.append(filled(result("read_file", ""), 20_000))
    calibrate(conversation)
    conversation.learn(limits)

    line = budget.Budget(conversation, body_chars, budget.Caps(output=output_cap))
    assert line.trigger() is (expected and budget.Trigger[expected])

    # The user hears once per profile that the cap leaves no room.
    warnings = [line.cap_warning(), line.cap_warning()]
    never_fits = output_cap == 8001
    assert [bool(text) for text in warnings] == [never_fits, False]
    conversation.retarget(("other", "m"))
    conversation.learn(limits)
    assert bool(line.cap_warning()) is never_fits


def test_server_precedence_and_unknowns():
    budget = part("budget")
    conversation = part("conversation").Conversation("system")
    line = budget.Budget(conversation, body_chars)
    ask(conversation, "x" * 40_000)
    conversation.accept_request()
    conversation.append(reply("y" * 8_000_000))

    # No count or no figure: no line, however long the conversation is.
    conversation.learn(_reported(1000))
    assert line.trigger() is None
    for nothing in (usage(0, 0, request_chars=100), usage(5, request_chars=0), usage(None, 7)):
        conversation.measure(nothing, 100, conversation.revision)
        assert line.size([]) is None
    for prompt, chars in ((-1, 4000), (3, -2), (-3, -2), (True, 4000), (5, True)):
        conversation.measure(usage(prompt, -7, request_chars=chars), 100, conversation.revision)
        refusal = ContextOverflow("too long", request=prompt, request_chars=chars)
        conversation.refused(refusal, conversation.revision)
        assert line.size([]) is None and line.room == 7
        saved = conversation.capture()
        saved["measurement"] = {
            "prompt_tokens": prompt, "request_chars": chars, "target": None, "estimated": False
        }
        assert part("conversation").Conversation.restore(saved).snapshot.measured is None
    conversation.learn(UNKNOWN_LIMITS)
    # A driver from before the facts omits the characters: those counted before sending stand in.
    calibrate(conversation, chars=8000, tokens=1000)
    assert line.tokens(8) == 1

    def seen():
        return line.window, line.window_source, line.ceiling

    fresh = part("conversation").Conversation("system")
    line = budget.Budget(fresh, body_chars)
    calibrate(fresh)
    assert seen() == (None, None, None) and line.trigger() is None
    fresh.learn(_reported(None, 700))
    assert seen() == (None, None, 700)
    fresh.learn(_reported(1_048_576))
    assert seen() == (1_048_576, "model list", 700)

    line.caps = budget.Caps(context=2_000_000)
    assert line.window == 1_048_576
    line.caps = budget.Caps(context=16_384)
    assert seen() == (16_384, "max_context_tokens", 700)
    fresh.learn(_reported(32_768, source=LOADED))
    assert seen() == (16_384, "max_context_tokens", 700)
    line.caps = budget.Caps()
    assert seen() == (32_768, "loaded by the server", 700)
    fresh.learn(UNKNOWN_LIMITS)  # the first request made the server load the model again
    assert seen() == (1_048_576, "model list", 700)

    fresh.refused(ContextOverflow("too long", window=4096), fresh.revision)
    fresh.learn(_reported(8192, source=LOADED))
    assert seen() == (4096, "named by the server in a refusal", 700)
    fresh.clear("system")
    assert seen() == (8192, "loaded by the server", 700)


def test_target_resets_only_on_change():
    budget = part("budget")
    module = part("conversation")
    conversation = module.Conversation("system", target=("cloud", "large"))
    line = budget.Budget(conversation, body_chars)
    conversation.learn(_reported(200_000, 150_000))
    ask(conversation, "task")
    conversation.accept_request()
    conversation.measure(usage(1000, 900), 4000, conversation.revision)
    sent = conversation.revision

    # Another agent on the same model: a reply on its way still counts.
    assert conversation.retarget(("cloud", "large")) is False
    assert conversation.measure(usage(1100, 300), 4000, sent)
    assert (line.window, line.room, line.estimated) == (200_000, 900, False)
    assert line.tokens(4000) == 1100

    assert conversation.retarget(("local", "small")) is True
    assert (line.window, line.ceiling, line.room) == (None, None, 0)
    assert line.tokens(4000) == 1100 and line.estimated
    assert not conversation.measure(usage(50, 5000), 4000, sent)  # the model that was left
    assert line.tokens(4000) == 1100 and line.room == 0

    # What another model counted, or a session before this one, stays an estimate until a reply.
    conversation.measure(usage(1000, 40), 4000, conversation.revision)
    assert not line.estimated
    saved = json.loads(json.dumps(conversation.capture()))
    resumed = budget.Budget(module.Conversation.restore(saved), body_chars)
    assert resumed.tokens(4000) == 1000 and resumed.estimated
    assert (resumed.window, resumed.room) == (None, 40)
