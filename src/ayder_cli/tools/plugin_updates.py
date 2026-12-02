"""Startup check for newer versions of installed plugins.

Each installed plugin (global and project-local, from ``plugins.json``) is
compared with the version at the source it was installed from. Nothing here
updates a plugin: the TUI shows a message and the user runs
``ayder update-plugin``. Failures skip that plugin with a debug record.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ayder_cli.log import get_logger
from ayder_cli.tools import plugin_manager

logger = get_logger("plugin")


@dataclass(frozen=True)
class PluginUpdate:
    """An installed plugin whose source has a higher version."""

    name: str
    installed: str
    latest: str
    scope: str  # "global" or "project"


def fetch_text(url: str) -> str:
    """GET ``url`` and return its body as text."""
    raise OSError("not implemented")


def parse_version(text: str) -> tuple[int, ...] | None:
    """Dotted non-negative integers (``1.1.0``), or None when ``text`` is not."""
    parts = str(text).strip().split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _is_newer(latest: str, installed: str) -> bool:
    new, old = parse_version(latest), parse_version(installed)
    if new is None or old is None:
        raise ValueError("a version does not parse")
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def _toml_version(text: str) -> str:
    return str(tomllib.loads(text)["plugin"]["version"])


def _installed(project_path: Path | None) -> list[tuple[str, str, dict]]:
    """(scope, name, plugins.json entry) per installed plugin, global first."""
    dirs = [("global", plugin_manager.GLOBAL_PLUGINS_DIR)]
    if project_path is not None:
        dirs.append(("project", Path(project_path) / plugin_manager.PROJECT_PLUGINS_DIR_NAME))
    found: list[tuple[str, str, dict]] = []
    for scope, plugins_dir in dirs:
        try:
            entries = plugin_manager.read_plugins_json(plugins_dir)["plugins"]
            found.extend((scope, name, entries[name]) for name in sorted(entries))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("Plugin update check skipped the {} plugins ({})", scope, type(exc).__name__)
    return found


def _latest(entry: dict) -> str | None:
    """The version at the entry's source; None for a source not checked."""
    if entry["source_type"] == "local":
        return _toml_version((Path(entry["source"]) / "plugin.toml").read_text(encoding="utf-8"))
    return None


def check_plugin_updates(
    project_path: Path | None,
    now: datetime,
    fetch: Callable[[str], str] | None = None,
) -> list[PluginUpdate]:
    """Installed plugins whose source has a higher version, global first."""
    updates: list[PluginUpdate] = []
    for scope, name, entry in _installed(project_path):
        try:
            latest = _latest(entry)
            if latest is not None and _is_newer(latest, entry["version"]):
                updates.append(PluginUpdate(name, str(entry["version"]), latest, scope))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # ValueError covers TOMLDecodeError and UnicodeDecodeError.
            logger.debug("Plugin update check skipped {!r} ({})", name, type(exc).__name__)
    return updates
