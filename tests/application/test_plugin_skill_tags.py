"""Plugin skills follow the tags of the loop that uses them (GitHub #20, P1, U7)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ayder_cli.application import runtime_factory
from ayder_cli.core.config import Config
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from tests.conversations import conversation, history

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
        conversation=conversation([{"role": "system", "content": "s"}]),
        config=ChatLoopConfig(tool_tags=frozenset(CORE_ONLY + ["demo"])),
        callbacks=MagicMock(),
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

    assert "- plugin:demo-skill:" in _skills_section(history(app)[0]["content"])


def test_a_skills_only_plugin_is_listed_whatever_the_tags(install_global_plugins, tmp_path):
    install_global_plugins(dict(name="guide", skills=("howto",), tools=False))

    rt = _runtime(tmp_path, CORE_ONLY)

    assert "- plugin:howto (plugin:guide)" in _listed(rt.tool_registry)


# -- Agents inherit session tags across profile switches ---------------------------


def test_agent_skill_list_uses_session_tags(install_global_plugins, tmp_path):
    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.core.context import ProjectContext

    install_global_plugins(DEMO)
    main = _runtime(tmp_path, CORE_ONLY + ["demo"])

    agent = runtime_factory.create_agent_runtime(
        agent_config=AgentDefinition.parse("a.md", "Review."),
        session_tags=frozenset(CORE_ONLY + ["demo"]),
        parent_config=Config(tool_tags=CORE_ONLY),
        project_ctx=ProjectContext(str(tmp_path)),
        process_manager=MagicMock(),
        permissions={"r"},
    )

    assert "- plugin:demo-skill (plugin:demo)" in _listed(main.tool_registry)
    assert "plugin:demo-skill" in _listed(agent.tool_registry)


def test_after_a_provider_switch_skills_still_follow_the_loops_tags(
    install_global_plugins, tmp_path, monkeypatch
):
    from ayder_cli.tui import commands

    install_global_plugins(DEMO)
    rt = _runtime(tmp_path, CORE_ONLY)
    app = MagicMock()
    app.registry = rt.tool_registry
    app._agent_registry = None
    app.request_turn = lambda prepare=None, **kwargs: prepare()
    app.chat_loop = loop = ChatLoop(
        llm=MagicMock(),
        registry=rt.tool_registry,
        conversation=conversation([{"role": "system", "content": "s"}]),
        config=ChatLoopConfig(tool_tags=frozenset(CORE_ONLY + ["demo"])),
        callbacks=MagicMock(),
    )
    app.conversation = loop.conversation
    monkeypatch.setattr(commands, "load_config_for_provider", lambda provider: Config())
    monkeypatch.setattr(commands.provider_orchestrator, "create", lambda c: MagicMock())

    commands._apply_provider_switch(app, "other", MagicMock())
    assert "- plugin:demo-skill (plugin:demo)" in _listed(rt.tool_registry)

    app.chat_loop.config.tool_tags = frozenset(CORE_ONLY)

    assert "plugin:demo-skill" not in _listed(rt.tool_registry)
