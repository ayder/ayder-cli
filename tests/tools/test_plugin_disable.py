"""A disabled plugin is not loaded (2.5.13 plugin-disable plan, step 1).

Every installed plugin was loaded at start; the only way to stop one was to
uninstall it. ``set_plugin_disabled`` records ``"disabled": true`` in the
plugin's plugins.json entry, and discovery skips it.

Layer: tools, plugins installed with the real installer from local folders,
``GLOBAL_PLUGINS_DIR`` and a project in a temporary folder.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_manager import (
    PluginError,
    discover_global_plugins,
    global_plugins,
    install_plugin_from_local,
    read_plugins_json,
    update_plugin,
)
from ayder_cli.tools.registry import create_default_registry
from tests.tools.plugin_fixtures import record_install, tool_name, write_plugin


@pytest.fixture
def global_dir(tmp_path, monkeypatch):
    plugins = tmp_path / "global"
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", plugins)
    return plugins


@pytest.fixture
def source(tmp_path):
    return write_plugin(tmp_path / "src", "demo-tools", tags=("demo",), skills=("demo",))


def set_plugin_disabled(*args, **kwargs):
    """Imported per call: the baseline tests run without it."""
    return plugin_manager.set_plugin_disabled(*args, **kwargs)


def _disable_by_record(plugins_dir, source):
    """Mark demo-tools disabled in plugins.json, as `ayder plugin disable` does."""
    record_install(plugins_dir, "demo-tools", version="1.0.0", source=str(source), disabled=True)


def _loaded_tools() -> list[str]:
    definitions, _ = discover_global_plugins()
    return [d.name for d in definitions]


def test_a_disabled_global_plugin_is_not_loaded(global_dir, source):
    """Baseline regression: every installed plugin was loaded."""
    install_plugin_from_local(source)
    _disable_by_record(global_dir, source)
    assert _loaded_tools() == []
    assert global_plugins() == []


def test_disable_records_the_flag(global_dir, source):
    """New interface."""
    install_plugin_from_local(source)
    assert set_plugin_disabled("demo-tools", True) is True
    assert read_plugins_json(global_dir)["plugins"]["demo-tools"]["disabled"] is True
    assert _loaded_tools() == []


def test_a_disabled_project_plugin_is_not_loaded(global_dir, source, tmp_path):
    """Baseline regression: the project loader registered it."""
    project = tmp_path / "proj"
    install_plugin_from_local(source, project_local=True, project_path=project)
    _disable_by_record(project / ".ayder" / "plugins", source)
    registry = create_default_registry(ProjectContext(str(project)))
    assert tool_name("demo-tools") not in registry.get_registered_tools()
    assert registry.project_plugins == []


def test_enabling_loads_it_again(global_dir, source):
    """New interface: enable undoes disable."""
    install_plugin_from_local(source)
    set_plugin_disabled("demo-tools", True)
    assert set_plugin_disabled("demo-tools", False) is True
    assert _loaded_tools() == [tool_name("demo-tools")]
    assert [p.name for p in global_plugins()] == ["demo-tools"]


def test_a_repeated_switch_changes_nothing(global_dir, source):
    """New interface: disabling twice reports no change."""
    install_plugin_from_local(source)
    set_plugin_disabled("demo-tools", True)
    assert set_plugin_disabled("demo-tools", True) is False


def test_reinstalling_or_updating_keeps_it_disabled(global_dir, source):
    """New interface: install --force and update keep the flag."""
    install_plugin_from_local(source)
    set_plugin_disabled("demo-tools", True)
    install_plugin_from_local(source, force=True)
    assert read_plugins_json(global_dir)["plugins"]["demo-tools"]["disabled"] is True
    update_plugin("demo-tools")
    assert read_plugins_json(global_dir)["plugins"]["demo-tools"]["disabled"] is True
    assert _loaded_tools() == []


def test_an_unknown_plugin_is_not_found(global_dir):
    """New interface."""
    with pytest.raises(PluginError, match="Plugin 'nope' not found"):
        set_plugin_disabled("nope", True)


# -- Hand-edited plugins.json (review 2, m2) -----------------------------------


@pytest.mark.parametrize("text", ["[]", "null", '"x"'])
def test_a_plugins_json_that_is_not_an_object_still_loads_the_plugins(global_dir, source, text):
    """Baseline regression: is_disabled raised TypeError and no global plugin loaded."""
    install_plugin_from_local(source)
    (global_dir / "plugins.json").write_text(text)
    assert _loaded_tools() == [tool_name("demo-tools")]


def test_a_project_plugins_json_that_is_not_an_object_still_starts(global_dir, source, tmp_path):
    """Baseline regression: create_default_registry raised TypeError."""
    project = tmp_path / "proj"
    install_plugin_from_local(source, project_local=True, project_path=project)
    (project / ".ayder" / "plugins" / "plugins.json").write_text("[]")
    registry = create_default_registry(ProjectContext(str(project)))
    assert [p.name for p in registry.project_plugins] == ["demo-tools"]
