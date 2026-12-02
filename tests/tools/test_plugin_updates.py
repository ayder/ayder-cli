"""Newer versions of installed plugins at their sources (spec Part 2).

Plugins are written as ``install-plugin`` leaves them: the plugin folder and
its ``plugins.json`` entry, with the source folder or URL it came from.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone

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
