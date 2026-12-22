"""Agent conversations through real Textual command and tool paths."""

import asyncio
import json
import threading

import httpx2
import pytest
from textual.widgets import TextArea

from ayder_cli.agents.tool import create_agent_handler
from ayder_cli.core.result import ToolError
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tools.builtins import skill as skill_tool
from ayder_cli.tui.widgets import ChatView
from tests.agents.test_integration import CREATION, KEPT, calls, create, role
from tests.agents.test_worktree_isolation import _init_repo, needs_git
from tests.loops.turn_fakes import ScriptedProvider, Stall, chunk
from tests.providers.facts_suite import ChatServer
from tests.providers.llm_http_fakes import anthropic_model, patch_anthropic, stream_ok
from tests.providers.test_claude_limits import HeldModels
from tests.tui.pilot_wait import until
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
            if branch:
                path = app._agent_registry.read_result(2)["worktree_path"]
                assert row.get("worktree_path") == path
                expected.append(path)
            else:
                assert "worktree_path" not in row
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


CLAUDE = """
[llm.claude]
driver = "anthropic"
model = "m"
api_key = "k"
"""


@pytest.fixture
def claude(monkeypatch):
    """``await claude(app, pilot, child)`` switches to a Claude profile, whose first request waits
    for held limits; agents go on with ``child``. Also the server, and what holds the limits."""
    real = provider_orchestrator.create
    limits = HeldModels(anthropic_model(max_tokens=64000))
    server = ChatServer(httpx2, lambda body: stream_ok("anthropic"), listing=limits)
    patch_anthropic(monkeypatch, server)

    async def switch(app, pilot, child):
        monkeypatch.setattr(provider_orchestrator, "create", real)
        await _command(app, pilot, "/provider claude")
        monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: child)

    return switch, server, limits


async def _compact_waits(app, pilot) -> asyncio.Task:
    app._handle_command("/compact")
    await until(pilot, lambda: app._run_task and app.chat_loop.facts.is_waiting(app._run_task))
    return app._run_task


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["escape", "ctrl+c"])
@pytest.mark.parametrize("meanwhile", [False, True], ids=["nothing-else", "another-run"])
async def test_a_cancelled_compact_keeps_agent_results(tmp_path, monkeypatch, claude, meanwhile, key):
    """Baseline regression: the conversation comes back, with the notice of a result to collect,
    and the result is out of its reach. A run the user started meanwhile belongs to it too."""
    switch, server, limits = claude
    second = Stall()
    child = ScriptedProvider([chunk("the finding")], [second, chunk("another finding")])
    env, app = project(tmp_path, monkeypatch, child)
    env.cfg.write_text(env.cfg.read_text() + CLAUDE)
    role(env.work / ".ayder/agents")
    reg = app._agent_registry
    async with app.run_test() as pilot:
        await _submit(app, pilot, "/agent a inspect")
        await wait_for_child(app, pilot, 1)
        await switch(app, pilot, child)
        before, runs = app.messages.copy(), reg.snapshot()
        assert [(run["run_id"], run["status"]) for run in runs] == [(1, "done")]
        assert any("unread" in str(message["content"]) for message in before[1:])

        await _compact_waits(app, pilot)
        assert app.messages != before
        try:
            if meanwhile:
                app._handle_command("/agent a again")
                await entered(second)
            await pilot.press(key)
            await _settle(app, pilot)

            assert (server.chats, app.messages) == ([], before)
            assert [run["run_id"] for run in reg.snapshot()] == ([2, 1] if meanwhile else [1])
            assert (reg.read_result(1) or {}).get("result") == "the finding"
        finally:
            limits.release.set()
            second.release.set()
        if meanwhile:
            await wait_for_child(app, pilot, 2)
            assert reg.read_result(2)["result"] == "another finding"


def _notices(messages: list[dict]) -> list[int]:
    """Where the messages ask the model to collect agent results."""
    return [i for i, m in enumerate(messages) if "ready and unread" in str(m["content"])]


