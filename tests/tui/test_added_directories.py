"""Session directories through the TUI, file tools and real agent runs."""

import asyncio
import json
import threading

import pytest

from ayder_cli.core.context import PathOutsideSandboxError
from ayder_cli.core.result import ToolError
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tools.builtins.context import _get_context_dir
from ayder_cli.tools.builtins.notes import _get_notes_dir
from ayder_cli.tools.builtins.tasks import _get_tasks_dir
from ayder_cli.tools.builtins.utils_tools import manage_environment_vars
from ayder_cli.tui.screens import CLIConfirmScreen
from ayder_cli.tui.widgets import ChatView, _SubmitTextArea
from tests.agents.test_integration import (
    DENIAL,
    KEPT,
    HoldCancellation,
    calls,
    role,
    tool_results,
    write,
)
from tests.agents.test_worktree_isolation import _init_repo, needs_git
from tests.conversations import history
from tests.core.test_session import DEFINITION, session_file
from tests.loops.turn_fakes import LimitedProvider, ScriptedProvider, Stall, chunk
from tests.tools.plugin_fixtures import write_plugin
from tests.tools.test_skill_tool import _write_skill
from tests.tui.test_agent_contexts import (
    agent,
    clear_finished,
    dispatch,
    entered,
    exit_project,
    headless,
    project,
    saved,
)
from tests.tui.test_agent_visibility import (
    agent_app,
    setup_case,
    wait_for_child,
)
from tests.tui.pilot_wait import until
from tests.tui.test_context_skills import _serve
from tests.tui.test_manual_context import _lines, _type
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit

BRANCHES = [False, pytest.param(True, marks=needs_git)]


@pytest.fixture(autouse=True)
def isolated(tmp_path, install_global_plugins, monkeypatch):
    install_global_plugins()
    monkeypatch.setattr("ayder_cli.core.context.SCRATCH_BASE", tmp_path / "scratch")
    monkeypatch.setattr("ayder_cli.tui.get_log_dir", lambda: tmp_path)


def folder(root, name="other"):
    path = root / name
    path.mkdir()
    (path / "marker.txt").write_text("EXTERNAL_TOKEN\n")
    return path.resolve()


def read(directory):
    return "read_file", {"file_path": str(directory / "marker.txt")}


def reply(app):
    return app.query_one(ChatView).messages[-1]["content"]


def add(app, path):
    app._handle_command(f"/addir {path}")


def prepare_agent(env, branch):
    if branch:
        _init_repo(env.work)
    role(env.work / ".ayder/agents", KEPT)
    return {"branch_name": "agent/external"} if branch else {}


@pytest.mark.asyncio
async def test_add_and_list_resolved_directories(tmp_path, monkeypatch):
    env, app = project(tmp_path, monkeypatch, None)
    a = folder(tmp_path, "with spaces")
    b = folder(env.home)
    c = folder(tmp_path, "third")
    (env.work / "alias").symlink_to(c)
    (c / "nested").mkdir()
    async with app.run_test(size=(120, 80)) as pilot:
        await _submit(app, pilot, "/addir ../with spaces")
        assert str(a) in reply(app)
        for raw, target in [("~/other", b), ("alias", c)]:
            add(app, raw)
            assert str(target) in reply(app)
        for path in [
            c,
            "alias/nested",
            ".",
            env.work,
            app.registry.project_ctx.scratch_dir,
        ]:
            add(app, path)
            assert "already" in reply(app).lower()
        app._handle_command("/addir")
        assert all(reply(app).count(str(item)) == 1 for item in (a, b, c))
        assert "/addir" in app.commands
        from ayder_cli.tui.commands import COMMAND_HELP

        assert "/addir <directory>" in COMMAND_HELP.get("/addir", ("",))[0]
        assert app.chat_loop.llm.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,reason",
    [("missing", "exist"), ("file", "not a directory"), ("loop", "resolve")],
)
async def test_add_reports_bad_directory(tmp_path, monkeypatch, name, reason):
    env, app = project(tmp_path, monkeypatch, None)
    (env.work / "file").touch()
    (env.work / "loop").symlink_to("loop")
    async with app.run_test():
        add(app, name)
        assert reason in reply(app).lower()
        app._handle_command("/addir")
        assert "no added" in reply(app).lower()


