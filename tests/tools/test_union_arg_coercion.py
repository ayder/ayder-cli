"""String arguments are coerced against every type a parameter accepts (spec S1).

A plugin's ``settle`` declared as ``anyOf [boolean, object]`` reached the
plugin as the string ``"true"``: coercion only looked at a single ``type``.
These tests run a model's call through ``ExecutionPolicy`` to a plugin-shaped
tool and look at the value its handler receives.
"""

from __future__ import annotations

import pytest

from ayder_cli.application.execution_policy import ExecutionPolicy, ToolRequest
from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.definition import ToolDefinition
from ayder_cli.tools.registry import create_default_registry

TOOL = "union_probe"


def _received(tmp_path, schema: dict, value):
    """The ``x`` the tool's handler receives when the model sends ``value``."""
    registry = create_default_registry(ProjectContext(str(tmp_path)))
    seen: dict = {}

    def handler(**kwargs):
        seen.update(kwargs)
        return "ok"

    registry.register_dynamic_tool(
        ToolDefinition(
            name=TOOL,
            description="probe",
            parameters={"type": "object", "properties": {"x": schema}},
            permission="r",
            tags=("probe",),
        ),
        handler,
    )
    result = ExecutionPolicy({"r"}).execute_with_registry(
        ToolRequest(TOOL, {"x": value}), registry, pre_approved=True
    )
    assert result.success, result.error
    return seen["x"]


BOOL_OR_OBJECT = {"anyOf": [{"type": "boolean"}, {"type": "object"}]}


@pytest.mark.parametrize(
    "schema, value, expected",
    [
        (BOOL_OR_OBJECT, "true", True),
        ({"oneOf": [{"type": "boolean"}, {"type": "object"}]}, " FALSE ", False),
        ({"type": ["boolean", "object"]}, "true", True),
        ({"anyOf": [{"type": ["boolean", "null"]}, {"type": "object"}]}, "true", True),
        ({"anyOf": [{"type": "integer"}, {"type": "object"}]}, "40", 40),
        ({"type": "number"}, "1.5", 1.5),
        ({"type": "number"}, "2", 2),
        ({"anyOf": [{"type": "number"}, {"type": "null"}]}, "-2e3", -2000.0),
    ],
)
def test_scalar_strings_are_coerced_against_accepted_types(
    tmp_path, restore_tool_tables, schema, value, expected
):
    """Baseline regression: the handler received the string on fba679a."""
    got = _received(tmp_path, schema, value)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize(
    "schema, value",
    [
        ({"anyOf": [{"type": "string"}, {"type": "integer"}]}, "123"),
        (BOOL_OR_OBJECT, "maybe"),
        ({"type": "number"}, "nan"),
        ({"type": "number"}, "inf"),
    ],
)
def test_strings_that_fit_no_rule_are_left_alone(
    tmp_path, restore_tool_tables, schema, value
):
    """Preservation: a string-accepting or unfitting value stays a string."""
    assert _received(tmp_path, schema, value) == value


@pytest.mark.parametrize(
    "schema, value, expected",
    [
        (BOOL_OR_OBJECT, '{"max_scrolls": 40}', {"max_scrolls": 40}),
        ({"type": "object"}, '{"a": 1}', {"a": 1}),
        ({"type": "array"}, "[1, 2]", [1, 2]),
        ({"type": ["boolean", "array"]}, '["x"]', ["x"]),
    ],
)
def test_json_strings_become_objects_and_arrays(
    tmp_path, restore_tool_tables, schema, value, expected
):
    """Baseline regression: the handler received the JSON text as a string."""
    assert _received(tmp_path, schema, value) == expected


@pytest.mark.parametrize(
    "schema, value, expected",
    [
        ({"type": "object"}, "[1]", "[1]"),
        ({"type": "object"}, "{bad", "{bad"),
        (BOOL_OR_OBJECT, "true", True),
    ],
)
def test_json_that_does_not_fit_is_left_alone(
    tmp_path, restore_tool_tables, schema, value, expected
):
    """Preservation: a list for an object, bad JSON, and bool-first stay as they were."""
    got = _received(tmp_path, schema, value)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize(
    "schema, value",
    [
        ({"type": "array"}, "[" * 10000),  # nesting past the recursion limit
        ({"type": "array"}, "[" + "1" * 5000 + "]"),  # past int()'s digit limit
        ({"type": "object"}, '{"a": NaN}'),  # not JSON's numbers
        ({"type": "array"}, "[Infinity]"),
    ],
)
def test_json_the_parser_cannot_take_is_left_alone(
    tmp_path, restore_tool_tables, schema, value
):
    """Baseline regression (review A1, A4): 6dc1e69 raised out of the policy,
    or passed NaN/Infinity on; the string goes to the tool as sent."""
    assert _received(tmp_path, schema, value) == value
