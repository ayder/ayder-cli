"""Argument normalization pipeline — aliases, path resolution, type coercion.

Extracted from tools/registry.py. Single responsibility: transform raw LLM
arguments into validated, absolute-path-resolved, correctly-typed dicts.
"""

import json
import math
from typing import Any

from ayder_cli.tools.definition import TOOL_DEFINITIONS, TOOL_DEFINITIONS_BY_NAME
from ayder_cli.core.context import ProjectContext

# Generated at import time from ToolDefinitions — keyed by tool name
PARAMETER_ALIASES: dict[str, dict[str, str]] = {
    td.name: dict(td.parameter_aliases)
    for td in TOOL_DEFINITIONS
    if td.parameter_aliases
}

PATH_PARAMETERS: dict[str, list[str]] = {
    td.name: list(td.path_parameters)
    for td in TOOL_DEFINITIONS
    if td.path_parameters
}


def canonicalize_arguments(tool_name: str, arguments: dict) -> dict:
    """Return a canonical copy of ``arguments``, without touching the filesystem.

    1. Apply parameter aliases (e.g. ``path`` -> ``file_path``); a canonical key
       already present wins, and aliases apply in declaration order.
    2. Coerce a string argument against the types its parameter accepts: its
       ``type`` (a name or a list) and the ``type`` of each ``anyOf`` /
       ``oneOf`` branch. A parameter that accepts ``string`` keeps the string.
       Otherwise, first fit wins: ``"true"`` / ``"false"`` (case-insensitive,
       surrounding space ignored) for ``boolean``; ``"123"`` to ``123`` for
       ``integer`` or ``number``; ``"1.5"`` to ``1.5`` (finite only) for
       ``number``; JSON text to a dict for ``object`` or a list for ``array``.

    Values that cannot be coerced are left as they are, for the schema
    validator to reject. Shared by the execution policy and the chat loop's
    required-argument gate, so both resolve aliases and coercions alike.
    """
    canonical = dict(arguments)  # copy to avoid mutating caller's dict
    td = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    parameter_aliases = (
        dict(td.parameter_aliases)
        if td is not None
        else PARAMETER_ALIASES.get(tool_name, {})
    )

    for alias, target in parameter_aliases.items():
        if alias in canonical and target not in canonical:
            canonical[target] = canonical.pop(alias)

    if td:
        props = td.parameters.get("properties", {})
        for key, schema in props.items():
            if key not in canonical or not isinstance(canonical[key], str):
                continue
            accepted = _accepted_types(schema)
            if accepted:
                canonical[key] = _coerce(canonical[key], accepted)

    return canonical


def _type_names(declared: object) -> set[str]:
    """``type`` as declared: a name, a list of names, or absent."""
    if isinstance(declared, str):
        return {declared}
    if isinstance(declared, list):
        return {name for name in declared if isinstance(name, str)}
    return set()


def _accepted_types(schema: object) -> set[str]:
    """The types a property schema accepts: its ``type`` and its union branches'."""
    if not isinstance(schema, dict):
        return set()
    accepted = _type_names(schema.get("type"))
    for union in ("anyOf", "oneOf"):
        branches = schema.get(union)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    accepted |= _type_names(branch.get("type"))
    return accepted


def _coerce(value: str, accepted: set[str]) -> Any:
    """``value`` converted to the first accepted type it fits, else unchanged.

    A parameter that accepts strings keeps the string as sent.
    """
    if "string" in accepted:
        return value
    if "boolean" in accepted:
        word = value.strip().lower()
        if word in ("true", "false"):
            return word == "true"
    if accepted & {"integer", "number"}:
        try:
            return int(value)
        except ValueError:
            pass
    if "number" in accepted:
        try:
            number = float(value)
        except ValueError:
            pass
        else:
            if math.isfinite(number):
                return number
    if accepted & {"object", "array"}:
        try:
            parsed = json.loads(value, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            # JSONDecodeError is a ValueError, and so are NaN/Infinity and
            # integers past int()'s digit limit; deep nesting recurses out.
            return value
        if isinstance(parsed, dict) and "object" in accepted:
            return parsed
        if isinstance(parsed, list) and "array" in accepted:
            return parsed
    return value


def _reject_constant(name: str) -> Any:
    """NaN and Infinity are not JSON numbers: refuse them, as rule 3 does."""
    raise ValueError(f"not a JSON number: {name}")


def normalize_arguments(
    tool_name: str, arguments: dict, project_ctx: ProjectContext
) -> dict:
    """Canonicalize tool arguments, then resolve path parameters.

    1. ``canonicalize_arguments``: aliases and type coercion.
    2. Resolve path parameters to absolute paths via ProjectContext
       (also validates the path is inside the project sandbox).

    Args:
        tool_name: Name of the tool being called.
        arguments: Raw argument dict from the LLM.
        project_ctx: Project context for path sandboxing.

    Returns:
        Normalized argument dict (copy — original is not mutated).

    Raises:
        ValueError: If a path parameter resolves outside the project sandbox.
    """
    normalized = canonicalize_arguments(tool_name, arguments)
    td = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    path_parameters = (
        list(td.path_parameters)
        if td is not None
        else PATH_PARAMETERS.get(tool_name, [])
    )

    # Resolve path parameters to absolute (validates sandbox)
    for param_name in path_parameters:
        if param_name in normalized and normalized[param_name]:
            try:
                validated_path = project_ctx.validate_path(normalized[param_name])
                normalized[param_name] = str(validated_path)
            except ValueError:
                raise  # security error — propagate to caller

    return normalized