@pytest.mark.asyncio
async def test_a_cancelled_compact_keeps_a_later_generation(tmp_path, monkeypatch, claude):
    """Baseline regression: a skill whose load outlived its cancelled turn starts a generation
    while /compact waits, and cancelling /compact undoes that one too: a result that was out of
    reach is back. The conversation returns, and no longer asks for it."""
    switch, server, limits = claude
    loop, change = asyncio.get_running_loop(), skill_tool._after_change
    loading, loaded, release = asyncio.Event(), asyncio.Event(), threading.Event()

    def held_change(app):
        loop.call_soon_threadsafe(loading.set)
        release.wait()
        change(app)
        loop.call_soon_threadsafe(loaded.set)

    monkeypatch.setattr(skill_tool, "_after_change", held_change)
    child = ScriptedProvider([chunk("the finding")], [chunk("another finding")])
    main = ScriptedProvider(
        [chunk("noted")], [calls(("skill", {"action": "load", "name": "alpha"}))]
    )
    env, app = project(tmp_path, monkeypatch, child, main, skill=True)
    env.cfg.write_text(env.cfg.read_text() + CLAUDE)
    role(env.work / ".ayder/agents")
    reg = app._agent_registry
    try:
        async with app.run_test() as pilot:
            await _submit(app, pilot, "/agent a inspect")
            await wait_for_child(app, pilot, 1)
            app.request_turn(lambda: app.messages.append({"role": "user", "content": "use alpha"}))
            await loading.wait()
            await pilot.press("ctrl+c")
            await _settle(app, pilot)
            await switch(app, pilot, child)
            before = app.messages.copy()
            notice, = _notices(before)

            compact = await _compact_waits(app, pilot)
            release.set()
            await loaded.wait()
            generation = reg.current_generation
            app._handle_command("/agent a again")
            await reg._runs[2].done_event.wait()
            assert [run["run_id"] for run in reg.snapshot()] == [2]

            await pilot.press("escape")
            await until(pilot, lambda: app._run_task not in (None, compact))  # tells of run 2

            assert reg.current_generation == generation
            assert [run["run_id"] for run in reg.snapshot()] == [2]
            assert reg.read_result(1) is None
            restored, added = app.messages[:len(before)], app.messages[len(before):]
            assert [i for i, m in enumerate(restored) if m != before[i]] == [notice]
            assert (_notices(restored), _notices(added), len(added)) == ([], [0], 1)
            assert (server.chats, reg.read_result(2)["result"]) == ([], "another finding")
            limits.release.set()
            await _settle(app, pilot)
    finally:
        release.set()
        limits.release.set()


@pytest.mark.asyncio
async def test_a_cancelled_compact_restores_nothing_cleared(tmp_path, monkeypatch, claude):
    """Baseline regression: a session that was cleared under the waiting /compact comes back with
    its result. /clear itself waits for the turn, so the test clears the registry directly."""
    switch, server, limits = claude
    child = ScriptedProvider([chunk("the finding")])
    env, app = project(tmp_path, monkeypatch, child)
    env.cfg.write_text(env.cfg.read_text() + CLAUDE)
    role(env.work / ".ayder/agents")
    reg = app._agent_registry
    async with app.run_test() as pilot:
        await _submit(app, pilot, "/agent a inspect")
        await wait_for_child(app, pilot, 1)
        await switch(app, pilot, child)
        await _compact_waits(app, pilot)
        try:
            assert await reg.clear_session() is None
            reg.new_generation()
            await pilot.press("escape")
            await _settle(app, pilot)

            assert (reg.snapshot(), reg.read_result(1)) == ([], None)
            assert (server.chats, [m["role"] for m in app.messages]) == ([], ["system"])
        finally:
            limits.release.set()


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


def exit_project(tmp_path, monkeypatch):
    from ayder_cli.core import context

    env, _ = setup_case(tmp_path, monkeypatch, "tag")
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    monkeypatch.setattr(context, "SCRATCH_BASE", alias / "scratch")
    monkeypatch.setattr("ayder_cli.tui.get_log_dir", lambda: tmp_path)
    return env


def headless(monkeypatch, child, scenario, *, resume=None, hold=None, after_unmount=None):
    """Drive the actual run_tui constructor, app lifecycle and exit writer."""
    from ayder_cli import tui
    from ayder_cli.tui.app import AyderApp
    from tests.test_cli_agent import resume_cli

    main = ScriptedProvider([chunk("ack")])
    constructed = []

    class Headless(AyderApp):
        def run(self, **kwargs):
            constructed.append(self)
            self.chat_loop.llm = main
            mp.setattr(provider_orchestrator, "create", lambda cfg: child)

            async def run_app():
                async with self.run_test() as pilot:
                    await scenario(self, pilot)
                    self.exit()
                if after_unmount is not None:
                    await after_unmount(self)

            async def drive():
                if hold is None:
                    return await run_app()
                exiting = asyncio.create_task(run_app())
                stopping = asyncio.create_task(hold.stopping.wait())
                try:
                    await asyncio.wait([exiting, stopping], return_when=asyncio.FIRST_COMPLETED)
                    if exiting.done():
                        await exiting
                    assert hold.stopping.is_set() and not exiting.done()
                finally:
                    hold.finish.set()
                    hold.set()
                    stopping.cancel()
                await exiting

            asyncio.run(drive())

    with monkeypatch.context() as mp:
        mp.setattr(tui, "AyderApp", Headless)
        mp.setattr(provider_orchestrator, "create", lambda cfg: main)
        if resume:
            resume_cli(resume)
        else:
            tui.run_tui(permissions={"r", "w"})
    return constructed[0]


