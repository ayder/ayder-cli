"""The agent schema and its tool prompt are visible together at first freeze."""

import asyncio
import os
from unittest.mock import patch

import pytest

from ayder_cli.agents.tool import (
    AGENT_TOOL_DEFINITION,
    CREATE_AGENT_TOOL_DEFINITION,
    create_agent_handler,
)
from ayder_cli.core.result import ToolError
from ayder_cli.core.context_manager_factory import context_manager_factory
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tui.app import AyderApp
from tests.agents.test_catalog import CONFIG, agent_files
from tests.agents.test_integration import CALL_A, calls, role
from tests.cli_harness import make_cli_env
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit

CASES = [
    "empty",
    "outside",
    "file",
    "broken",
    "tag",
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
    names = [s["function"]["name"] for s in schemas]
    assert AGENT_TOOL_DEFINITION.system_prompt != CREATE_AGENT_TOOL_DEFINITION.system_prompt
    for definition in (AGENT_TOOL_DEFINITION, CREATE_AGENT_TOOL_DEFINITION):
        block = definition.system_prompt
        assert names.count(definition.name) == int(enabled)
        assert block and prompt.count(block) == int(enabled)
    assert "sentinel.md" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_tui_agent_visibility(tmp_path, monkeypatch, case):
    _, frozen = setup_case(tmp_path, monkeypatch, case)
    provider = ScriptedProvider([chunk("ok")])
    custom = "CUSTOM_872" if case == "custom" else None
    with patch.object(provider_orchestrator, "create", return_value=provider):
        app = AyderApp(system_prompt_override=custom)
        app.chat_loop.llm = provider
        async with app.run_test() as pilot:
            await _submit(app, pilot, "hello")
    check_pair(*frozen[0], True)
    check_pair(provider.requests[0][0]["content"], provider.schemas[0], True)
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
            tags = app.chat_loop.config.tool_tags
            check_pair(app.messages[0]["content"], app.registry.get_schemas(tags), True)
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
                app.messages[0]["content"], app.registry.get_schemas(tags), True
            )


async def wait_for_child(app, pilot, number):
    registry = app._agent_registry
    await asyncio.wait_for(registry._runs[number].done_event.wait(), 5)
    await _settle(app, pilot)


def agent_app(main, **kwargs):
    app = AyderApp(**kwargs)
    app.chat_loop.llm = main
    return app


@pytest.mark.asyncio
async def test_model_skill_and_nudge_keep_provider_block(tmp_path, monkeypatch):
    from tests.tools.test_skill_tool import _write_skill

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    _write_skill(env.work, "alpha")
    env.cfg.write_text(env.cfg.read_text().replace("[app]", '[app]\nskills=["alpha"]'))
    main = ScriptedProvider(
        [calls(CALL_A)],
        [calls(("skill", {"action": "load", "name": "alpha"}))],
        [calls(CALL_A)],
        [chunk("ack")],
    )
    child = ScriptedProvider([RuntimeError("auth 401")], [chunk("unexpected")])
    with patch.object(
        provider_orchestrator, "create", side_effect=[main, child, child]
    ):
        app = agent_app(main)
        async with app.run_test() as pilot:
            before = app._agent_registry.current_generation
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            assert app._agent_registry.current_generation > before
            assert child.calls == 1
            for i in (1, 3):
                assert "auth 401" in main.requests[i][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line", ["/help", "/agent a inspect", "retry", "!echo hi", "!broken"]
)
async def test_user_input_clears_provider_block(tmp_path, monkeypatch, line):
    env, _ = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([RuntimeError("auth 401")], [chunk("fixed")])
    with patch.object(
        provider_orchestrator, "create", side_effect=[main, child, child]
    ):
        app = agent_app(main, permissions={"r", "x"})
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            reg = app._agent_registry
            handler = create_agent_handler(reg)
            assert isinstance(await asyncio.to_thread(handler, **CALL_A[1]), ToolError)
            if line == "!broken":
                shell = tmp_path / "bash"
                shell.write_text("#!/no/such/interpreter\n")
                shell.chmod(0o700)
                monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
            n = main.calls
            await _submit(app, pilot, line)
            if line == "!broken":
                assert main.calls == n and "broken" in app.messages[-1]["content"]
            if not line.startswith("/agent"):
                response = await asyncio.to_thread(handler, **CALL_A[1])
                assert "run #2" in response
            assert len(reg.snapshot()) == 2
            await wait_for_child(app, pilot, 2)
            assert reg.read_result(2)["result"] == "fixed"