@pytest.mark.asyncio
async def test_main_file_tools_use_added_directory(tmp_path, monkeypatch):
    env, app = project(tmp_path, monkeypatch, None)
    other = folder(tmp_path)
    (env.work / "alias").symlink_to(other)
    (other / "escape").symlink_to(folder(tmp_path, "outside"))
    execute = app.registry.execute
    async with app.run_test():
        assert isinstance(execute(*read(other)), ToolError)
        add(app, other)
        for path in ("../other/marker.txt", "alias/marker.txt"):
            result = execute("read_file", {"file_path": path})
            assert "EXTERNAL_TOKEN" in result and str(other / "marker.txt") in result
        assert isinstance(execute(*read(other / "escape")), ToolError)
        target = other / "created.txt"
        execute(*write(target))
        assert target.read_text() == "mark"
        matches = execute(
            "search_codebase", {"pattern": "mark", "directory": str(other)}
        )
        assert str(target) in matches
        info = json.loads(execute("file_explorer", {"path": str(target)}))
        assert info["path"] == str(target)
        assert "created.txt" in json.loads(
            execute("file_explorer", {"path": str(other)})
        )


@pytest.mark.asyncio
async def test_project_resolution_stays_local(tmp_path, monkeypatch):
    env, app = project(tmp_path, monkeypatch, None)
    other = folder(tmp_path)
    (other / "only.txt").touch()
    (env.work / "marker.txt").write_text("local\n")
    async with app.run_test():
        add(app, "..")
        execute = app.registry.execute
        result = execute("read_file", {"file_path": "marker.txt"})
        assert "local" in result and str(env.work) not in result
        assert isinstance(execute("read_file", {"file_path": "only.txt"}), ToolError)
        assert "marker.txt" in json.loads(execute("file_explorer", {}))
        assert "other" not in json.loads(execute("file_explorer", {}))
        assert str(other) not in execute(
            "search_codebase", {"pattern": "EXTERNAL_TOKEN"}
        )


@pytest.mark.asyncio
async def test_metadata_and_env_keep_original_bounds(tmp_path, monkeypatch):
    env, app = project(tmp_path, monkeypatch, None)
    other = folder(tmp_path)
    ctx = app.registry.project_ctx
    harness = env.work / ".ayder"
    harness.mkdir(exist_ok=True)
    async with app.run_test():
        add(app, other)
        for target in (other, ctx.scratch_dir, env.work / "local"):
            target.mkdir(exist_ok=True)
            for name, lookup in [
                ("notes", _get_notes_dir),
                ("tasks", _get_tasks_dir),
                ("context", _get_context_dir),
            ]:
                link = harness / name
                link.symlink_to(target)
                if target == other:
                    with pytest.raises(PathOutsideSandboxError):
                        lookup(ctx)
                else:
                    assert lookup(ctx) == target
                link.unlink()
            data = target / "vars"
            data.write_text("MARKER=kept\n")
            link = env.work / ".env"
            link.symlink_to(data)
            result = manage_environment_vars(
                ctx, mode="validate", variable_name="MARKER"
            )
            assert isinstance(result, ToolError) is (target == other)
            assert data.read_text() == "MARKER=kept\n"
            link.unlink()