def saved(env, app):
    path = env.work / ".ayder/sessions" / f"{app._transcript_id}.json"
    assert path.is_file()
    return path


def metadata_only(env):
    env.cfg.write_text(env.cfg.read_text().replace('["core","agents"]', '["metadata"]'))


def restored_tools(app):
    from tests.tui.test_agent_visibility import check_pair

    assert not app._agent_registry.snapshot()
    schemas = app.registry.get_schemas(app.chat_loop.config.tool_tags)
    check_pair(app.messages[0]["content"], schemas, True)


def test_quit_settles_before_snapshot(tmp_path, monkeypatch):
    from tests.agents.test_integration import HoldCancellation, READ, check_pairs

    env = exit_project(tmp_path, monkeypatch)
    role(env.work / ".ayder/agents", KEPT)
    (env.work / "README.md").write_text("marker")
    stall = Stall()
    hold = stall.release = HoldCancellation()
    child = ScriptedProvider([calls(READ)], [stall])
    keys = []

    async def start(app, pilot):
        key = await dispatch(app)
        keys.append(key)
        await entered(stall)
        await dispatch(app, task="queued", context_id=key)

    app = headless(monkeypatch, child, start, hold=hold)
    assert [run["status"] for run in app._agent_registry.snapshot()] == ["cancelled"] * 2
    path = saved(env, app)
    history = json.loads(path.read_text())["agent_contexts"][0]["messages"]
    check_pairs(history)
    assert "marker" in history[-1]["content"]
    assert [msg["content"] for msg in history if msg["role"] == "user"] == ["first"]
    follow = ScriptedProvider([chunk("done")])

    async def again(app, pilot):
        assert await dispatch(app, task="again", context_id=keys[0]) == keys[0]
        await wait_for_child(app, pilot, 1)
        assert follow.requests[0][1:-1] == history[1:]

    headless(monkeypatch, follow, again, resume=path.stem)


@pytest.mark.parametrize("case", ["file", "session", "both"])
def test_agent_only_exit_and_resume(tmp_path, monkeypatch, case):
    env = exit_project(tmp_path, monkeypatch)
    folder = env.work / ".ayder/agents"
    stall = Stall()

    async def start(app, pilot):
        if case == "file":
            role(folder, KEPT)
        else:
            await create(app._agent_registry, context="preserved")
        if case != "session":
            await _command(app, pilot, "/agent a first")
            await entered(stall)

    app = headless(monkeypatch, ScriptedProvider([stall]), start)
    path = saved(env, app)
    data = json.loads(path.read_text())
    assert not any(m["role"] == "user" for m in data["messages"])
    if case == "file":
        (folder / "a.md").unlink()
    if case != "session":
        history = data["agent_contexts"][0]
        history["messages"][0]["content"] = "STALE_ROLE"
        path.write_text(json.dumps(data))
    metadata_only(env)
    original = path.read_bytes()
    child = ScriptedProvider([chunk("done")])

    async def resume(app, pilot):
        restored_tools(app)
        row, = (await agent(app))["agents"]
        if case == "file":
            assert row["problem"] == "file missing"
        else:
            assert row["source"] == "session"
        if case == "both":
            await dispatch(app, task="again", context_id=history["id"])
            await wait_for_child(app, pilot, 1)
            assert "STALE_ROLE" not in child.requests[0][0]["content"]
            assert "first" in child.requests[0][1]["content"]
        await _command(app, pilot, "/clear")
        await clear_finished(app)
        assert not app._agent_registry.list_agents()

    headless(monkeypatch, child, resume, resume=path.stem)
    assert path.read_bytes() == original


async def clear_finished(app):
    finished = asyncio.Event()
    app.request_turn(prepare=finished.set, run_loop=False)
    await asyncio.wait_for(finished.wait(), 5)


@pytest.mark.parametrize("project_file", [False, True])
def test_resume_file_precedence_and_missing_owners(tmp_path, monkeypatch, project_file):
    from tests.core.test_session import AGENT_RECORD, DEFINITION, session_file

    env = exit_project(tmp_path, monkeypatch)
    metadata_only(env)
    folder = env.work / ".ayder/agents"
    definition = DEFINITION
    if project_file:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "a.md").write_text("PROJECT_ROLE")
    else:
        definition = dict(DEFINITION, name="other", provider="gone")
    record = dict(AGENT_RECORD, branch=None, names=["a"])
    path = session_file(env.work, agent_contexts=[record], session_agents=[definition])
    child = ScriptedProvider([chunk("done")])

    async def resume(app, pilot):
        rows = (await agent(app))["agents"]
        assert rows and rows[0].get("contexts")
        restored_tools(app)
        if project_file:
            await dispatch(app, task="again", context_id=record["id"])
            await wait_for_child(app, pilot, 1)
            assert "PROJECT_ROLE" in child.requests[0][0]["content"]
            assert child.requests[0][1:-1] == record["messages"][1:]
            (folder / "a.md").unlink()
            assert (await agent(app))["agents"][0]["source"] == "session"
        else:
            assert rows[0]["problem"] == "file missing" and "gone" in rows[1]["problem"]
            assert (await agent(app, "destroy", name="a"))["dropped"] == [record["id"]]

    headless(monkeypatch, child, resume, resume=path.stem)