@pytest.mark.asyncio
async def test_refused_box_picker_and_nudge(tmp_path, monkeypatch):
    from ayder_cli.tui.screens import AgentListScreen
    from ayder_cli.tui.widgets import AgentBox
    from tests.agents.test_integration import report

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([calls(report())], [chunk("cannot proceed")])
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = agent_app(main)
        async with app.run_test(size=(120, 50)) as pilot:
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            box = app.query_one(AgentBox)
            assert "refused" in str(box.content) and box.has_class("-error")
            await _command(app, pilot, "/agent")
            assert isinstance(app.screen, AgentListScreen)
            shown = app.screen._render_list().plain
            assert "✗ a" in shown and "refused" in shown
            assert main.calls == 1 and not app._agent_registry.pending_nudge()


@pytest.mark.asyncio
async def test_plugin_switch_affects_next_agent_only(
    tmp_path, monkeypatch, install_global_plugins
):
    from tests.agents.test_integration import READ, offered
    from tests.loops.turn_fakes import Stall

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    install_global_plugins(
        dict(
            name="demo",
            tags=("demo",),
            skills=("demo-skill",),
            system_prompt="DEMO_BLOCK",
        )
    )
    role(env.work / ".ayder/agents", 'provider="remote"')
    (env.work / "README.md").write_text("content")
    stall = Stall()
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([stall, calls(READ)], [chunk("first")], [chunk("second")])
    with patch.object(
        provider_orchestrator, "create", side_effect=[main, child, child]
    ):
        app = agent_app(main)
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            try:
                await asyncio.wait_for(stall.entered.wait(), 5)
                assert "demo" in app.chat_loop.config.tool_tags
                await _command(app, pilot, "/plugin demo")
                assert "demo" not in app.chat_loop.config.tool_tags
            finally:
                stall.release.set()
            await wait_for_child(app, pilot, 1)
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 2)
    assert child.models == ["R"] * 3
    for i, enabled in enumerate([True, True, False]):
        assert ("demo_tool" in offered(child, i)) is enabled
        prompt = child.requests[i][0]["content"]
        for marker in ("DEMO_BLOCK", "plugin:demo-skill"):
            assert (marker in prompt) is enabled


@pytest.mark.asyncio
async def test_report_survives_metadata_only_tags(tmp_path, monkeypatch):
    from tests.agents.test_integration import offered, report

    env, _ = setup_case(tmp_path, monkeypatch, "file")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([calls(report(reason="no edits"))], [chunk("cannot edit")])
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = agent_app(main)
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            assert app._agent_registry.read_result(1)["status"] == "refused"
    for i in range(2):
        assert "report_outcome" in offered(child, i)


@pytest.mark.asyncio
async def test_main_model_switch_leaves_agent_on_profile(tmp_path, monkeypatch):
    import json

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([chunk("review complete")])
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = agent_app(main)
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/model M2")
            assert app.chat_loop.config.model == "M2"
            handler = create_agent_handler(app._agent_registry)
            rows = json.loads(await asyncio.to_thread(handler, action="list"))["agents"]
            assert next(row for row in rows if row["name"] == "a")["model"] == "L"
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            assert child.models == ["L"]


