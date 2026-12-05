"""Startup check for newer versions of installed plugins.

Each installed plugin (global and project-local, from ``plugins.json``) is
compared with the version at the source it was installed from. Nothing here
updates a plugin: the TUI shows a message and the user runs
``ayder plugin update``. Failures skip that plugin with a debug record.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import urlopen

from ayder_cli.log import get_logger
from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_github import parse_github_url

logger = get_logger("plugin")

CACHE_FILE = "update-check.json"  # in GLOBAL_PLUGINS_DIR
CACHE_FOR = timedelta(hours=24)  # a GitHub source is fetched at most this often
FETCH_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class PluginUpdate:
    """An installed plugin whose source has a higher version."""

    name: str
    installed: str
    latest: str
    scope: str  # "global" or "project"


def fetch_text(url: str) -> str:
    """GET ``url`` and return its body as text."""
    with urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        return response.read().decode("utf-8")


def raw_plugin_toml_url(source: str, ref: str | None = None) -> str:
    """The plugin.toml of a GitHub source, at the ref it was installed from.

    ``ref`` is the one recorded at install. Without it (the default branch, or
    an install from before refs were recorded) the file is read at ``HEAD``.
    """
    github = parse_github_url(source)
    tail = github.tree_tail
    if ref and tail and (tail == ref or tail.startswith(f"{ref}/")):
        at, subdir = ref, tail[len(ref) + 1:]
    elif tail:
        at, subdir = "HEAD", tail.partition("/")[2]  # first segment read as the ref
    else:
        at, subdir = "HEAD", github.path
    path = f"{quote(subdir)}/" if subdir else ""
    return (
        f"https://raw.githubusercontent.com/{github.owner}/{github.repo}/"
        f"{quote(at)}/{path}plugin.toml"
    )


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
    project = plugin_manager.project_plugins_dir(project_path)
    if project is not None:
        dirs.append(("project", project))
    found: list[tuple[str, str, dict]] = []
    for scope, plugins_dir in dirs:
        try:
            entries = plugin_manager.read_plugins_json(plugins_dir)["plugins"]
            found.extend(
                (scope, name, entries[name])
                for name in sorted(entries)
                # not loaded, so not offered; any other entry is checked (and skipped there if odd)
                if not (isinstance(entries[name], dict) and entries[name].get("disabled"))
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("Plugin update check skipped the {} plugins ({})", scope, type(exc).__name__)
    return found


def _cache_path() -> Path:
    return plugin_manager.GLOBAL_PLUGINS_DIR / CACHE_FILE


def _read_cache() -> dict[str, Any]:
    """The cached sources; a missing or garbled cache counts as empty."""
    try:
        sources = json.loads(_cache_path().read_text(encoding="utf-8"))["sources"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return sources if isinstance(sources, dict) else {}


def _write_cache(sources: dict[str, Any]) -> None:
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sources": sources}, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.debug("Plugin update check could not save its cache ({})", type(exc).__name__)


def _cached_version(sources: dict[str, Any], url: str, now: datetime) -> str | None:
    """The version cached for ``url`` within the last CACHE_FOR, else None."""
    try:
        cached = sources[url]
        if now - datetime.fromisoformat(cached["checked_at"]) < CACHE_FOR:
            return str(cached["version"])
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _latest(
    entry: dict, fetch: Callable[[str], str], sources: dict[str, Any], now: datetime
) -> tuple[str | None, bool]:
    """The version at the entry's source, and whether ``sources`` changed."""
    if entry["source_type"] == "local":
        text = (Path(entry["source"]) / "plugin.toml").read_text(encoding="utf-8")
        return _toml_version(text), False
    if entry["source_type"] != "github":
        return None, False
    url = raw_plugin_toml_url(entry["source"], entry.get("ref"))
    cached = _cached_version(sources, url, now)
    if cached is not None:
        return cached, False
    version = _toml_version(fetch(url))
    sources[url] = {"checked_at": now.isoformat(), "version": version}
    return version, True


def check_plugin_updates(
    project_path: Path | None,
    now: datetime,
    fetch: Callable[[str], str] | None = None,
) -> list[PluginUpdate]:
    """Installed plugins whose source has a higher version, global first.

    GitHub sources are fetched with ``fetch`` (default ``fetch_text``) at most
    once per CACHE_FOR; ``now`` must be timezone-aware.
    """
    fetch = fetch or fetch_text
    sources = _read_cache()
    changed = False
    updates: list[PluginUpdate] = []
    for scope, name, entry in _installed(project_path):
        try:
            latest, fetched = _latest(entry, fetch, sources, now)
            changed = changed or fetched
            if latest is not None and _is_newer(latest, entry["version"]):
                updates.append(PluginUpdate(name, str(entry["version"]), latest, scope))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # OSError covers URLError and HTTPError; ValueError covers
            # TOMLDecodeError and UnicodeDecodeError.
            logger.debug("Plugin update check skipped {!r} ({})", name, type(exc).__name__)
    if changed:
        _write_cache(sources)
    return updates


def update_message(updates: list[PluginUpdate]) -> str:
    """The chat message naming the updates, in the order given."""
    listed = ", ".join(f"{u.name} {u.installed} → {u.latest}" for u in updates)
    target = updates[0].name if len(updates) == 1 else "<name>"
    return (
        f"Plugin updates available: {listed}. "
        f"Run `ayder plugin update {target}` (or `ayder plugin update` for all)."
    )
