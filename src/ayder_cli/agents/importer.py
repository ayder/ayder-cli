"""Explicit one-way import from legacy config tables."""

import os
import tempfile
from pathlib import Path

from pydantic import ValidationError

from ayder_cli.agents.catalog import AgentCatalog, profile_models, read_config
from ayder_cli.agents.definition import (
    CONNECTION_KEYS,
    AgentDefinition,
    agent_name_problem,
)


def _write_file(path: Path, text: str, force: bool) -> None:
    """Replace the directory entry atomically without opening a link target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not force:
        with path.open("x", encoding="utf-8") as output:
            output.write(text)
        return

    temp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    )
    try:
        with temp:
            temp.write(text)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def import_agents(
    catalog: AgentCatalog, names: list[str], force: bool, *, project: bool = False
) -> int:
    """Convert requested tables independently and report all refusals."""
    try:
        raw = read_config()
    except (ValueError, OSError):
        print("Cannot read the config")
        return 1
    tables = raw.get("agents", {})
    if not isinstance(tables, dict):
        print("Expected an agents table in the config")
        return 1
    if not tables and not names:
        print("Nothing to import.")
        return 0

    profiles = profile_models(raw)
    result = 0
    folder_blocked = False
    for name in names or list(tables):
        if name not in tables:
            print(f"{name}: no such agent in the config")
            result = 1
            continue
        if problem := agent_name_problem(name):
            print(f"{name}: {problem}")
            result = 1
            continue

        # An unsafe folder blocks every write. Still check later names.
        if folder_blocked:
            continue
        try:
            directory = catalog.directory(user=not project)
        except ValueError as exc:
            print(exc)
            folder_blocked = True
            result = 1
            continue

        path = directory / f"{name}.md"
        try:
            if not force and os.path.lexists(path):
                print(f"Skipped existing {path}")
                continue
            values = tables[name]
            if not isinstance(values, dict):
                raise ValueError("expected a table")
            forbidden = CONNECTION_KEYS.intersection(values)
            if forbidden:
                keys = ", ".join(sorted(forbidden))
                raise ValueError(f"move {keys} to a provider profile before importing")
            fields = {**values, "name": name}
            fields.pop("tools", None)
            definition = AgentDefinition.model_validate(fields)
            _write_file(path, definition.render(), force)
        except ValidationError as exc:
            # Validator messages may include the rejected value.
            field = exc.errors(include_input=False)[0]["loc"][0]
            print(f"{name}: invalid value for {field}")
            result = 1
            continue
        except ValueError as exc:
            print(f"{name}: {exc}")
            result = 1
            continue
        except OSError:
            print(f"{name}: cannot write agent file {path}")
            result = 1
            continue
        print(f"Imported {path}")
        if definition.provider is not None and definition.provider not in profiles:
            print(
                f"Warning: {name} names missing provider profile {definition.provider!r}"
            )
    return result