@pytest.mark.asyncio
async def test_allow_warning_tracks_main_plugin_tags(
    tmp_path, monkeypatch, install_global_plugins
):
    import json

    from tests.agents.test_integration import offered

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    install_global_plugins(dict(name="demo", tags=("demo",)))
    role(env.work / ".ayder/agents", 'tools=["demo_*"]')
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([chunk("review complete")])
    with patch.object(
        provider_orchestrator, "create", side_effect=[main, child, child]
    ):
        app = agent_app(main)
        async with app.run_test() as pilot:
            handler = create_agent_handler(app._agent_registry)
            for index, disabled in enumerate((True, False)):
                await _command(app, pilot, "/plugin demo")
                rows = json.loads(await asyncio.to_thread(handler, action="list"))[
                    "agents"
                ]
                row = next(row for row in rows if row["name"] == "a")
                reply = await asyncio.to_thread(handler, **CALL_A[1])
                await wait_for_child(app, pilot, index + 1)
                assert app._agent_registry.read_result(index + 1)["status"] == "done"
                assert ("demo_tool" in offered(child, index)) is not disabled
                assert ("demo_*" in str(row.get("warnings", []))) is disabled
                assert ("demo_*" in reply) is disabled


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [False, True])
async def test_live_write_toggle(tmp_path, monkeypatch, grant):
    from tests.agents.test_integration import DENIAL, tool_results, write
    from tests.loops.turn_fakes import Stall

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider([chunk("ack")])
    stall = Stall()
    child = ScriptedProvider(
        [calls(write("first"))],
        [stall, calls(write("second"))],
        [chunk("review complete")],
    )
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = agent_app(main, permissions={"r"} if grant else {"r", "w"})
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            try:
                await asyncio.wait_for(stall.entered.wait(), 5)
                await _command(app, pilot, "/permission")
                await pilot.press("down", "space", "escape")
                await pilot.pause()
                assert ("w" in app.chat_loop.config.permissions) is grant
            finally:
                stall.release.set()
            await wait_for_child(app, pilot, 1)
            assert app._pending_confirmation is None
            assert (env.work / "first").exists() is not grant
            assert (env.work / "second").exists() is grant
            assert (tool_results(child)[0] == DENIAL) is grant
            assert (tool_results(child, 2)[-1] == DENIAL) is not grant
            assert app._agent_registry.read_result(1)["permission_denied"] == [
                "file_editor (w)"
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("disable", [False, True])
async def test_execute_grant_changes_next_start(
    tmp_path, monkeypatch, install_global_plugins, disable
):
    from ayder_cli.prompts import agent_permission_block
    from tests.agents.test_integration import READ, offered
    from tests.loops.turn_fakes import Stall

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    env.cfg.write_text(
        env.cfg.read_text().replace("[app]", "[app]\nmax_concurrent_agents=1")
    )
    install_global_plugins(dict(name="demo", tags=("demo",)))
    for name in ("a", "b"):
        role(env.work / ".ayder/agents", name=name)
    (env.work / "README.md").write_text("content")
    stall = Stall()
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([stall, calls(READ)], [chunk("first")], [chunk("second")])
    with patch.object(
        provider_orchestrator, "create", side_effect=[main, child, child]
    ):
        app = agent_app(main, permissions={"r"})
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            try:
                await asyncio.wait_for(stall.entered.wait(), 5)
                handler = create_agent_handler(app._agent_registry)
                reply = await asyncio.to_thread(
                    handler, action="call", name="b", task="inspect"
                )
                assert "run #2" in reply
                assert app._agent_registry.read_result(2)["status"] == "queued"
                await _command(app, pilot, "/permission")
                await pilot.press("down", "down", "space", "escape")
                await pilot.pause()
                assert "x" in app.chat_loop.config.permissions
                if disable:
                    await _command(app, pilot, "/plugin demo")
            finally:
                stall.release.set()
            await wait_for_child(app, pilot, 2)
    for i in (0, 1):
        assert "bash" not in offered(child, i)
        assert "demo_tool" in offered(child, i)
    assert "bash" in offered(child, 2)
    assert ("demo_tool" in offered(child, 2)) is not disable

    initial = ["readOnly", "noExecute", "noHttp"]
    assert ", ".join(initial) in reply
    assert agent_permission_block(initial) in child.requests[0][0]["content"]
    assert (
        agent_permission_block(["readOnly", "noHttp"])
        in child.requests[2][0]["content"]
    )
    assert "noExecute" not in child.requests[2][0]["content"]


@pytest.mark.asyncio
async def test_picker_and_call_toml_position(tmp_path, monkeypatch):
    from tests.agents.test_definition import BAD_TOML

    env, _ = setup_case(tmp_path, monkeypatch, "empty")
    agent_files(env.work, bad=BAD_TOML)
    main = ScriptedProvider([chunk("ack")])
    with patch.object(provider_orchestrator, "create", return_value=main):
        app = agent_app(main)
        async with app.run_test() as pilot:
            await _command(app, pilot, "/agent")
            shown = app.screen._render_list().plain
            registry = app._agent_registry
            refusal = await asyncio.to_thread(
                create_agent_handler(registry), action="call", name="bad", task="inspect"
            )
            assert isinstance(refusal, ToolError) and refusal.category == "validation"
            assert refusal in shown and "bad.md" in refusal
            assert "line 4" in refusal and "Invalid value" in refusal
            assert "PRIVATE" not in shown and not registry.snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "save,write,approve",
    [
        (True, False, False),
        (True, False, True),
        ("true", False, False),
        ("true", False, True),
        (True, True, None),
        (None, False, None),
        (False, False, None),
        ("false", False, None),
    ],
)
async def test_create_save_confirmation(tmp_path, monkeypatch, save, write, approve):
    from ayder_cli.tui.screens import CLIConfirmScreen
    from ayder_cli.tui.widgets import _SubmitTextArea
    from tests.agents.test_integration import CREATION

    env, _ = setup_case(tmp_path, monkeypatch, "tag")
    path = env.work / ".ayder/agents/a.md"
    args = CREATION if save is None else CREATION | {"save": save}
    main = ScriptedProvider([calls(("create_agent", args))], [chunk("ack")])
    with patch.object(provider_orchestrator, "create", return_value=main):
        app = agent_app(main, permissions={"r", "w"} if write else {"r"})
        async with app.run_test(size=(120, 50)) as pilot:
            box = app.query_one("#chat-input", _SubmitTextArea)
            box.focus()
            await pilot.pause()
            box.text = "inspect"
            await pilot.press("enter")
            for _ in range(100):
                await pilot.pause()
                if isinstance(app.screen, CLIConfirmScreen) or main.calls >= 2:
                    break
            rows = app._agent_registry.list_agents
            assert isinstance(app.screen, CLIConfirmScreen) is (approve is not None)
            if approve is not None:
                assert not rows() and not path.exists()
                if not approve:
                    await pilot.press("down")
                await pilot.press("enter")
            await _settle(app, pilot)
            saved = save in (True, "true") and approve is not False
            expected = "project" if saved else "session"
            assert [r["source"] for r in rows()] == (
                [] if approve is False else [expected]
            )
            assert path.exists() is saved