@pytest.mark.asyncio
async def test_added_tree_is_not_discovered(tmp_path, monkeypatch):
    env = setup_case(tmp_path, monkeypatch, "tag")
    other = folder(tmp_path)
    for base, name in [(env.work, "localset"), (other, "externalset")]:
        role(base / ".ayder/agents", name=name)
        _write_skill(base, name)
        write_plugin(base / ".ayder/plugins", name, tags=("core",))
    main = ScriptedProvider([chunk("ack")])
    child = ScriptedProvider([chunk("done")])
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: main)
    app = agent_app(main)
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: child)
    async with app.run_test() as pilot:
        add(app, other)
        names = {row["name"] for row in (await agent(app))["agents"]}
        assert "localset" in names and "externalset" not in names
        await dispatch(app, name="localset")
        await wait_for_child(app, pilot, 1)
        for schemas in (app.registry.get_schemas(), child.schemas[0]):
            tools = {s["function"]["name"] for s in schemas}
            assert "localset_tool" in tools
            assert "externalset_tool" not in tools and "addir" not in tools
        skills = {info.name for info in app.registry.skill_scope.all_skills()}
        assert "localset" in skills and "externalset" not in skills


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", BRANCHES)
async def test_agent_reads_and_writes_shared_file(tmp_path, monkeypatch, branch):
    other = folder(tmp_path)
    held = Stall()
    child = ScriptedProvider(
        [calls(read(other))],
        [calls(write(other / "written"), write("local"))],
        [held, chunk("done")],
    )
    env, app = project(tmp_path, monkeypatch, child)
    options = prepare_agent(env, branch)
    async with app.run_test() as pilot:
        add(app, other)
        await dispatch(app, **options)
        try:
            await entered(held)
            assert "EXTERNAL_TOKEN" in tool_results(child)[0]
            assert (other / "written").read_text() == "mark"
            root = env.work
            if branch:
                root /= app._agent_registry.read_result(1)["worktree_path"]
                assert not (env.work / "local").exists()
            assert (root / "local").read_text() == "mark"
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 1)


async def submit_turn(app, pilot):
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = "inspect"
    await pilot.press("enter")


@pytest.mark.asyncio
async def test_main_edit_requires_approval(tmp_path, monkeypatch):
    other = folder(tmp_path)
    target = other / "created"
    main = ScriptedProvider([calls(write(target))], [chunk("done")])
    _, app = project(tmp_path, monkeypatch, None, main, grants="r")
    async with app.run_test() as pilot:
        add(app, other)
        await submit_turn(app, pilot)
        while main.calls < 2 and not isinstance(app.screen, CLIConfirmScreen):
            await pilot.pause()
        assert isinstance(app.screen, CLIConfirmScreen) and not target.exists()
        await pilot.press("enter")
        await _settle(app, pilot)
        assert target.is_file() and target.read_text() == "mark"


@pytest.mark.asyncio
async def test_agent_scratch_only_exemption(tmp_path, monkeypatch):
    other = folder(tmp_path)
    held = Stall()
    child = ScriptedProvider([held], [chunk("done")])
    env, app = project(tmp_path, monkeypatch, child, grants="r")
    role(env.work / ".ayder/agents")
    scratch = app.registry.project_ctx.scratch_dir
    (scratch / "alias").symlink_to(other)
    child.iterations[0].append(
        calls(write(other / "out"), write(scratch / "alias/out"), write(scratch / "ok"))
    )
    async with app.run_test() as pilot:
        await dispatch(app)
        try:
            await entered(held)
            add(app, other)
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 1)
        assert tool_results(child)[:2] == [DENIAL, DENIAL]
        assert not (other / "out").exists()
        assert (scratch / "ok").read_text() == "mark"
        assert app._pending_confirmation is None


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", BRANCHES)
async def test_working_agent_gets_next_read(tmp_path, monkeypatch, branch):
    other = folder(tmp_path)
    held = Stall()
    child = ScriptedProvider(
        [calls(read(other))], [held, calls(read(other))], [chunk("done")]
    )
    env, app = project(tmp_path, monkeypatch, child)
    options = prepare_agent(env, branch)
    async with app.run_test() as pilot:
        await dispatch(app, **options)
        try:
            await entered(held)
            assert "Security Error" in tool_results(child)[0]
            add(app, other)
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 1)
        assert "EXTERNAL_TOKEN" in tool_results(child, 2)[-1]


@pytest.mark.asyncio
async def test_worker_sees_published_addition(tmp_path, monkeypatch):
    a, b = folder(tmp_path), folder(tmp_path, "second")
    _, app = project(tmp_path, monkeypatch, None)
    ready = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def pair():
        return [app.registry.execute(*read(base)) for base in (a, b)]

    def worker():
        try:
            before = pair()
        finally:
            loop.call_soon_threadsafe(ready.set)
        release.wait()
        return before, pair()

    async with app.run_test():
        add(app, a)
        task = asyncio.create_task(asyncio.to_thread(worker))
        try:
            await ready.wait()
            add(app, b)
        finally:
            release.set()
        before, after = await task
        assert isinstance(before[1], ToolError)
        assert all("EXTERNAL_TOKEN" in result for result in [before[0], *after])