@pytest.mark.parametrize("case", ["kept", "missing", "link", "parent"])
def test_resume_context_scratch(tmp_path, monkeypatch, case):
    from tests.agents.test_integration import tool_results

    env = exit_project(tmp_path, monkeypatch)
    role(env.work / ".ayder/agents", KEPT)
    context = []

    async def start(app, pilot):
        key = await dispatch(app)
        await wait_for_child(app, pilot, 1)
        history = app._agent_registry._contexts[key].history
        context.append(history)
        (history.scratch_dir / "marker.txt").write_text("kept")

    app = headless(monkeypatch, ScriptedProvider([chunk("done")]), start)
    path = saved(env, app)
    data = json.loads(path.read_text())
    assert data.get("agent_contexts")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "marker.txt"
    sentinel.write_text("external")
    data["agent_contexts"][0]["scratch_dir"] = str(outside)
    old = context[0].scratch_dir
    if case in ("missing", "link"):
        old.rename(tmp_path / "original")
    if case == "link":
        old.symlink_to(outside)
    if case == "parent":
        data["scratch_dir"] = str(outside)
    path.write_text(json.dumps(data))
    child = ScriptedProvider([chunk("done")])

    async def resume(app, pilot):
        reg = app._agent_registry
        key = context[0].id
        scratch = reg._contexts[key].history.scratch_dir
        assert scratch.parent == app.registry.project_ctx.scratch_dir
        assert scratch.is_dir() and not scratch.is_symlink()
        marker = scratch / "marker.txt"
        if case == "kept":
            assert scratch == old
            child.iterations.insert(0, [calls(("read_file", {"file_path": str(marker)}))])
        else:
            assert not marker.exists()
        await dispatch(app, task="again", context_id=key)
        await wait_for_child(app, pilot, 1)
        if case == "kept":
            assert "kept" in tool_results(child)[-1]
        await agent(app, "destroy", name="a")
        assert not scratch.exists() and sentinel.read_text() == "external"
        if case == "link":
            assert old.is_symlink()
        if case == "parent":
            assert (old / "marker.txt").read_text() == "kept"

    headless(monkeypatch, child, resume, resume=path.stem)


@pytest.mark.parametrize("destroy", [False, True])
def test_quit_snapshots_cancelled_run_before_tool_returns(
    tmp_path, monkeypatch, restore_tool_tables, destroy
):
    """The registry settles the run before the executor joins the worker."""
    import sys
    import threading
    from types import ModuleType

    from tests.agents.test_integration import check_pairs
    from tests.tools.plugin_fixtures import write_plugin

    env = exit_project(tmp_path, monkeypatch)
    role(env.work / ".ayder/agents", KEPT)
    plugin = write_plugin(env.work / ".ayder/plugins", "blocking", tags=("core",))
    control = ModuleType("blocking_control")
    control.release = threading.Event()
    control.returned = threading.Event()
    control.entered = asyncio.Event()
    monkeypatch.setitem(sys.modules, control.__name__, control)
    (plugin / "blocking_impl.py").write_text(
        "import blocking_control as ctl\n"
        "from ayder_cli.core.result import ToolSuccess\n\n"
        "def run():\n"
        "    ctl.loop.call_soon_threadsafe(ctl.entered.set)\n"
        "    if not ctl.release.wait(15):\n"
        "        raise TimeoutError('held past test teardown')\n"
        "    ctl.returned.set()\n"
        "    return ToolSuccess('late answer')\n"
    )
    child = ScriptedProvider([calls(("blocking_tool", {}))])

    removing = None

    async def start(app, pilot):
        nonlocal removing
        control.loop = asyncio.get_running_loop()
        await dispatch(app)
        await entered(control)
        if destroy:
            registry = app._agent_registry
            removing = asyncio.create_task(registry.destroy("a"))
            await asyncio.wait_for(registry._runs[1].done_event.wait(), 5)
            assert not removing.done()

    async def check_snapshot(app):
        try:
            assert app._agent_registry.read_result(1)["status"] == "cancelled"
            history = app.settled_contexts[0].messages
            check_pairs(history)
            assert history[-1]["role"] == "tool"
            assert "late answer" not in str(history)
            assert not control.returned.is_set()
            if removing is not None:
                assert removing.done()
                assert app.settled_contexts[0].scratch_dir.is_dir()
        finally:
            control.release.set()

    app = headless(monkeypatch, child, start, after_unmount=check_snapshot)
    assert control.returned.is_set()
    history = json.loads(saved(env, app).read_text())["agent_contexts"][0]["messages"]
    assert history == app.settled_contexts[0].messages


