"""The escalation check never raises on a tool result (tier 1, plan D1).

Every tool result is checked for an escalation directive. Deeply nested
JSON made json.loads raise RecursionError there, and the turn failed.

Kind: red unit tests with real inputs, plus preservation of detection.
"""

from ayder_cli.loops.chat_loop import _is_escalation_result

_DEEP = 100_000


def test_deeply_nested_json_is_not_an_escalation():
    assert _is_escalation_result("[" * _DEEP + "]" * _DEEP) is False


def test_deeply_nested_json_that_mentions_escalate_is_not_an_escalation():
    """The text passes the substring check, so this reaches the parser."""
    assert _is_escalation_result("[" * _DEEP + '"escalate"' + "]" * _DEEP) is False


def test_both_directive_keys_are_still_detected():
    """Preservation."""
    assert _is_escalation_result('{"action": "escalate"}') is True
    assert _is_escalation_result('{"action_control": "escalate"}') is True
    assert _is_escalation_result('{"action": "continue", "note": "escalate"}') is False
    assert _is_escalation_result("plain text result") is False