@pytest.mark.asyncio
async def test_clear_keeps_directories(tmp_path, monkeypatch):
    a, b = folder(tmp_path), folder(tmp_path, "second")
    held = Stall()
    hold = held.release = HoldCancellation()
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([held]))
    role(env.work / ".ayder/agents", KEPT)
    async with app.run_test() as pilot:
        add(app, a)
        await dispatch(app)
        try:
            await entered(held)
            app._handle_command("/clear")
            finished = asyncio.Event()
            app.request_turn(prepare=finished.set, run_loop=False)
            await hold.stopping.wait()
            add(app, b)
        finally:
            hold.finish.set()
            hold.set()
        await finished.wait()
        await _settle(app, pilot)
        app._handle_command("/addir")
        for path in (a, b):
            assert str(path) in reply(app)
            assert "EXTERNAL_TOKEN" in app.registry.execute(*read(path))


def system(provider, index=0):
    return provider.requests[index][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scratch", [True, False])
async def test_tui_requests_and_refusals_offer_addir(tmp_path, monkeypatch, scratch):
    if not scratch:
        (tmp_path / "scratch").touch()
    other = folder(tmp_path)
    main = ScriptedProvider([calls(read(other))], [chunk("done")])
    child = ScriptedProvider([calls(read(other))], [chunk("done")])
    env, app = project(tmp_path, monkeypatch, child, main)
    role(env.work / ".ayder/agents")
    async with app.run_test() as pilot:
        assert (app.registry.project_ctx.scratch_dir is not None) is scratch
        await _submit(app, pilot, "inspect")
        await dispatch(app)
        await wait_for_child(app, pilot, 1)
        for provider in (main, child):
            assert "/addir" in system(provider)
            assert "/addir" in tool_results(provider)[0]


@pytest.mark.asyncio
async def test_next_request_uses_new_environment(tmp_path, monkeypatch):
    a, b = folder(tmp_path), folder(tmp_path, "second")
    env = setup_case(tmp_path, monkeypatch, "tag")
    (env.work / "alias").symlink_to(a)
    held = Stall()
    main = ScriptedProvider([held, calls(read(a))], [chunk("done")], [chunk("again")])
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: main)
    app = agent_app(main, system_prompt_override="Custom base.")
    async with app.run_test() as pilot:
        await submit_turn(app, pilot)
        try:
            await entered(held)
            add(app, a)
        finally:
            held.release.set()
        await _settle(app, pilot)
        assert str(a) not in system(main)
        assert str(a) in system(main, 1)
        before = app.conversation.revision
        add(app, "alias")
        assert app.conversation.revision == before
        add(app, b)
        await _command(app, pilot, "/model updated")
        await _command(app, pilot, "/clear")
        await _submit(app, pilot, "again")
        prompt = system(main, -1)
        assert prompt.startswith("Custom base.")
        assert prompt.count(str(a)) == prompt.count(str(b)) == 1
        start = next(
            line
            for line in system(main).splitlines()
            if line.startswith("Session start:")
        )
        assert start in prompt
        assert app.model == "updated"