def test_quit_abandons_waiting_destroy(tmp_path, monkeypatch):
    from tests.agents.test_integration import HoldCancellation

    env = exit_project(tmp_path, monkeypatch)
    role(env.work / ".ayder/agents", name="b")
    first, second = Stall(), Stall()
    waiting = first.release = HoldCancellation()
    closing = second.release = HoldCancellation()
    # Only shutdown stops b. Until then a's cancellation keeps destroy waiting.
    waiting.finish = closing.stopping
    closing.finish.set()
    child = ScriptedProvider([first], [second])
    removing = None

    async def start(app, pilot):
        nonlocal removing
        registry = app._agent_registry
        await create(registry, context="preserved")
        key = await dispatch(app)
        await entered(first)
        await dispatch(app, name="b", task="other")
        await entered(second)
        scratch = registry._contexts[key].history.scratch_dir
        (scratch / "marker").write_text("kept")
        removing = asyncio.create_task(
            asyncio.to_thread(create_agent_handler(registry), action="destroy", name="a")
        )
        await asyncio.wait_for(waiting.stopping.wait(), 5)
        assert not removing.done()

    async def after_unmount(app):
        # Observe the thread-to-loop request's final state before closing the loop.
        from contextlib import suppress

        with suppress(asyncio.CancelledError):
            await removing

    app = headless(monkeypatch, child, start, after_unmount=after_unmount)
    snapshot, = app.settled_contexts
    assert snapshot.scratch_dir.is_dir()
    assert (snapshot.scratch_dir / "marker").read_text() == "kept"
    live = app._agent_registry._contexts[snapshot.id].history
    assert live.names == snapshot.names == {"a"}
    assert snapshot is not live and snapshot.names is not live.names
    assert snapshot.messages[0] is not live.messages[0]
    definition, = app._agent_registry.catalog.session_definitions()
    assert app.settled_agents[0] is not definition
    path = saved(env, app)
    data = json.loads(path.read_text())
    assert data["agent_contexts"][0]["names"] == ["a"]
    assert data["session_agents"][0]["name"] == "a"

    async def resume(restored, pilot):
        registry = restored._agent_registry
        row = registry.list_agents()[0]
        assert row["source"] == "session" and row["name"] == "a"
        assert row["contexts"][0]["id"] == snapshot.id
        assert registry._contexts[snapshot.id].history.scratch_dir == snapshot.scratch_dir
        result = await agent(restored, "destroy", name="a")
        assert result["dropped"] == [snapshot.id] and not snapshot.scratch_dir.exists()

    headless(monkeypatch, child, resume, resume=path.stem)


def test_resume_attributes_departed_author(tmp_path, monkeypatch):
    from tests.agents.test_integration import assert_switch, users

    env = exit_project(tmp_path, monkeypatch)
    folder = env.work / ".ayder/agents"
    role(folder, KEPT, "advisor")
    role(folder, name="checker")
    child = ScriptedProvider([chunk("ok")])

    async def start(app, pilot):
        key = await dispatch(app, "advisor")
        await wait_for_child(app, pilot, 1)
        await dispatch(app, "checker", "inspect", context_id=key)
        await wait_for_child(app, pilot, 2)
        await agent(app, "destroy", name="checker")

    path = saved(env, headless(monkeypatch, child, start))
    record, = json.loads(path.read_text())["agent_contexts"]
    assert record.get("last_agent") == "checker"
    assert_switch(users(record["messages"])[-1], "inspect", "advisor", "checker")

    async def resume(app, pilot):
        await dispatch(app, "advisor", "again", context_id=record["id"])
        await wait_for_child(app, pilot, 1)
        turns = users(child.requests[-1])
        assert turns[:-1] == users(record["messages"])
        assert_switch(turns[-1], "again", "checker", "advisor")

    headless(monkeypatch, child, resume, resume=path.stem)


def test_resume_without_turn_author(tmp_path, monkeypatch):
    from tests.core.test_session import AGENT_RECORD, session_file

    env = exit_project(tmp_path, monkeypatch)
    role(env.work / ".ayder/agents", name="b")
    record = dict(AGENT_RECORD, branch=None)
    path = session_file(env.work, agent_contexts=[record])
    child = ScriptedProvider([chunk("ok")])

    async def resume(app, pilot):
        await dispatch(app, "b", "again", context_id=record["id"])
        await wait_for_child(app, pilot, 1)
        assert child.requests[0][1:-1] == record["messages"][1:]
        assert child.requests[0][-1]["content"] == "again"

    headless(monkeypatch, child, resume, resume=path.stem)


