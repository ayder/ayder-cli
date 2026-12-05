"""Newer versions of installed plugins at their sources (spec Part 2).

Plugins are written as ``ayder plugin install`` leaves them: the plugin folder and
its ``plugins.json`` entry, with the source folder or URL it came from.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError

import pytest

from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_updates import PluginUpdate, check_plugin_updates
from tests.tools.plugin_fixtures import record_install, write_plugin

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def global_dir(tmp_path, monkeypatch):
    plugins = tmp_path / "global"
    plugins.mkdir()
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", plugins)
    return plugins


def _install_local(plugins_dir, sources, name, *, installed, latest):
    source = write_plugin(sources, name, tags=(name,), version=latest)
    write_plugin(plugins_dir, name, tags=(name,), version=installed)
    record_install(plugins_dir, name, version=installed, source=str(source))
    return source


def test_a_newer_local_source_is_an_update(global_dir, tmp_path):
    project = tmp_path / "proj"
    _install_local(global_dir, tmp_path / "src", "g", installed="1.0.0", latest="1.1.0")
    _install_local(project / ".ayder" / "plugins", tmp_path / "psrc", "p",
                   installed="2.0.0", latest="2.0.1")

    assert check_plugin_updates(project, NOW) == [
        PluginUpdate("g", "1.0.0", "1.1.0", "global"),
        PluginUpdate("p", "2.0.0", "2.0.1", "project"),
    ]


def test_an_equal_or_lower_source_is_not(global_dir, tmp_path):
    _install_local(global_dir, tmp_path / "src", "same", installed="1.0.0", latest="1.0")
    _install_local(global_dir, tmp_path / "src", "older", installed="1.2.0", latest="1.1.9")

    assert check_plugin_updates(None, NOW) == []


def test_what_cannot_be_compared_is_skipped(global_dir, tmp_path, loguru_caplog):
    _install_local(global_dir, tmp_path / "src", "rc", installed="1.0.0-rc1", latest="1.1.0")
    gone = _install_local(global_dir, tmp_path / "src", "gone", installed="1.0.0", latest="1.1.0")
    shutil.rmtree(gone)
    broken = _install_local(global_dir, tmp_path / "src", "broken", installed="1.0.0", latest="1.1.0")
    (broken / "plugin.toml").write_text("[plugin\nversion = ", encoding="utf-8")
    _install_local(global_dir, tmp_path / "src", "good", installed="1.0.0", latest="1.0.1")

    assert check_plugin_updates(None, NOW) == [PluginUpdate("good", "1.0.0", "1.0.1", "global")]
    debug = loguru_caplog.at_level("DEBUG").text
    assert "'rc'" in debug and "'gone'" in debug and "'broken'" in debug


def test_a_broken_plugins_json_skips_only_its_scope(global_dir, tmp_path):
    _install_local(global_dir, tmp_path / "src", "g", installed="1.0.0", latest="1.1.0")
    project = tmp_path / "proj"
    (project / ".ayder" / "plugins").mkdir(parents=True)
    (project / ".ayder" / "plugins" / "plugins.json").write_text("{not json", encoding="utf-8")

    assert check_plugin_updates(project, NOW) == [PluginUpdate("g", "1.0.0", "1.1.0", "global")]


# -- GitHub sources and the 24-hour cache (step 2) ---------------------------


GITHUB = "https://github.com/ayder/ayder-plugins/tree/main/zendriver-tools"
RAW = "https://raw.githubusercontent.com/ayder/ayder-plugins/HEAD/zendriver-tools/plugin.toml"


class Fetch:
    """Answers each URL from ``pages``; an exception there is raised."""

    def __init__(self, pages):
        self.pages = pages
        self.urls: list[str] = []

    def __call__(self, url):
        self.urls.append(url)
        page = self.pages[url]
        if isinstance(page, BaseException):
            raise page
        return page


def _toml(version):
    return f'[plugin]\nname = "zendriver-tools"\nversion = "{version}"\n'


def _install_github(global_dir, installed="1.0.0"):
    write_plugin(global_dir, "zendriver-tools", tags=("browser",), version=installed)
    record_install(global_dir, "zendriver-tools", version=installed, source=GITHUB,
                   source_type="github")


UPDATE = PluginUpdate("zendriver-tools", "1.0.0", "1.1.0", "global")


def test_a_github_source_is_read_from_its_default_branch(global_dir):
    _install_github(global_dir)
    fetch = Fetch({RAW: _toml("1.1.0")})

    assert check_plugin_updates(None, NOW, fetch) == [UPDATE]
    assert fetch.urls == [RAW]
    cache = json.loads((global_dir / "update-check.json").read_text(encoding="utf-8"))
    assert cache["sources"][RAW]["version"] == "1.1.0"


def test_a_github_source_is_read_at_its_recorded_ref(global_dir):
    """Baseline regression: fba679a read HEAD/zdt-1.2-p4-tabs/zendriver-tools."""
    source = "https://github.com/ayder/ayder-plugins/tree/feat/zdt-1.2-p4-tabs/zendriver-tools"
    raw = ("https://raw.githubusercontent.com/ayder/ayder-plugins/"
           "feat/zdt-1.2-p4-tabs/zendriver-tools/plugin.toml")
    write_plugin(global_dir, "zendriver-tools", tags=("browser",), version="1.0.0")
    record_install(global_dir, "zendriver-tools", version="1.0.0", source=source,
                   source_type="github", ref="feat/zdt-1.2-p4-tabs")
    fetch = Fetch({raw: _toml("1.1.0")})

    assert check_plugin_updates(None, NOW, fetch) == [UPDATE]
    assert fetch.urls == [raw]


def test_a_ref_that_needs_encoding_is_encoded_in_the_raw_url(global_dir):
    """Baseline regression (review B2): "#" in a ref cut the raw URL short."""
    source = "https://github.com/ayder/ayder-plugins/tree/fix/%2312/zendriver-tools"
    raw = ("https://raw.githubusercontent.com/ayder/ayder-plugins/"
           "fix/%2312/zendriver-tools/plugin.toml")
    write_plugin(global_dir, "zendriver-tools", tags=("browser",), version="1.0.0")
    record_install(global_dir, "zendriver-tools", version="1.0.0", source=source,
                   source_type="github", ref="fix/#12")
    fetch = Fetch({raw: _toml("1.1.0")})

    assert check_plugin_updates(None, NOW, fetch) == [UPDATE]
    assert fetch.urls == [raw]


def test_a_github_source_is_fetched_at_most_once_a_day(global_dir):
    _install_github(global_dir)
    fetch = Fetch({RAW: _toml("1.1.0")})
    check_plugin_updates(None, NOW, fetch)

    assert check_plugin_updates(None, NOW + timedelta(hours=23), fetch) == [UPDATE]
    assert fetch.urls == [RAW]
    assert check_plugin_updates(None, NOW + timedelta(hours=25), fetch) == [UPDATE]
    assert fetch.urls == [RAW, RAW]


def test_an_updated_plugin_is_not_reported_from_the_cache(global_dir):
    _install_github(global_dir)
    fetch = Fetch({RAW: _toml("1.1.0")})
    check_plugin_updates(None, NOW, fetch)
    record_install(global_dir, "zendriver-tools", version="1.1.0", source=GITHUB,
                   source_type="github")

    assert check_plugin_updates(None, NOW + timedelta(hours=1), fetch) == []
    assert fetch.urls == [RAW]


@pytest.mark.parametrize("failure", [
    HTTPError(RAW, 404, "Not Found", {}, None),  # type: ignore[arg-type]
    URLError("offline"),
])
def test_a_failed_fetch_is_skipped_and_tried_again(global_dir, loguru_caplog, failure):
    _install_github(global_dir)
    fetch = Fetch({RAW: failure})

    assert check_plugin_updates(None, NOW, fetch) == []
    assert "'zendriver-tools'" in loguru_caplog.at_level("DEBUG").text
    fetch.pages[RAW] = _toml("1.1.0")
    assert check_plugin_updates(None, NOW + timedelta(minutes=1), fetch) == [UPDATE]


def test_a_garbled_cache_counts_as_empty(global_dir):
    _install_github(global_dir)
    (global_dir / "update-check.json").write_text("{garbage", encoding="utf-8")

    assert check_plugin_updates(None, NOW, Fetch({RAW: _toml("1.1.0")})) == [UPDATE]


def test_a_cache_that_cannot_be_saved_does_not_stop_the_check(global_dir, loguru_caplog):
    _install_github(global_dir)
    (global_dir / "update-check.json").mkdir()  # neither readable nor writable as a file

    assert check_plugin_updates(None, NOW, Fetch({RAW: _toml("1.1.0")})) == [UPDATE]
    assert "could not save its cache" in loguru_caplog.at_level("DEBUG").text


# -- The message (step 3) -----------------------------------------------------


def test_the_message_for_one_update():
    from ayder_cli.tools.plugin_updates import update_message

    assert update_message([UPDATE]) == (
        "Plugin updates available: zendriver-tools 1.0.0 → 1.1.0. "
        "Run `ayder plugin update zendriver-tools` (or `ayder plugin update` for all)."
    )


def test_the_message_for_several_updates():
    from ayder_cli.tools.plugin_updates import update_message

    other = PluginUpdate("venv-tools", "1.0.0", "1.0.1", "project")
    assert update_message([UPDATE, other]) == (
        "Plugin updates available: zendriver-tools 1.0.0 → 1.1.0, venv-tools 1.0.0 → 1.0.1. "
        "Run `ayder plugin update <name>` (or `ayder plugin update` for all)."
    )


def test_a_disabled_plugin_is_not_checked(global_dir, tmp_path):
    """Baseline regression (2.5.13 plugin-disable plan, step 3): a plugin that
    is not loaded was still offered an update."""
    source = _install_local(global_dir, tmp_path / "src", "g", installed="1.0.0", latest="1.1.0")
    record_install(global_dir, "g", version="1.0.0", source=str(source), disabled=True)
    assert check_plugin_updates(tmp_path / "proj", NOW) == []


def test_an_entry_that_is_not_an_object_skips_only_itself(global_dir, tmp_path):
    """Baseline regression (review 2, m2): a null entry ended the check for
    every plugin."""
    _install_local(global_dir, tmp_path / "src", "g", installed="1.0.0", latest="1.1.0")
    manifest = global_dir / "plugins.json"
    data = json.loads(manifest.read_text())
    data["plugins"]["beta"] = None
    manifest.write_text(json.dumps(data))
    assert check_plugin_updates(tmp_path / "proj", NOW) == [
        PluginUpdate("g", "1.0.0", "1.1.0", "global")
    ]
