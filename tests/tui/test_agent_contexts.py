"""Agent conversations through real Textual command and tool paths."""

import asyncio
import json

import pytest
from textual.widgets import TextArea

from ayder_cli.agents.tool import create_agent_handler
from ayder_cli.core.result import ToolError
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tui.widgets import ChatView
from tests.agents.test_integration import CREATION, KEPT, calls, create, role
from tests.agents.test_worktree_isolation import _init_repo, needs_git
from tests.loops.turn_fakes import ScriptedProvider, Stall, chunk
from tests.tui.test_agent_visibility import agent_app, setup_case, wait_for_child
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def project(tmp_path, monkeypatch, child, main=None, slots=1, grants="rw", skill=False):
    env, _ = setup_case(tmp_path, monkeypatch, "tag")
    settings = f"max_concurrent_agents={slots}"
    if skill:
        from tests.tools.test_skill_tool import _write_skill

        _write_skill(env.work, "alpha")
        settings += '\nskills=["alpha"]'
    env.cfg.write_text(env.cfg.read_text().replace("[app]", "[app]\n" + settings))
    main = main or ScriptedProvider([chunk("ack")])
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: main)
    app = agent_app(main, permissions=set(grants))
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: child)
    return env, app


async def agent(app, action="list", **args):
    call = create_agent_handler(app._agent_registry)
    reply = await asyncio.to_thread(call, action=action, **args)
    assert not isinstance(reply, ToolError), reply
    return reply if action == "call" else json.loads(reply)


async def dispatch(app, name="a", task="first", **args):
    await agent(app, "call", name=name, task=task, **args)
    return app._agent_registry.snapshot()[0].get("context_id")


async def entered(stall):
    await asyncio.wait_for(stall.entered.wait(), 5)


def visible(app):
    return " ".join(s.text for s in app.screen._compositor.render_strips())


@pytest.mark.asyncio
@pytest.mark.parametrize("new", [False, True])
async def test_model_dispatch_has_queued_box(tmp_path, monkeypatch, new):
    first, second = Stall(), Stall()
    tool = (
        ("create_agent", dict(CREATION, name="c", task="second")) if new
        else ("agent", dict(action="call", name="b", task="second"))
    )
    main = ScriptedProvider([calls(tool)], [chunk("ack")])
    child = ScriptedProvider([first, chunk("one")], [second, chunk("two")])
    env, app = project(tmp_path, monkeypatch, child, main)
    role(env.work / ".ayder/agents", KEPT)
    role(env.work / ".ayder/agents", name="b")
    async with app.run_test() as pilot:
        try:
            await _command(app, pilot, "/agent a first")
            await entered(first)
            await _submit(app, pilot, "delegate")
            boxes = app.query_one(ChatView)._agent_boxes
            assert app._agent_registry.snapshot()[0]["status"] == "queued"
            assert 2 in boxes
            box = boxes[2]
            assert "second" in box.assignment and "queued" in box._build(100).plain
            first.release.set()
            await entered(second)
            await pilot.pause()
            assert boxes[2] is box and "running" in box._build(100).plain
        finally:
            first.release.set()
            second.release.set()
        await wait_for_child(app, pilot, 2)
        assert boxes[2] is box and box.status == "done"
        assert list(boxes) == [1, 2]


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("branch", [None, "agent/x"])
async def test_context_rows_in_both_views(tmp_path, monkeypatch, branch):
    stall = Stall()
    child = ScriptedProvider([chunk("one")], [stall, chunk("reviewed")])
    env, app = project(tmp_path, monkeypatch, child)
    folder = env.work / ".ayder/agents"
    role(folder, KEPT)
    role(folder, name="b")
    role(folder, name="stop")
    if branch:
        _init_repo(env.work)
    async with app.run_test(size=(165, 58)) as pilot:
        key = await dispatch(app, branch_name=branch, base_branch="main")
        await wait_for_child(app, pilot, 1)
        try:
            await dispatch(app, "b", "review", context_id=key)
            await entered(stall)
            row = (await agent(app))["agents"][0]["contexts"][0]
            expected = [key, branch or "project", f"{row['message_count']} messages",
                        f"{row['characters']} chars", "shared with b", "run #2", "stop.md"]
            await _command(app, pilot, "/agent list")
            text = visible(app)
            assert key in text
            assert all(part in text for part in expected), text
            await _command(app, pilot, "/agent")
            picker = app.screen
            text = picker._render_list().plain
            assert all(part in text for part in expected), text
        finally:
            stall.release.set()
        await wait_for_child(app, pilot, 2)
        picker._on_tick()
        assert "run #2" not in picker._render_list().plain
        await pilot.press("down", "down", "enter")
        if app.screen is picker:
            await pilot.press("escape")
        assert "/agent stop" not in app.query_one("#chat-input", TextArea).text


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [False, True])
async def test_slash_stop_and_destroy(tmp_path, monkeypatch, session):
    stall = Stall()
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([stall]))
    registry = app._agent_registry
    folder = env.work / ".ayder/agents"
    async with app.run_test() as pilot:
        if session:
            await create(registry, context="preserved")
        else:
            role(folder, KEPT)
        try:
            key = await dispatch(app)
            await entered(stall)
            await dispatch(app, task="queued", context_id=key)
            scratch = registry._contexts[key].history.scratch_dir
            await _submit(app, pilot, "/agent stop a")
            assert registry.read_result(2)["status"] == "cancelled"
            await wait_for_child(app, pilot, 1)
            assert registry.read_result(1)["status"] == "cancelled"
            assert scratch.is_dir() and key in registry._contexts
            await _submit(app, pilot, "/agent destroy a")
            await app.workers.wait_for_complete()
            assert not scratch.exists() and key not in registry._contexts
            assert bool(registry.list_agents()) is not session
            assert (folder / "a.md").exists() is not session
        finally:
            stall.release.set()