@pytest.mark.asyncio
async def test_slash_destroy_names_survivors(tmp_path, monkeypatch):
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("ok")]))
    folder = env.work / ".ayder/agents"
    role(folder, KEPT, "advisor")
    role(folder, name="checker")
    async with app.run_test() as pilot:
        key = await dispatch(app, "advisor")
        await wait_for_child(app, pilot, 1)
        await dispatch(app, "checker", "review", context_id=key)
        await wait_for_child(app, pilot, 2)
        chat = app.query_one(ChatView)
        before = len(chat.messages)
        await _submit(app, pilot, "/agent destroy checker")
        await app.workers.wait_for_complete()
        assert any(
            key in m["content"] and "advisor" in m["content"]
            for m in chat.messages[before:]
        )
        await dispatch(app, "advisor", "again", context_id=key)
        await wait_for_child(app, pilot, 3)
        assert app._agent_registry.read_result(3)["status"] == "done"


async def _branch_call(app, **options):
    handler = create_agent_handler(app._agent_registry)
    return await asyncio.to_thread(
        handler, action="call", name="a", task="inspect", **options
    )


@needs_git
def test_resume_claim_and_first_checkout(tmp_path, monkeypatch):
    from tests.agents.test_integration import READ, tool_results, write

    env = exit_project(tmp_path, monkeypatch)
    _init_repo(env.work)
    role(env.work / ".ayder/agents", KEPT)
    written = Stall()
    child = ScriptedProvider([calls(write("loose"))], [written, chunk("ok")])

    async def start(app, pilot):
        await dispatch(app, branch_name="agent/x")
        try:
            await entered(written)
            checkout = env.work / app._agent_registry.read_result(1)["worktree_path"]
            assert (checkout / "loose").read_text().strip() == "mark"
        finally:
            written.release.set()
        await wait_for_child(app, pilot, 1)

    path = saved(env, headless(monkeypatch, child, start))
    record, = json.loads(path.read_text())["agent_contexts"]
    key = record["id"]
    ready = Stall()
    resumed = ScriptedProvider([calls(READ)], [ready, chunk("ok")], [chunk("continued")])

    async def resume(app, pilot):
        entry, = (await agent(app))["agents"][0]["contexts"]
        assert entry["branch"] == "agent/x" and not entry.get("worktree_path")
        refused = await _branch_call(app, branch_name="agent/x", context="preserved")
        assert isinstance(refused, ToolError) and key in refused
        assert not app._agent_registry.snapshot() and not resumed.calls
        reply = await agent(app, "call", name="a", context_id=key, task="again")
        try:
            assert "uncommitted" in reply and "gone" in reply
            await entered(ready)
            checkout = env.work / app._agent_registry.read_result(1)["worktree_path"]
            assert (checkout / "README.md").is_file() and not (checkout / "loose").exists()
            assert "seed" in tool_results(resumed)[-1]
        finally:
            ready.release.set()
        await wait_for_child(app, pilot, 1)
        reply = await agent(app, "call", name="a", context_id=key, task="once more")
        assert "uncommitted" not in reply
        await wait_for_child(app, pilot, 2)

    headless(monkeypatch, resumed, resume, resume=path.stem)


@needs_git
@pytest.mark.parametrize("queued", [False, True])
def test_resume_never_recreates_missing_branch(tmp_path, monkeypatch, queued):
    from tests.agents.test_worktree_isolation import _git

    env = exit_project(tmp_path, monkeypatch)
    _init_repo(env.work)
    role(env.work / ".ayder/agents", KEPT)
    stall = Stall()
    env.cfg.write_text(env.cfg.read_text().replace("[app]", "[app]\nmax_concurrent_agents=1"))
    child = ScriptedProvider([stall] if queued else [chunk("ok")])

    async def start(app, pilot):
        if queued:
            await dispatch(app, context="temp")
            await entered(stall)
        await dispatch(app, branch_name="agent/x")
        if not queued:
            await wait_for_child(app, pilot, 1)

    try:
        path = saved(env, headless(monkeypatch, child, start))
    finally:
        stall.release.set()
    if not queued:
        _git(env.work, "branch", "-D", "agent/x")
    assert not _git(env.work, "branch", "--list", "agent/x")
    record, = json.loads(path.read_text())["agent_contexts"]
    resumed = ScriptedProvider([chunk("unexpected")])

    async def resume(app, pilot):
        error = await _branch_call(app, context_id=record["id"], base_branch="main")
        assert isinstance(error, ToolError) and "branch not found: agent/x" in error
        assert not app._agent_registry.snapshot() and not resumed.calls
        assert not _git(env.work, "branch", "--list", "agent/x")
        other = await _branch_call(app, context="preserved", branch_name="agent/x")
        assert isinstance(other, ToolError) and record["id"] in other

    headless(monkeypatch, resumed, resume, resume=path.stem)