@pytest.mark.asyncio
@pytest.mark.parametrize("room", [False, True], ids=["room-gone", "room-left"])
async def test_addir_during_automatic_summary(tmp_path, monkeypatch, room):
    """Baseline regression: no summary comes before the second request. The directory is there at
    once while one is written, and whether it goes in is decided with the longer system prompt."""
    held = Stall()
    summary = [held]
    main = LimitedProvider([chunk("z" * 8000)], [chunk("Fine.")], limits=None, summaries=(summary,))
    _, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("unused")]), main)
    long_name = tmp_path.joinpath(*("d" * 240,) * 3)
    long_name.mkdir(parents=True)
    question = {"role": "user", "content": "And now?"}
    render = app.chat_loop.context.budget.render

    def with_summary(length: int) -> int:
        """The characters of the shortest request after a fold with a summary so long."""
        now = app.conversation.snapshot
        view = now.folded(len(now), "s" * length).prefix(request=False)
        return render([*view, {"role": "user", "content": "x"}])

    async with app.run_test() as pilot:
        await _submit(app, pilot, "Hi")
        # The next request fits, the one for its summary just so, and a reply does not.
        window = render([*history(app), question]) // 4 + 170
        await _serve(app, pilot, main, window)
        await _type(app, pilot, "And now?")
        await until(pilot, lambda: main.calls == 2)
        assert main.kinds == ["request", "summary"]
        view, length = app.conversation.snapshot.view(), 7950
        fitted = with_summary(length) < 4 * window
        try:
            add(app, long_name)
            assert str(long_name) in app.conversation.snapshot.system
            assert fitted and with_summary(length) >= 4 * window
        finally:
            summary.append(chunk("THE SUMMARY" if room else "s" * length))
            held.release.set()
        await _settle(app, pilot)

        sent, now = main.requests[2], app.conversation.snapshot
        assert str(long_name) in sent[0]["content"] and str(long_name) not in view[0]["content"]
        if room:
            [folded] = sent[1:]
            assert "THE SUMMARY" in folded["content"] and "And now?" in folded["content"]
            assert now.progress.last_compacted_fixed_chars == render(sent[:1]) + len(
                json.dumps(question, separators=(",", ":"))
            )
        else:
            assert sent[1:] == view[1:] and now.checkpoint is None
            assert "No prompt would fit beside the summary" in _lines(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", BRANCHES)
async def test_running_agent_keeps_prompt_until_followup(tmp_path, monkeypatch, branch):
    a, b = folder(tmp_path), folder(tmp_path, "second")
    held = Stall()
    child = ScriptedProvider(
        [held, calls(read(b))], [chunk("first answer")], [chunk("again")]
    )
    env, app = project(tmp_path, monkeypatch, child)
    options = prepare_agent(env, branch)
    async with app.run_test() as pilot:
        add(app, a)
        key = await dispatch(app, **options)
        try:
            await entered(held)
            add(app, b)
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 1)
        assert "EXTERNAL_TOKEN" in tool_results(child)[0]
        for i in (0, 1):
            assert str(a) in system(child, i) and str(b) not in system(child, i)
        assert await dispatch(app, task="again", context_id=key) == key
        await wait_for_child(app, pilot, 2)
        assert str(a) in system(child, 2) and str(b) in system(child, 2)
        assert {"role": "assistant", "content": "first answer"} in child.requests[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_context", [True, False])
async def test_waiting_run_builds_current_environment(
    tmp_path, monkeypatch, same_context
):
    other = folder(tmp_path)
    held = Stall()
    child = ScriptedProvider([held, chunk("first answer")], [chunk("second answer")])
    env, app = project(tmp_path, monkeypatch, child, slots=2 if same_context else 1)
    role(env.work / ".ayder/agents", KEPT)
    role(env.work / ".ayder/agents", KEPT, name="b")
    async with app.run_test() as pilot:
        key = await dispatch(app)
        try:
            await entered(held)
            if same_context:
                await dispatch(app, task="again", context_id=key)
            else:
                await dispatch(app, name="b")
            assert app._agent_registry.read_result(2)["status"] == "queued"
            add(app, other)
        finally:
            held.release.set()
        await wait_for_child(app, pilot, 2)
        assert str(other) not in system(child)
        assert str(other) in system(child, 1)


def notices(app):
    return "\n".join(item["content"] for item in app.query_one(ChatView).messages)


def test_quit_resume_added_directories(tmp_path, monkeypatch):
    env = exit_project(tmp_path, monkeypatch)
    other = folder(tmp_path)
    (env.work / "alias").symlink_to(other)
    role(env.work / ".ayder/agents")
    held = Stall()

    async def start(app, pilot):
        app.chat_loop.llm = ScriptedProvider([held, chunk("ok")])
        await submit_turn(app, pilot)
        try:
            await entered(held)
            add(app, "alias")
        finally:
            held.release.set()
        await _settle(app, pilot)

    path = saved(env, headless(monkeypatch, ScriptedProvider([chunk("unused")]), start))
    assert json.loads(path.read_text()).get("added_directories") == [str(other)]
    child = ScriptedProvider([calls(read(other))], [chunk("done")])

    async def resume(app, pilot):
        assert str(other) in notices(app)
        main = app.chat_loop.llm = ScriptedProvider(
            [calls(read(other))], [chunk("done")]
        )
        await _submit(app, pilot, "inspect")
        await dispatch(app)
        await wait_for_child(app, pilot, 1)
        for provider in (main, child):
            assert str(other) in system(provider)
            assert "EXTERNAL_TOKEN" in tool_results(provider)[0]

    headless(monkeypatch, child, resume, resume=path.stem)


def test_resume_names_skipped_and_restored_paths(tmp_path, monkeypatch):
    env = exit_project(tmp_path, monkeypatch)
    kept = folder(tmp_path, "kept")
    recreated = folder(tmp_path, "recreated")
    missing = folder(tmp_path, "missing")
    file = folder(tmp_path, "regular")
    link = folder(tmp_path, "redirected")
    parent = tmp_path / "parent"
    parent.mkdir()
    nested = folder(parent, "nested")
    original = [kept, recreated, missing, file, link, nested]
    path = session_file(env.work, added_directories=list(map(str, original)))
    for directory in original[1:]:
        (directory / "marker.txt").unlink()
        directory.rmdir()
    folder(tmp_path, "recreated")
    file.touch()
    new = folder(tmp_path, "destination")
    link.symlink_to(new)
    parent.rmdir()
    destination = tmp_path / "new_parent"
    destination.mkdir()
    new_nested = folder(destination, "nested")
    parent.symlink_to(destination)

    async def resume(app, pilot):
        shown = notices(app)
        assert all(str(item) in shown for item in [*original, new, new_nested])
        prompt = history(app)[0]["content"]
        for target in (kept, recreated):
            assert str(target) in prompt
            assert "EXTERNAL_TOKEN" in app.registry.execute(*read(target))
        for target in (missing, file, link, nested, new, new_nested):
            assert str(target) not in prompt
            assert isinstance(app.registry.execute(*read(target)), ToolError)
        await _submit(app, pilot, "save this turn")

    headless(monkeypatch, ScriptedProvider([chunk("unused")]), resume, resume=path.stem)
    assert json.loads(path.read_text()).get("added_directories") == [
        str(kept),
        str(recreated),
    ]


def test_agent_only_resume_announces_directories(tmp_path, monkeypatch):
    env = exit_project(tmp_path, monkeypatch)
    other = folder(tmp_path)
    path = session_file(
        env.work,
        messages=[],
        session_agents=[DEFINITION],
        added_directories=[str(other)],
    )
    child = ScriptedProvider([chunk("done")])

    async def resume(app, pilot):
        assert str(other) in notices(app)
        await dispatch(app)
        await wait_for_child(app, pilot, 1)
        assert str(other) in system(child)

    headless(monkeypatch, child, resume, resume=path.stem)


def test_add_alone_does_not_trigger_save(tmp_path, monkeypatch):
    env = exit_project(tmp_path, monkeypatch)
    other = folder(tmp_path)
    child = ScriptedProvider([chunk("unused")])

    async def fresh(app, pilot):
        add(app, other)

    headless(monkeypatch, child, fresh)
    assert not list((env.work / ".ayder/sessions").glob("*.json"))
    path = session_file(
        env.work,
        messages=[
            {"role": "system", "content": "previous"},
            {"role": "user", "content": "hi"},
        ],
    )
    original = path.read_bytes()

    async def resume(app, pilot):
        app._handle_command("/clear")
        await clear_finished(app)
        add(app, other)

    headless(monkeypatch, child, resume, resume=path.stem)
    assert path.read_bytes() == original


def test_legacy_session_starts_without_extra_access(tmp_path, monkeypatch):
    from ayder_cli.core.context import new_scratch_dir

    env = exit_project(tmp_path, monkeypatch)
    other = folder(tmp_path)
    scratch = new_scratch_dir(env.work).resolve()
    path = session_file(env.work, scratch_dir=str(scratch))
    for root in (env.work, scratch):
        (root / "marker.txt").write_text("original")

    async def resume(app, pilot):
        for root in (env.work, scratch):
            assert "original" in app.registry.execute(*read(root))
        assert isinstance(app.registry.execute(*read(other)), ToolError)

    headless(monkeypatch, ScriptedProvider([chunk("unused")]), resume, resume=path.stem)