@pytest.mark.asyncio
async def test_cancel_alias(tmp_path, monkeypatch):
    stall = Stall()
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([stall]))
    role(env.work / ".ayder/agents", KEPT)
    async with app.run_test() as pilot:
        try:
            key = await dispatch(app)
            await entered(stall)
            await _submit(app, pilot, "/agent cancel a")
            await wait_for_child(app, pilot, 1)
            assert app._agent_registry.read_result(1)["status"] == "cancelled"
            assert key in app._agent_registry._contexts
        finally:
            stall.release.set()


async def completed_session(app, pilot):
    assert not isinstance(await create(app._agent_registry, context="preserved"), ToolError)
    key = await dispatch(app)
    await wait_for_child(app, pilot, 1)
    assert (await agent(app, "read_result", run_id=1))["result"] == "first answer"
    return key


async def continue_session(app, pilot, child, key):
    row, = (await agent(app))["agents"]
    assert row["source"] == "session" and row["contexts"][0]["id"] == key
    assert await dispatch(app, task="again", context_id=key) == key
    await wait_for_child(app, pilot, 2)
    assert {"role": "assistant", "content": "first answer"} in child.requests[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/model M2", "/model", "/provider remote"])
async def test_switch_preserves_run_visibility(tmp_path, monkeypatch, command):
    from unittest.mock import AsyncMock

    main = ScriptedProvider([chunk("ack")])
    main.list_models = AsyncMock(return_value=["L", "M2"])
    child = ScriptedProvider([chunk("first answer")], [chunk("done")])
    _, app = project(tmp_path, monkeypatch, child, main)
    async with app.run_test() as pilot:
        key = await completed_session(app, pilot)
        remote = command.startswith("/provider")
        if remote:
            monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: main)
        await _command(app, pilot, command)
        if command == "/model":
            await pilot.press("down", "enter")
            await _settle(app, pilot)
        assert app.chat_loop.config.model == ("R" if remote else "M2")
        assert app.config.provider == ("remote" if remote else "local")
        assert (await agent(app, "status"))["agents"]
        assert (await agent(app, "read_result", run_id=1))["result"] == "first answer"
        monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: child)
        await continue_session(app, pilot, child, key)
        assert child.models == ["L", "R" if remote else "L"]


@pytest.mark.asyncio
async def test_skill_reset_keeps_agent_state(tmp_path, monkeypatch):
    child = ScriptedProvider([chunk("first answer")], [chunk("done")])
    _, app = project(tmp_path, monkeypatch, child, skill=True)
    async with app.run_test() as pilot:
        key = await completed_session(app, pilot)
        before = app._agent_registry.current_generation
        await _command(app, pilot, "/skill alpha")
        assert app._agent_registry.current_generation == before + 1
        await continue_session(app, pilot, child, key)