@needs_git
@pytest.mark.asyncio
async def test_clear_releases_kept_checkouts(tmp_path, monkeypatch):
    from tests.agents.test_integration import tool_results, write

    busy = Stall()
    child = ScriptedProvider(
        [calls(write("wip"))], [chunk("temp")], [chunk("kept")], [busy],
        [calls(("read_file", {"file_path": "wip"}))], [chunk("seen")], [chunk("new")],
    )
    env, app = project(tmp_path, monkeypatch, child)
    _init_repo(env.work)
    role(env.work / ".ayder/agents")
    registry = app._agent_registry
    async with app.run_test() as pilot:
        await dispatch(app, branch_name="agent/temp")
        await wait_for_child(app, pilot, 1)
        temp = registry.read_result(1)["worktree_path"]
        await dispatch(app, branch_name="agent/kept", context="preserved")
        await wait_for_child(app, pilot, 2)
        path = env.work / registry.read_result(2)["worktree_path"]
        assert path.is_dir()
        try:
            await dispatch(app)
            await entered(busy)
            finished = asyncio.Event()
            app._handle_command("/clear")
            app.request_turn(prepare=finished.set, run_loop=False)
            await finished.wait()
            assert registry._runs[3].status == "cancelled"
        finally:
            busy.release.set()
        assert not path.exists() and (env.work / temp / "wip").exists()
        await dispatch(app, branch_name="agent/temp")
        await wait_for_child(app, pilot, 4)
        assert "mark" in tool_results(child, -1)[-1]
        await dispatch(app, branch_name="agent/kept")
        await wait_for_child(app, pilot, 5)


@needs_git
def test_exit_reaps_owned_worktrees(tmp_path, monkeypatch):
    from tests.agents.test_integration import write
    from tests.agents.test_worktree_isolation import _git

    env = exit_project(tmp_path, monkeypatch)
    _init_repo(env.work)
    role(env.work / ".ayder/agents")
    other = tmp_path / "external"
    _git(env.work, "worktree", "add", "-b", "external", str(other))
    busy = Stall()
    child = ScriptedProvider(
        [calls(write("loose"))], [chunk("temp")],
        [calls(write("loose"))], [chunk("kept")], [busy],
    )
    paths = []

    async def start(app, pilot):
        for n, branch in enumerate(("temp", "idle", "working"), 1):
            await dispatch(
                app, branch_name="agent/" + branch,
                context="temp" if n == 1 else "preserved",
            )
            if n < 3:
                await wait_for_child(app, pilot, n)
            else:
                await entered(busy)
            paths.append(env.work / app._agent_registry.read_result(n)["worktree_path"])

    try:
        app = headless(monkeypatch, child, start)
    finally:
        busy.release.set()
    assert app._agent_registry._runs[3].status == "cancelled"
    assert not any(path.exists() for path in paths)
    listing = _git(env.work, "worktree", "list")
    assert str(other) in listing and ".ayder/worktrees" not in listing
    path = saved(env, app)
    records = json.loads(path.read_text())["agent_contexts"]
    assert len(records) == 2 and all("worktree_path" not in row for row in records)
    key = next(row["id"] for row in records if row["branch"] == "agent/idle")
    ready = Stall()

    async def resume(app, pilot):
        try:
            await dispatch(app, context_id=key)
            await entered(ready)
            checkout = env.work / app._agent_registry.read_result(1)["worktree_path"]
            assert checkout.is_dir() and not (checkout / "loose").exists()
        finally:
            ready.release.set()

    headless(monkeypatch, ScriptedProvider([ready, chunk("new")]), resume, resume=path.stem)


@needs_git
@pytest.mark.asyncio
async def test_slash_destroy_counts_last_release(tmp_path, monkeypatch):
    from tests.agents.test_integration import write

    child = ScriptedProvider([calls(write("wip"))], [chunk("ready")], [chunk("ok")])
    env, app = project(tmp_path, monkeypatch, child)
    _init_repo(env.work)
    role(env.work / ".ayder/agents", KEPT)
    role(env.work / ".ayder/agents", name="checker")
    async with app.run_test() as pilot:
        key = await dispatch(app, branch_name="agent/x")
        await wait_for_child(app, pilot, 1)
        path = env.work / app._agent_registry.read_result(1)["worktree_path"]
        await dispatch(app, "checker", context_id=key)
        await wait_for_child(app, pilot, 2)
        chat = app.query_one(ChatView)
        for name, expected in (("checker", "remains with a"), ("a", "1 uncommitted")):
            before = len(chat.messages)
            await _submit(app, pilot, "/agent destroy " + name)
            await app.workers.wait_for_complete()
            assert any(
                key in m["content"] and expected in m["content"]
                for m in chat.messages[before:]
            )
            assert path.exists() == (name == "checker")


