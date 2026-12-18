"""Explicit one-way import from legacy config tables."""

import os
import tempfile
from pathlib import Path

from ayder_cli.agents.catalog import AgentCatalog, profile_models, read_config
from ayder_cli.agents.definition import AGENT_NAME, CONNECTION_KEYS, AgentDefinition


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


def import_agents(catalog: AgentCatalog, names: list[str], force: bool) -> int:
    """Convert requested tables independently and report all refusals."""
    try:
        raw = read_config()
    except (ValueError, OSError):
        print("Cannot read config.toml")
        return 1
    tables = raw.get("agents", {})
    if not isinstance(tables, dict):
        print("Expected an agents table in config.toml")
        return 1
    if not tables and not names:
        print("Nothing to import.")
        return 0

    profiles = profile_models(raw)
    result = 0
    for name in names or list(tables):
        if name not in tables:
            print(f"{name}: no such agent in config.toml")
            result = 1
            continue
        if not AGENT_NAME.fullmatch(name):
            print(f"{name}: invalid agent name")
            result = 1
            continue

        try:
            path = catalog.directory() / f"{name}.md"
            if not force and os.path.lexists(path):
                print(f"Skipped existing {path.name}")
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
            try:
                definition = AgentDefinition.model_validate(fields)
            except ValueError as exc:
                raise ValueError("invalid agent settings") from exc
            _write_file(path, definition.render(), force)
        except ValueError as exc:
            print(f"{name}: {exc}")
            result = 1
            continue
        except OSError:
            print(f"{name}: cannot write agent file")
            result = 1
            continue
        print(f"Imported {path.name}")
        if definition.provider is not None and definition.provider not in profiles:
            print(
                f"Warning: {name} names missing provider profile {definition.provider!r}"
            )
    return result