@pytest.mark.asyncio
async def test_followup_after_permission(tmp_path, monkeypatch):
    from ayder_cli.prompts import agent_permission_block

    child = ScriptedProvider([chunk("first answer")], [chunk("done")])
    _, app = project(tmp_path, monkeypatch, child)
    async with app.run_test() as pilot:
        key = await completed_session(app, pilot)
        original = (await agent(app))["permission_flags"]
        await _command(app, pilot, "/permission")
        await pilot.press("down", "space", "escape")
        updated = (await agent(app))["permission_flags"]
        assert updated == ["readOnly", *original]
        await continue_session(app, pilot, child, key)
        for request, flags in zip(child.requests, (original, updated), strict=True):
            assert agent_permission_block(flags) in request[0]["content"]


CLEAR = ("context", dict(action="clear", name="memo", content="summary"))
MEMORY = {"role": "user", "content": "remember this"}


async def busy_pair(app, env, stall):
    reg = app._agent_registry
    await create(reg, context="preserved")
    role(env.work / ".ayder/agents", name="b")
    key = await dispatch(app)
    await entered(stall)
    # Exercise the guard across a generation boundary.
    reg.new_generation()
    await dispatch(app, name="b", task="second")
    assert reg.snapshot()[0]["status"] == "queued"
    return key


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_busy_compact_names_queued_and_working(tmp_path, monkeypatch, deferred):
    stall = Stall()
    child = ScriptedProvider([stall, chunk("ok")], [chunk("ok")])
    main = ScriptedProvider([chunk("summary ready")])
    env, app = project(tmp_path, monkeypatch, child, main)
    reg = app._agent_registry
    async with app.run_test(size=(120, 48)) as pilot:
        app.messages.append(MEMORY.copy())
        before = app.messages.copy()
        hold = Stall()

        async def hold_queue():
            hold.entered.set()
            await hold.release.wait()

        try:
            if deferred:
                app.request_turn(prepare=hold_queue, run_loop=False)
                await entered(hold)
                app._handle_command("/compact")
            key = await busy_pair(app, env, stall)
            generation = reg.current_generation
            if not deferred:
                app._handle_command("/compact")
            hold.release.set()
            await _settle(app, pilot)
            assert app.messages == before
            assert reg.current_generation == generation and main.calls == 0
            assert "a, b" in visible(app)
        finally:
            hold.release.set()
            stall.release.set()
        await wait_for_child(app, pilot, 2)
        await _command(app, pilot, "/compact")
        assert reg.current_generation == generation + 1
        assert app.messages[-1]["content"] == "summary ready"
        row = reg.list_agents()[0]
        assert row["source"] == "session" and row["contexts"][0]["id"] == key


@pytest.mark.asyncio
async def test_busy_clear_tool_writes_nothing(tmp_path, monkeypatch):
    from tests.agents.test_integration import tool_results

    stall = Stall()
    main = ScriptedProvider([calls(CLEAR)], [chunk("ack")])
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([stall, chunk("ok")]), main)
    async with app.run_test() as pilot:
        try:
            await busy_pair(app, env, stall)
            generation = app._agent_registry.current_generation
            await _submit(app, pilot, "remember this")
            assert not list((env.work / ".ayder/context").glob("*.json"))
            assert "a, b" in tool_results(main)[0]
            assert app._pending_compact is None
            assert app._agent_registry.current_generation == generation
        finally:
            stall.release.set()
        await wait_for_child(app, pilot, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_dispatch_after_summary_cancels_pending_clear(tmp_path, monkeypatch, completed):
    stall = Stall()
    batch = [CLEAR, ("agent", dict(action="call", name="a", task="first"))]
    if completed:
        batch.append(("agent", dict(action="read_result", run_id=1, wait=True)))
        stall.release.set()
    main = ScriptedProvider([calls(*batch)], [chunk("ack")])
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([stall, chunk("ok")]), main)
    role(env.work / ".ayder/agents", KEPT)
    async with app.run_test(size=(130, 46)) as pilot:
        generation = app._agent_registry.current_generation
        try:
            await _submit(app, pilot, "remember this")
            assert 1 in app._agent_registry._runs
            await entered(stall)
            assert (env.work / ".ayder/context/memo.json").is_file()
            assert MEMORY in main.requests[1]
            assert "agents: a" in main.requests[1][-1]["content"]
            assert "agents: a" in visible(app)
            assert app._pending_compact is None
            assert app._agent_registry.current_generation == generation
            status = app._agent_registry.snapshot()[0]["status"]
            assert status == ("done" if completed else "working")
        finally:
            stall.release.set()
        await wait_for_child(app, pilot, 1)


