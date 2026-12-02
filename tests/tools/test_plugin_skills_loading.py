"""Plugins that ship skills: loading, recording and clashes (GitHub #20)."""

from __future__ import annotations

import pytest

from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_manager import (
    PluginError,
    discover_global_plugins,
    install_plugin_from_local,
    parse_plugin_toml,
)
from tests.tools.plugin_fixtures import write_plugin


@pytest.fixture
def global_dir(tmp_path, monkeypatch):
    plugins = tmp_path / "global_plugins"
    plugins.mkdir()
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", plugins)
    return plugins


def test_a_plugin_with_skills_may_omit_tools(global_dir, tmp_path, loguru_caplog):
    write_plugin(global_dir, "guide", skills=("howto",), tools=False)

    assert discover_global_plugins() == ((), {})
    assert loguru_caplog.at_level("WARNING").text == ""

    source = write_plugin(tmp_path / "source", "guide2", skills=("howto",), tools=False)
    manifest = install_plugin_from_local(source, project_local=True, project_path=tmp_path / "proj")
    assert manifest.definitions_file == ""
    assert (tmp_path / "proj" / ".ayder" / "plugins" / "guide2" / "skills" / "howto" / "SKILL.md").is_file()


def test_a_plugin_without_tools_or_skills_is_still_refused(tmp_path):
    plugin_dir = write_plugin(tmp_path, "empty", tools=False)
    with pytest.raises(PluginError, match=r"Missing \[tools\] definitions in plugin.toml"):
        parse_plugin_toml(plugin_dir)