@pytest.mark.asyncio
async def test_user_appears_during_save_confirmation(tmp_path, monkeypatch):
    from ayder_cli.tui.screens import CLIConfirmScreen
    from ayder_cli.tui.widgets import _SubmitTextArea
    from tests.agents.test_integration import CREATION, tool_results

    env, _ = setup_case(tmp_path, monkeypatch, "tag")
    main = ScriptedProvider(
        [calls(("create_agent", CREATION | {"save": True}))], [chunk("ack")]
    )
    with patch.object(provider_orchestrator, "create", return_value=main):
        app = agent_app(main, permissions={"r"})
        async with app.run_test(size=(120, 50)) as pilot:
            box = app.query_one("#chat-input", _SubmitTextArea)
            box.focus()
            await pilot.pause()
            box.text = "inspect"
            await pilot.press("enter")
            while not isinstance(app.screen, CLIConfirmScreen):
                assert main.calls < 2
                await pilot.pause()
            role(env.home / ".ayder/agents")
            await pilot.press("enter")
            await _settle(app, pilot)
            assert not (env.work / ".ayder/agents/a.md").exists()
            assert "user" in tool_results(main)[0]


@pytest.mark.asyncio
async def test_picker_name_uses_current_layer(tmp_path, monkeypatch):
    from ayder_cli.tui.widgets import _SubmitTextArea

    env, _ = setup_case(tmp_path, monkeypatch, "default")
    agent_files(env.home, r="USER_ROLE")
    main = ScriptedProvider([chunk("ok")])
    child = ScriptedProvider([chunk("reviewed")])
    with patch.object(provider_orchestrator, "create", side_effect=[main, child]):
        app = agent_app(main)
        async with app.run_test(size=(120, 50)) as pilot:
            app._handle_command("/agent")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            box = app.query_one("#chat-input", _SubmitTextArea)
            assert box.text == "/agent r "
            (env.work / ".ayder/agents/r.md").unlink()
            box.text += "inspect"
            await pilot.press("enter")
            await wait_for_child(app, pilot, 1)
            assert "USER_ROLE" in child.requests[0][0]["content"]


@pytest.mark.asyncio
async def test_empty_pair_survives_rebuild(tmp_path, monkeypatch, install_global_plugins):
    from tests.tui.test_plugin_toggle_skills import DEMO

    install_global_plugins(DEMO)
    env, frozen = setup_case(tmp_path, monkeypatch, "empty")
    env.cfg.write_text(env.cfg.read_text().replace('["core","metadata"]', '["metadata"]'))
    main = ScriptedProvider([chunk("ok")])
    with patch.object(provider_orchestrator, "create", return_value=main):
        app = agent_app(main)
        async with app.run_test() as pilot:
            check_pair(*frozen[0], True)
            for command in ("/model updated", "/plugin demo"):
                count = len(frozen)
                await _command(app, pilot, command)
                assert len(frozen) > count
                for freeze in frozen[count:]:
                    check_pair(*freeze, True)
                assert app.messages[0]["content"] == frozen[-1][0]
            assert app.model == "updated"
            await _submit(app, pilot, "hello")
    check_pair(main.requests[0][0]["content"], main.schemas[0], True)
