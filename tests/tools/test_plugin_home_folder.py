"""Run from the home folder, plugins are global only (2.5.13 home-folder plan).

From ``~`` the project plugin folder ``~/.ayder/plugins`` is the global folder:
``ayder plugin list`` printed each plugin twice, ``update`` walked the folder
twice, the update check named each plugin twice, and the project-plugin loader
found each one "in both global and project-local plugins".

Layer: tools, a temporary home folder whose ``.ayder/plugins`` is the global
plugins folder, plugins installed with the real installer from local folders.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_manager import (
    install_plugin_from_local,
    list_installed_plugins,
    update_plugin,
)
from ayder_cli.tools.plugin_updates import PluginUpdate, check_plugin_updates
from ayder_cli.tools.registry import create_default_registry
from tests.tools.plugin_fixtures import write_plugin

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder whose .ayder/plugins is the global plugins folder."""
    home = tmp_path / "home"
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", home / ".ayder" / "plugins")
    return home


@pytest.fixture
def source(tmp_path):
    return write_plugin(tmp_path / "src", "demo-tools", tags=("demo",))


def _bump(source):
    """The next version at the source the plugin was installed from."""
    toml = source / "plugin.toml"
    toml.write_text(toml.read_text().replace('version = "1.0.0"', 'version = "1.1.0"'))


def test_listing_from_home_shows_each_plugin_once(home, source):
    """Baseline regression: each plugin was listed twice, both as global."""
    install_plugin_from_local(source)
    listed = [(p["name"], p["scope"]) for p in list_installed_plugins(project_path=home)]
    assert listed == [("demo-tools", "global")]


def test_updating_from_home_updates_each_plugin_once(home, source):
    """Baseline regression: the one folder was walked twice."""
    install_plugin_from_local(source)
    _bump(source)
    assert update_plugin(project_path=home) == ["demo-tools"]


def test_the_update_check_from_home_names_each_plugin_once(home, source):
    """Baseline regression: one update per plugin and scope, so two."""
    install_plugin_from_local(source)
    _bump(source)
    assert check_plugin_updates(home, NOW) == [
        PluginUpdate("demo-tools", "1.0.0", "1.1.0", "global")
    ]


def test_starting_in_home_reports_no_name_conflict(home, source, loguru_caplog):
    """Baseline regression: each global plugin was skipped as a project plugin
    clashing with itself."""
    install_plugin_from_local(source)
    registry = create_default_registry(ProjectContext(str(home)))
    assert registry.project_plugins == []
    assert "Skipping project plugin" not in loguru_caplog.text


def test_a_project_elsewhere_still_has_both_scopes(home, tmp_path, source):
    """Preservation: a real project folder lists global and project plugins."""
    install_plugin_from_local(source)
    project = tmp_path / "proj"
    other = write_plugin(tmp_path / "src", "proj-tools", tags=("proj",))
    install_plugin_from_local(other, project_local=True, project_path=project)
    listed = [(p["name"], p["scope"]) for p in list_installed_plugins(project_path=project)]
    assert listed == [("demo-tools", "global"), ("proj-tools", "project")]
    registry = create_default_registry(ProjectContext(str(project)))
    assert [p.name for p in registry.project_plugins] == ["proj-tools"]


def test_a_home_reached_through_a_link_is_still_the_global_folder(home, tmp_path, source):
    """Baseline regression: a project path that resolves to home is home."""
    install_plugin_from_local(source)
    link = tmp_path / "home-link"
    link.symlink_to(home)
    listed = [p["name"] for p in list_installed_plugins(project_path=link)]
    assert listed == ["demo-tools"]
