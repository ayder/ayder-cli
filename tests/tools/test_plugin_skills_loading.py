"""Plugins that ship skills: loading, recording and clashes (GitHub #20)."""

from __future__ import annotations

import pytest

from ayder_cli.tools import plugin_manager
from ayder_cli.tools.plugin_manager import (
    PluginError,
    discover_global_plugins,
    global_plugins,
    install_plugin_from_local,
    parse_plugin_toml,
)
from tests.tools.plugin_fixtures import tool_name, write_plugin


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


# -- Recording loaded plugins and rejecting skill clashes (step 4) -------------


def _project_registry(project):
    from ayder_cli.core.context import ProjectContext
    from ayder_cli.tools.registry import create_default_registry

    return create_default_registry(ProjectContext(str(project)))


def _project_plugins_dir(project):
    return project / ".ayder" / "plugins"


def test_a_global_plugin_whose_skill_another_provides_is_not_loaded(global_dir):
    write_plugin(global_dir, "a", tags=("web",), skills=("browser",))
    write_plugin(global_dir, "b", tags=("web2",), skills=("browser",))

    defs, handlers = discover_global_plugins()

    assert [td.name for td in defs] == [tool_name("a")]
    assert tool_name("b") not in handlers


def test_a_project_plugin_whose_skill_a_global_one_provides_is_not_loaded(
    global_dir, tmp_path, restore_tool_tables
):
    write_plugin(global_dir, "a", tags=("web",), skills=("browser",))
    project = tmp_path / "proj"
    write_plugin(_project_plugins_dir(project), "p", tags=("web2",), skills=("browser",))
    discover_global_plugins()

    reg = _project_registry(project)

    assert tool_name("p") not in reg.get_registered_tools()


def test_only_loaded_plugins_are_recorded(global_dir, tmp_path, restore_tool_tables):
    write_plugin(global_dir, "good", tags=("web",), skills=("browser",))
    write_plugin(global_dir, "broken", tags=("x",), skills=("other",), raises=True)
    project = tmp_path / "proj"
    write_plugin(_project_plugins_dir(project), "pgood", tags=("docs",), skills=("guide",))
    write_plugin(_project_plugins_dir(project), "good", tags=("dup",), skills=("dupskill",))
    discover_global_plugins()

    reg = _project_registry(project)

    recorded = [(p.name, p.tags, p.has_tools, [s.name for s in p.skills]) for p in global_plugins()]
    assert recorded == [("good", frozenset({"web"}), True, ["plugin:browser"])]
    assert [(p.name, p.root, [s.layer for s in p.skills]) for p in reg.project_plugins] == [
        ("pgood", _project_plugins_dir(project) / "pgood", ["plugin:pgood"])
    ]


def test_a_second_registry_for_the_project_loads_its_plugins_again(
    global_dir, tmp_path, restore_tool_tables
):
    project = tmp_path / "proj"
    write_plugin(_project_plugins_dir(project), "p", tags=("docs",), skills=("guide",))
    discover_global_plugins()

    assert tool_name("p") in _project_registry(project).get_registered_tools()
    assert tool_name("p") in _project_registry(project).get_registered_tools()


def test_the_rejection_names_both_plugins_and_the_skill(global_dir, loguru_caplog):
    write_plugin(global_dir, "a", tags=("web",), skills=("browser",))
    write_plugin(global_dir, "b", tags=("web2",), skills=("browser",))

    discover_global_plugins()

    warnings = loguru_caplog.at_level("WARNING").text
    assert "'b'" in warnings and "'a'" in warnings and "plugin:browser" in warnings


@pytest.mark.parametrize("scope", ["global", "project"])
@pytest.mark.parametrize("reserved", ["agent", "create_agent", "report_outcome"])
def test_reserved_agent_tool_skips_entire_plugin(
    tmp_path, global_dir, restore_tool_tables, loguru_caplog, scope, reserved
):
    root = global_dir if scope == "global" else _project_plugins_dir(tmp_path)
    bad = write_plugin(root, "bad", tags=("bad",), skills=("hidden",))
    module = bad / "bad_defs.py"
    module.write_text(
        module.read_text()
        + "\nfrom dataclasses import replace\n"
        + f"TOOL_DEFINITIONS += (replace(TOOL_DEFINITIONS[0], name={reserved!r}),)\n"
    )
    write_plugin(root, "good", tags=("good",), skills=("visible",))
    if scope == "global":
        definitions, handlers = discover_global_plugins()
        names = {td.name for td in definitions}
        assert names == set(handlers)
        plugins = global_plugins()
    else:
        registry = _project_registry(tmp_path)
        names = set(registry.get_registered_tools())
        plugins = registry.project_plugins
    assert names.isdisjoint({"bad_tool", reserved})
    assert "good_tool" in names
    assert [p.name for p in plugins] == ["good"]
    assert [s.name for s in plugins[0].skills] == ["plugin:visible"]
    assert any(
        "bad" in record["message"]
        and record["exception"]
        and reserved in str(record["exception"].value)
        for record in loguru_caplog.at_level("WARNING").records
    )