@pytest.mark.asyncio
async def test_idle_clear_tool_keeps_agents(tmp_path, monkeypatch):
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([chunk("first answer")])
    _, app = project(tmp_path, monkeypatch, child, main)
    async with app.run_test() as pilot:
        key = await completed_session(app, pilot)
        reg = app._agent_registry
        generation = reg.current_generation
        main.iterations[main.calls:] = [[calls(CLEAR)], [chunk("ack")]]
        await _submit(app, pilot, "remember this")
        assert MEMORY not in main.requests[-1]
        assert "summary" in main.requests[-1][1]["content"]
        assert reg.current_generation == generation + 1
        assert reg.list_agents()[0]["contexts"][0]["id"] == key


@pytest.mark.asyncio
@pytest.mark.parametrize("shortcut", [False, True])
async def test_clear_drains_all_generations(tmp_path, monkeypatch, shortcut):
    from tests.agents.test_integration import HoldCancellation

    working, temp = Stall(), Stall()
    hold = working.release = HoldCancellation()
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([working], [temp], [chunk("fresh")])
    env, app = project(tmp_path, monkeypatch, child, main, slots=2, skill=True)
    reg = app._agent_registry
    folder = env.work / ".ayder/agents"
    role(folder, name="b")
    async with app.run_test() as pilot:
        await create(reg, context="preserved")
        key = await dispatch(app)
        await entered(working)
        scratch = reg._contexts[key].history.scratch_dir
        await _command(app, pilot, "/skill alpha")
        generation = reg.current_generation
        assert generation > reg._runs[1].generation
        await dispatch(app, "b", "temp")
        await entered(temp)
        await dispatch(app, task="queued", context_id=key)
        assert reg.read_result(3)["status"] == "queued"
        finished = asyncio.Event()
        stopping = asyncio.create_task(hold.stopping.wait())
        cleared = asyncio.create_task(finished.wait())
        try:
            if shortcut:
                await pilot.press("ctrl+l")
            else:
                app._handle_command("/clear")
            app.request_turn(prepare=finished.set, run_loop=False)
            await asyncio.wait([stopping, cleared], return_when=asyncio.FIRST_COMPLETED)
            assert hold.stopping.is_set() and not finished.is_set()
            assert key in reg._contexts and scratch.is_dir()
            assert reg._runs[3].done_event.is_set()
            assert isinstance(reg.create_run("b", "too soon"), ToolError)
            assert isinstance(await create(reg, name="c"), ToolError)
        finally:
            hold.finish.set()
            hold.set()
            temp.release.set()
            stopping.cancel()
            cleared.cancel()
        await asyncio.wait_for(finished.wait(), 5)
        await _settle(app, pilot)
        assert all(run.status == "cancelled" for run in reg._runs.values())
        assert not reg._contexts and not scratch.exists()
        assert [row["name"] for row in reg.list_agents()] == ["b"]
        assert (folder / "b.md").is_file()
        assert [msg["role"] for msg in app.messages] == ["system"]
        assert reg.current_generation == generation + 1
        assert main.calls == 0 and not app.query_one(ChatView)._agent_boxes
        assert app.query_one("#activity-bar")._agents_running == 0
        await dispatch(app, name="b")
        await wait_for_child(app, pilot, 4)
        assert reg.read_result(4)["result"] == "fresh"


@pytest.mark.asyncio
async def test_clear_waits_for_pending_destroy(tmp_path, monkeypatch):
    from tests.agents.test_integration import HoldCancellation

    stall = Stall()
    hold = stall.release = HoldCancellation()
    temp = Stall()
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([stall], [temp]), slots=2)
    role(env.work / ".ayder/agents", name="b")
    reg = app._agent_registry
    async with app.run_test() as pilot:
        await create(reg, context="preserved")
        key = await dispatch(app)
        await entered(stall)
        await dispatch(app, name="b")
        await entered(temp)
        removing = asyncio.create_task(reg.destroy("a"))
        stopped = asyncio.create_task(reg._runs[2].done_event.wait())
        finished = asyncio.Event()
        cleared = asyncio.create_task(finished.wait())
        try:
            await asyncio.wait_for(hold.stopping.wait(), 5)
            app._handle_command("/clear")
            app.request_turn(prepare=finished.set, run_loop=False)
            await asyncio.wait([cleared, stopped], return_when=asyncio.FIRST_COMPLETED)
            assert not finished.is_set()
        finally:
            temp.release.set()
            cleared.cancel()
            stopped.cancel()
            hold.finish.set()
            hold.set()
        assert (await removing)["dropped"] == [key]
        await asyncio.wait_for(finished.wait(), 5)
        assert not reg._contexts and reg.list_agents()[0]["name"] == "b"
