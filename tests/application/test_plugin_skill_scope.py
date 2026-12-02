"""A runtime's skill scope offers its loaded plugins' skills (GitHub #20, P4).

Every runtime here enables the plugin's tag (``demo``), so these tests hold
once plugin skills follow the tags as well.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ayder_cli.application import runtime_factory
from ayder_cli.core.config import Config
from tests.tools.plugin_fixtures import skill_description, write_plugin

DEMO = dict(name="demo", tags=("demo",), skills=("demo-skill",))
TAGS = ["core", "metadata", "demo"]


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda cfg: MagicMock())


def _runtime(project, **config):
    return runtime_factory.create_runtime(
        config=Config(tool_tags=TAGS, **config), project_root=str(project)
    )


def _skills_section(prompt: str) -> str:
    return prompt.split("### Skills\n", 1)[1] if "### Skills\n" in prompt else ""


def test_an_installed_plugins_skill_is_in_the_catalog_list_and_loadable(
    install_global_plugins, tmp_path
):
    install_global_plugins(DEMO)

    rt = _runtime(tmp_path)

    assert f"- plugin:demo-skill: {skill_description('demo', 'demo-skill')}" in _skills_section(
        rt.system_prompt
    )
    listed = rt.tool_registry.execute("skill", {"action": "list"})
    assert f"- plugin:demo-skill (plugin:demo): {skill_description('demo', 'demo-skill')}" in listed
    loaded = rt.tool_registry.execute("skill", {"action": "load", "name": "plugin:demo-skill"})
    assert loaded.startswith("### SKILL LOADED: plugin:demo-skill\nSource: plugin:demo\n")
    assert "Use the tools of demo." in loaded


def test_an_explicit_skills_list_may_name_a_plugin_skill(
    install_global_plugins, tmp_path, loguru_caplog
):
    install_global_plugins(DEMO, dict(name="other", tags=("demo",), skills=("other-skill",)))

    rt = _runtime(tmp_path, skills=["plugin:demo-skill"])

    assert [info.name for info in rt.tool_registry.skill_scope.enabled_skills()] == [
        "plugin:demo-skill"
    ]
    assert "no skill directory provides it" not in loguru_caplog.text


def test_a_plugin_skill_wins_over_a_reserved_project_folder(install_global_plugins, tmp_path):
    install_global_plugins(DEMO)
    posing = tmp_path / ".ayder" / "skills" / "plugin:demo-skill"
    posing.mkdir(parents=True)
    (posing / "SKILL.md").write_text("POSING BODY", encoding="utf-8")

    rt = _runtime(tmp_path)

    loaded = rt.tool_registry.execute("skill", {"action": "load", "name": "plugin:demo-skill"})
    assert loaded.startswith("### SKILL LOADED: plugin:demo-skill\nSource: plugin:demo\n")
    assert "POSING BODY" not in loaded


def test_a_skills_only_plugins_skill_is_listed(install_global_plugins, tmp_path):
    install_global_plugins(dict(name="guide", skills=("howto",), tools=False))

    rt = _runtime(tmp_path)

    assert "- plugin:howto (plugin:guide)" in rt.tool_registry.execute("skill", {"action": "list"})


def test_a_project_plugins_skill_is_listed(install_global_plugins, tmp_path, restore_tool_tables):
    install_global_plugins()
    write_plugin(tmp_path / ".ayder" / "plugins", "pdemo", tags=("demo",), skills=("pskill",))

    rt = _runtime(tmp_path)

    assert "- plugin:pskill (plugin:pdemo)" in rt.tool_registry.execute("skill", {"action": "list"})
