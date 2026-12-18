"""The agent schema and its tool prompt are visible together at first freeze."""

from unittest.mock import patch

import pytest

from ayder_cli.agents.tool import AGENT_TOOL_DEFINITION
from ayder_cli.core.context_manager_factory import context_manager_factory
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tui.app import AyderApp
from tests.agents.test_catalog import CONFIG, agent_files
from tests.cli_harness import make_cli_env
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.tui.test_plugin_toggle_skills import _command, _submit

CASES = [
    "empty",
    "outside",
    "file",
    "broken",
    "tag",
    "flag",
    "unfiltered",
    "default",
    "custom",
]


def setup_case(tmp_path, monkeypatch, case):
    env = make_cli_env(tmp_path)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.chdir(env.work)
    monkeypatch.setattr("ayder_cli.core.config.CONFIG_PATH", env.cfg)
    monkeypatch.setattr("ayder_cli.core.config.CONFIG_DIR", env.cfg.parent)
    tags = {
        "file": '["metadata"]',
        "broken": '["metadata"]',
        "tag": '["core","agents"]',
        "unfiltered": "[]",
    }.get(case, '["core","metadata"]')
    env.cfg.write_text(
        CONFIG.replace("[app]", f'[app]\ntool_tags={tags}\nprompt="STANDARD"')
        + "\n[retry]\nenabled=false\n"
    )
    if case == "outside":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "sentinel.md").touch()
        (env.work / ".ayder").mkdir()
        (env.work / ".ayder/agents").symlink_to(outside)
    elif case in ("file", "custom", "default"):
        agent_files(env.work, r="ROLE_284")
    elif case == "broken":
        agent_files(env.work, bad="---\n")
    frozen = []
    create = context_manager_factory.create

    def record(cfg):
        manager = create(cfg)
        freeze = manager.freeze_system_prompt

        def capture(prompt, schemas):
            frozen.append((prompt, schemas))
            return freeze(prompt, schemas)

        manager.freeze_system_prompt = capture
        return manager

    monkeypatch.setattr(context_manager_factory, "create", record)
    return env, frozen


def check_pair(prompt, schemas, enabled):
    block = AGENT_TOOL_DEFINITION.system_prompt
    names = [s["function"]["name"] for s in schemas]
    assert names.count("agent") == int(enabled)
    assert block and prompt.count(block) == int(enabled)
    assert "sentinel.md" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_tui_agent_visibility(tmp_path, monkeypatch, case):
    _, frozen = setup_case(tmp_path, monkeypatch, case)
    provider = ScriptedProvider([chunk("ok")])
    custom = "CUSTOM_872" if case == "custom" else None
    with patch.object(provider_orchestrator, "create", return_value=provider):
        app = AyderApp(agent_mode=case == "flag", system_prompt_override=custom)
        app.chat_loop.llm = provider
        async with app.run_test() as pilot:
            await _submit(app, pilot, "hello")
    enabled = case not in ("empty", "outside")
    check_pair(*frozen[0], enabled)
    check_pair(provider.requests[0][0]["content"], provider.schemas[0], enabled)
    if custom:
        assert frozen[0][0].startswith(custom)


@pytest.mark.asyncio
async def test_late_file_dispatch(tmp_path, monkeypatch):
    env, _ = setup_case(tmp_path, monkeypatch, "empty")
    main = ScriptedProvider([chunk("acknowledged")])
    child = ScriptedProvider([chunk("late result")])
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = AyderApp()
        app.chat_loop.llm = main
        async with app.run_test(size=(120, 50)) as pilot:
            agent_files(env.work, r="LATE_452")
            await _command(app, pilot, "/agent list")
            text = " ".join(s.text for s in app.screen._compositor.render_strips())
            assert "r — idle" in text
            await _command(app, pilot, "/agent r inspect")
            for _ in range(100):
                await pilot.pause()
                if (
                    app._agent_registry.snapshot()
                    and app._agent_registry.snapshot()[0]["status"] == "done"
                ):
                    break
            assert "LATE_452" in str(child.requests)
            assert "late result" in app._agent_registry.read_result(1)["result"]
            tags = app.chat_loop.config.tool_tags
            check_pair(
                app.messages[0]["content"], app.registry.get_schemas(tags), False
            )
