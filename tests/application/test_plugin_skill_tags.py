"""Plugin skills follow the tags of the loop that uses them (GitHub #20, P1, U7)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ayder_cli.application import runtime_factory
from ayder_cli.core.config import Config
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp

DEMO = dict(name="demo", tags=("demo",), skills=("demo-skill",))
CORE_ONLY = ["core", "metadata"]


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda cfg: MagicMock())


def _runtime(project, tags):
    return runtime_factory.create_runtime(config=Config(tool_tags=tags), project_root=str(project))


def _skills_section(prompt: str) -> str:
    return prompt.split("### Skills\n", 1)[1] if "### Skills\n" in prompt else ""


def _listed(registry) -> str:
    return str(registry.execute("skill", {"action": "list"}))


def test_without_the_plugins_tag_its_skill_is_hidden(install_global_plugins, tmp_path):
    install_global_plugins(DEMO)

    rt = _runtime(tmp_path, CORE_ONLY)

    assert "plugin:demo-skill" not in _skills_section(rt.system_prompt)
    assert "plugin:demo-skill" not in rt.tool_registry.get_system_prompts(frozenset(CORE_ONLY))
    assert "plugin:demo-skill" in rt.tool_registry.get_system_prompts(frozenset(CORE_ONLY + ["demo"]))
    assert "plugin:demo-skill" not in _listed(rt.tool_registry)
    loaded = rt.tool_registry.execute("skill", {"action": "load", "name": "plugin:demo-skill"})
    assert str(loaded).startswith("Unknown or disabled skill: 'plugin:demo-skill'.")


def test_the_skill_tool_follows_the_chat_loops_tags(install_global_plugins, tmp_path):
    install_global_plugins(DEMO)
    rt = _runtime(tmp_path, CORE_ONLY)
    loop = ChatLoop(
        llm=MagicMock(),
        registry=rt.tool_registry,
        messages=[{"role": "system", "content": "s"}],
        config=ChatLoopConfig(tool_tags=frozenset(CORE_ONLY + ["demo"])),
        callbacks=MagicMock(),
        context_manager=MagicMock(),
    )
    assert "- plugin:demo-skill (plugin:demo)" in _listed(rt.tool_registry)

    loop.config.tool_tags = frozenset(CORE_ONLY)

    assert "plugin:demo-skill" not in _listed(rt.tool_registry)


def test_the_first_prompt_lists_an_installed_plugins_skill(
    install_global_plugins, monkeypatch, tmp_path
):
    install_global_plugins(DEMO)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=CORE_ONLY))

    app = AyderApp(model="test", provider="test")

    assert "- plugin:demo-skill:" in _skills_section(app.messages[0]["content"])


def test_a_skills_only_plugin_is_listed_whatever_the_tags(install_global_plugins, tmp_path):
    install_global_plugins(dict(name="guide", skills=("howto",), tools=False))

    rt = _runtime(tmp_path, CORE_ONLY)

    assert "- plugin:howto (plugin:guide)" in _listed(rt.tool_registry)
