"""The token total is what the provider reports (plan step 9, D4; Context 2, step 11).

The loop adds the provider's ``total_tokens`` to its running total. Usage that is not a mapping, or
whose ``total_tokens`` is present but not a non-negative ``int`` (a ``bool`` does not count), adds
nothing and is one warning; absent usage (None) adds nothing. The loop makes no estimate of its own.

Environment: local-faked (no network; the provider and callbacks are the fakes in ``turn_fakes``).
Layer: unit. Every usage value is a provider chunk shape, so every case is a real input.
"""

from __future__ import annotations

import pytest

from ayder_cli.loops.chat_loop import TurnOutcome
from tests.loops.turn_fakes import ScriptedProvider, chunk, make_loop, run_turn


def _turn(usage):
    """Run one text turn whose chunk carries ``usage``."""
    loop = make_loop(ScriptedProvider([chunk(content="x" * 40, usage=usage)]))
    run_turn(loop)
    return loop


def _totals(loop) -> list[int]:
    """What ``on_token_usage`` was told, in order."""
    return [args[0] for _, args in loop.cb.of("on_token_usage")]


@pytest.mark.parametrize(
    ("usage", "type_name"),
    [
        pytest.param("lots", "str", id="string"),
        pytest.param({"total_tokens": -5}, "dict", id="negative"),
        pytest.param({"total_tokens": "12"}, "dict", id="string-total"),
        pytest.param([], "list", id="empty-list"),
        pytest.param(False, "bool", id="false"),
        pytest.param({"total_tokens": True}, "dict", id="bool-total"),
    ],
)
def test_malformed_usage_adds_nothing(usage, type_name, loguru_caplog):
    """Baseline regression: the loop's own estimate is added, and the warning says so. The turn
    goes on either way."""
    loop = _turn(usage)

    warnings = loguru_caplog.only("warning").messages
    assert (_totals(loop), [m for m in warnings if "usage" in m]) == (
        [0], [f"Provider usage is malformed ({type_name})"]
    )
    assert loop.outcome == TurnOutcome("completed")


def test_absent_usage_adds_nothing(loguru_caplog):
    """Baseline regression: a reply without usage adds an estimate."""
    loop = _turn(None)

    assert _totals(loop) == [0]
    assert loguru_caplog.only("warning").messages == []


@pytest.mark.parametrize(
    ("usage", "total"),
    [
        pytest.param({"total_tokens": 7}, 7, id="reported"),
        pytest.param({"total_tokens": 0}, 0, id="reported-zero"),
        pytest.param({"prompt_tokens": 100, "completion_tokens": 5}, 0, id="no-total-tokens"),
        pytest.param({}, 0, id="empty-mapping"),
    ],
)
def test_the_reported_total_is_what_the_user_is_told(usage, total):
    """Preservation: a valid total is added as reported, and a mapping without one adds 0."""
    assert _totals(_turn(usage)) == [total]