@needs_git
@pytest.mark.parametrize("kept", [False, True])
def test_exit_defers_checkout_until_worker_returns(
    tmp_path, monkeypatch, install_global_plugins, kept
):
    from tests.agents.test_worktree_isolation import _git, _late_writer

    env = exit_project(tmp_path, monkeypatch)
    _init_repo(env.work)
    role(env.work / ".ayder/agents")
    control = _late_writer(monkeypatch, install_global_plugins)
    busy = Stall()
    child = ScriptedProvider([busy, calls(("latewrite_tool", {}), text="Working.")])

    async def start(app, pilot):
        await dispatch(
            app, branch_name="agent/x", context="preserved" if kept else "temp"
        )
        await entered(busy)
        path = env.work / app._agent_registry.read_result(1)["worktree_path"]
        control.marker = path / "late"
        busy.release.set()
        await asyncio.to_thread(control.entered.wait)

    async def unmounted(app):
        try:
            result = app._agent_registry.read_result(1)
            assert result["status"] == "cancelled" and result["worktree_state"] == "pending"
            assert bool(app.settled_contexts) == kept
            assert control.marker.parent.is_dir() and not control.written.is_set()
        finally:
            control.release.set()

    try:
        app = headless(monkeypatch, child, start, after_unmount=unmounted)
    finally:
        busy.release.set()
        control.release.set()
    assert control.written.is_set()
    assert not control.marker.parent.exists()
    assert str(control.marker.parent) not in _git(env.work, "worktree", "list")
    assert app._agent_registry.read_result(1).get("uncommitted") == ["late"]


@needs_git
def test_exit_leaves_changed_and_locked_paths(tmp_path, monkeypatch, capsys):
    from tests.agents.test_worktree_isolation import _git

    env = exit_project(tmp_path, monkeypatch)
    _init_repo(env.work)
    role(env.work / ".ayder/agents", KEPT)
    paths = []

    async def start(app, pilot):
        for n, branch in enumerate(("changed", "locked"), 1):
            await dispatch(app, branch_name="agent/" + branch)
            await wait_for_child(app, pilot, n)
            paths.append(env.work / app._agent_registry.read_result(n)["worktree_path"])
        _git(paths[0], "checkout", "-b", "other")
        _git(env.work, "worktree", "lock", str(paths[1]))
        capsys.readouterr()

    app = headless(monkeypatch, ScriptedProvider([chunk("ok")]), start)
    error = capsys.readouterr().err
    assert all(path.is_dir() for path in paths)
    _git(env.work, "worktree", "unlock", str(paths[1]))
    assert all(path.name in error for path in paths), error
    assert "other" in error and "lock" in error.lower()
    app._agent_registry._prune_session_worktrees()
    assert paths[0].is_dir() and not paths[1].exists()


def test_user_owner_on_resume(tmp_path, monkeypatch):
    env = exit_project(tmp_path, monkeypatch)
    home = env.home / ".ayder/agents"
    role(home, KEPT)

    async def start(app, pilot):
        assert [r["source"] for r in (await agent(app))["agents"]] == ["user"]
        await dispatch(app)
        await wait_for_child(app, pilot, 1)

    path = saved(env, headless(monkeypatch, ScriptedProvider([chunk("first")]), start))
    key = json.loads(path.read_text())["agent_contexts"][0]["id"]
    (home / "a.md").unlink()
    child = ScriptedProvider([chunk("continued")])

    async def resume(app, pilot):
        row, = (await agent(app))["agents"]
        assert row["source"] is None and row["problem"] == "file missing"
        assert row["contexts"][0]["id"] == key
        role(home, KEPT)
        assert (await agent(app))["agents"][0]["source"] == "user"
        folder = env.work / ".ayder/agents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "a.md").write_text("PROJECT_ROLE")
        await dispatch(app, context_id=key, task="continue")
        await wait_for_child(app, pilot, 1)
        assert "PROJECT_ROLE" in child.requests[0][0]["content"]

    headless(monkeypatch, child, resume, resume=path.stem)


def test_legacy_mode_resumes_normally(tmp_path, monkeypatch):
    from ayder_cli.prompts import STANDARD_SYSTEM_PROMPT
    from tests.core.test_session import session_file

    env = exit_project(tmp_path, monkeypatch)
    metadata_only(env)
    user = {"role": "user", "content": "saved question"}
    path = session_file(
        env.work, agent_mode=True, permissions=["r"],
        messages=[{"role": "system", "content": "STALE_786"}, user],
    )

    async def resume(app, pilot):
        assert app.messages[0]["content"].startswith(STANDARD_SYSTEM_PROMPT)
        assert app.messages[1:] == [user]
        assert app.chat_loop.config.permissions == {"r"}
        restored_tools(app)

    headless(monkeypatch, ScriptedProvider([chunk("done")]), resume, resume=path.stem)
    assert "agent_mode" not in json.loads(path.read_text())
