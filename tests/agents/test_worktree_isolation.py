"""Worktree isolation lifecycle (spec 05, Task 5)."""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ayder_cli.core.result import ToolError
from tests.agents.test_integration import (
    calls, dispatch, result_of, role, session, tool_results, write,
)
from tests.loops.turn_fakes import Stall, chunk

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _init_repo(path):
    root = str(path)
    subprocess.run(["git", "-c", "init.defaultBranch=main", "init", root],
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
    with open(os.path.join(root, "README.md"), "w") as f:
        f.write("seed\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=root, capture_output=True, check=True)
    return root


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()


def _branch_session(tmp_path, monkeypatch, *scripts, slots=1, init=True):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, *(scripts or ([chunk("ok")],)), slots=slots
    )
    repo = tmp_path / "project"
    if init:
        _init_repo(repo)
    role(folder)
    return repo, registry, provider, request


def _marker(repo, branch="dev"):
    _git(repo, "switch", "-c", branch)
    (repo / "DEVMARK").write_text("branch marker")
    _git(repo, "add", "DEVMARK")
    _git(repo, "commit", "-m", "marker")
    _git(repo, "switch", "main")
    return _git(repo, "rev-parse", branch)


_READ_MARKER = ("read_file", {"file_path": "DEVMARK"})


async def _refusal(registry, provider, request, **options):
    before = [row["run_id"] for row in registry.snapshot()]
    calls_before = provider.calls
    owners = {key: set(live.history.names) for key, live in registry._contexts.items()}
    reply = await request("call", name="a", task="inspect", **options)
    assert isinstance(reply, ToolError), reply
    assert before == [row["run_id"] for row in registry.snapshot()]
    assert calls_before == provider.calls
    assert owners == {key: live.history.names for key, live in registry._contexts.items()}
    return reply


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bad..name", "-x", "missing", "unborn", "main", "other"])
async def test_refuse_invalid_branch_at_call(tmp_path, monkeypatch, case):
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, init=case != "unborn"
    )
    target = "agent/x"
    expected = case
    options = {}
    if case == "other":
        outside = tmp_path / "other checkout"
        _git(repo, "worktree", "add", "-b", target, str(outside), "main")
        expected = str(outside.resolve())
    elif case == "missing":
        options["base_branch"] = "no-base"
        expected = "branch not found: no-base"
    elif case == "unborn":
        _git(repo, "init", "-b", "main")
        expected = "branch not found:"
    else:
        target = case
    reply = await _refusal(
        registry, provider, request, branch_name=target, context="preserved", **options
    )
    assert expected in reply


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["dev", "missing"])
async def test_existing_branch_ignores_supplied_base(tmp_path, monkeypatch, base):
    repo, _, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(_READ_MARKER)], [chunk("ok")]
    )
    _git(repo, "branch", "dev")
    _marker(repo, "agent/x")
    reply = await dispatch(request, branch_name="agent/x", base_branch=base)
    await result_of(request)
    assert "branch marker" in tool_results(provider)[0]
    assert base in reply and "not applied" in reply


@needs_git
@pytest.mark.asyncio
async def test_existing_branch_without_base_notice(tmp_path, monkeypatch):
    repo, _, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(_READ_MARKER)], [chunk("ok")]
    )
    _marker(repo, "agent/x")
    reply = await dispatch(request, branch_name="agent/x")
    await result_of(request)
    assert "branch marker" in tool_results(provider)[0]
    assert "not applied" not in reply


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tag", "sha", "remote"])
async def test_explicit_commit_bases(tmp_path, monkeypatch, kind):
    repo, _, _, request = _branch_session(tmp_path, monkeypatch)
    commit = _marker(repo)
    _git(repo, "tag", "release", commit)
    _git(repo, "update-ref", "refs/remotes/origin/topic", commit)
    _git(repo, "update-ref", "refs/remotes/origin/agent/x", "main")
    base = {"tag": "release", "sha": commit, "remote": "refs/remotes/origin/topic"}[kind]
    reply = await dispatch(request, branch_name="agent/x", base_branch=base)
    await result_of(request)
    assert _git(repo, "rev-parse", "refs/heads/agent/x") == commit
    assert "not applied" not in reply


@needs_git
@pytest.mark.asyncio
async def test_local_default_wins(tmp_path, monkeypatch):
    repo, _, _, request = _branch_session(tmp_path, monkeypatch)
    commit = _marker(repo)
    _git(repo, "update-ref", "refs/remotes/origin/dev", "main")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev")
    await dispatch(request, branch_name="agent/x")
    await result_of(request)
    assert _git(repo, "rev-parse", "refs/heads/agent/x") == commit


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["", "  ", " agent/x "])
async def test_trimmed_and_blank_branches(tmp_path, monkeypatch, branch):
    repo, _, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(_READ_MARKER)], [chunk("ok")]
    )
    (repo / "DEVMARK").write_text("project only")
    await dispatch(request, branch_name=branch)
    result = await result_of(request)
    if branch.strip():
        assert result["branch_name"] == "agent/x"
        assert _git(repo, "rev-parse", "refs/heads/agent/x") == _git(repo, "rev-parse", "main")
    else:
        assert "project only" in tool_results(provider)[0]
        assert "worktree_path" not in result
        assert not (repo / ".ayder/worktrees").exists()


@needs_git
@pytest.mark.asyncio
async def test_branch_run_without_commit_settles_error(tmp_path, monkeypatch):
    repo, _, _, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("wip.txt"))], [chunk("started")]
    )
    await dispatch(request, branch_name="agent/nocommit")
    result = await result_of(request)
    assert result["status"] == "error" and "commit" in result["error"]
    path = repo / result["worktree_path"]
    assert path.is_dir() and (path / "wip.txt").exists()
    assert "agent/nocommit" in _git(repo, "worktree", "list")


@needs_git
@pytest.mark.asyncio
async def test_two_coders_isolated_committed_and_cleaned(tmp_path, monkeypatch):
    first, second = Stall(), Stall()
    repo, _, _, request = _branch_session(
        tmp_path, monkeypatch, [first, chunk("a")], [second, chunk("b")], slots=2
    )
    try:
        for rid, (branch, stall) in enumerate(zip(("a", "b"), (first, second)), 1):
            await dispatch(request, rid, branch_name=f"agent/{branch}")
            await stall.entered.wait()
            path = Path((await request("read_result", run_id=rid))["worktree_path"])
            (path / branch).write_text(branch)
            _git(path, "add", branch)
            _git(path, "commit", "-m", f"work {rid}")
    finally:
        first.release.set()
        second.release.set()
    for rid, branch in enumerate(("a", "b"), 1):
        result = await result_of(request, rid)
        assert result["status"] == "done"
        assert _git(repo, "show", f"agent/{branch}:{branch}") == branch
        assert not Path(result["worktree_path"]).exists()
        assert result["note_path"] and Path(result["note_path"]).is_file()
    assert ".ayder/worktrees" not in _git(repo, "worktree", "list")
    assert ".ayder/worktrees" not in _git(repo, "status", "--porcelain")


@needs_git
@pytest.mark.asyncio
async def test_worktree_path_in_payload(tmp_path, monkeypatch):
    repo, _, _, request = _branch_session(tmp_path, monkeypatch)
    reply = await dispatch(request, branch_name="agent/feat")
    payload = await result_of(request)
    path = payload.get("worktree_path", "")
    assert path.startswith(".ayder/worktrees/feat-") and path in reply
    assert not (repo / path).exists()


@needs_git
@pytest.mark.asyncio
async def test_base_branch_param_used(tmp_path, monkeypatch):
    repo, _, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(_READ_MARKER)], [chunk("ok")]
    )
    commit = _marker(repo)
    await dispatch(request, branch_name="agent/fromdev", base_branch="dev")
    await result_of(request)
    assert "branch marker" in tool_results(provider)[0]
    assert _git(repo, "rev-parse", "agent/fromdev") == commit


@pytest.mark.asyncio
async def test_non_git_dir_fails_fast(tmp_path, monkeypatch):
    repo, registry, provider, request = _branch_session(tmp_path, monkeypatch, init=False)
    error = await _refusal(registry, provider, request, branch_name="agent/x")
    assert "git repository" in error.lower()
    assert not (repo / ".ayder/worktrees").exists()


@needs_git
@pytest.mark.asyncio
async def test_queued_branch_run_cancelled_creates_no_worktree(tmp_path, monkeypatch):
    stall = Stall()
    repo, _, _, request = _branch_session(tmp_path, monkeypatch, [stall, chunk("ok")])
    try:
        await dispatch(request, branch_name="agent/first")
        await stall.entered.wait()
        await dispatch(request, 2, branch_name="agent/second")
        assert (await request("stop", run_id=2))["cancelled"] == [2]
        assert (await result_of(request, 2))["status"] == "cancelled"
        assert not _git(repo, "branch", "--list", "agent/second")
        assert "agent/second" not in _git(repo, "worktree", "list")
    finally:
        stall.release.set()
    await result_of(request)


async def _locked_checkout(tmp_path, monkeypatch):
    busy = Stall()
    repo, registry, _, request = _branch_session(
        tmp_path, monkeypatch, [busy, chunk("ok")]
    )
    try:
        await dispatch(request, branch_name="agent/x")
        await busy.entered.wait()
        path = repo / registry.read_result(1)["worktree_path"]
        _git(repo, "worktree", "lock", str(path))
    finally:
        busy.release.set()
    result = await result_of(request)
    return repo, registry, path, result


@needs_git
@pytest.mark.asyncio
async def test_atexit_prunes_only_session_worktrees(tmp_path, monkeypatch):
    repo, registry, path, _ = await _locked_checkout(tmp_path, monkeypatch)
    other = tmp_path / "external"
    _git(repo, "worktree", "add", "-b", "other", str(other))
    _git(repo, "worktree", "unlock", str(path))
    await asyncio.to_thread(registry._prune_session_worktrees)
    assert not path.exists()
    assert other.is_dir() and str(other) in _git(repo, "worktree", "list")


@needs_git
@pytest.mark.asyncio
async def test_locked_cleanup_stays_registered(tmp_path, monkeypatch):
    repo, registry, path, result = await _locked_checkout(tmp_path, monkeypatch)
    assert path.exists()
    _git(repo, "worktree", "unlock", str(path))
    await asyncio.to_thread(registry._prune_session_worktrees)
    assert not path.exists()
    assert "lock" in str(result).lower() and path.name in str(result)


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_checkout_changed_during_run_survives_cleanup(tmp_path, monkeypatch, replace):
    busy = Stall()
    repo, registry, _, request = _branch_session(
        tmp_path, monkeypatch, [busy, chunk("ok")]
    )
    try:
        await dispatch(request, branch_name="agent/x")
        await busy.entered.wait()
        path = repo / registry.read_result(1)["worktree_path"]
        if replace:
            _git(repo, "worktree", "remove", str(path))
            _git(repo, "worktree", "add", str(path), "agent/x")
        else:
            _git(path, "checkout", "-b", "other")
        (path / "preserve").write_text("external")
    finally:
        busy.release.set()
    result = await result_of(request)
    assert path.is_dir()
    assert path.name in str(result) and "agent/x" in str(result)
    assert ("replaced" if replace else "other") in str(result)
    await asyncio.to_thread(registry._prune_session_worktrees)
    assert (path / "preserve").read_text() == "external"
    assert str(path) in _git(repo, "worktree", "list")


@needs_git
@pytest.mark.asyncio
async def test_call_threads_base_branch_to_create_run(tmp_path, monkeypatch):
    repo, registry, _, request = _branch_session(tmp_path, monkeypatch)
    commit = _marker(repo)
    await dispatch(request, branch_name="agent/x", base_branch="dev")
    await result_of(request)
    assert _git(repo, "rev-parse", "agent/x") == commit
    assert registry._runs[1].timeout == registry._agent_timeout
    await dispatch(request, 2, timeout_s=1200)
    await result_of(request, 2)
    assert registry._runs[2].timeout == 1200


@needs_git
@pytest.mark.asyncio
async def test_worktree_agent_keeps_the_session_scratch_dir(tmp_path, monkeypatch):
    marker = tmp_path / "scratch" / "marker"
    _, _, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(("read_file", {"file_path": str(marker)}))],
        [chunk("ok")],
    )
    marker.write_text("shared scratch")
    await dispatch(request, branch_name="agent/scratch")
    await result_of(request)
    assert "shared scratch" in tool_results(provider)[0]


@needs_git
@pytest.mark.asyncio
async def test_no_commit_is_a_run_failure(tmp_path, monkeypatch):
    from tests.agents.test_integration import dispatch, result_of, role, session
    from tests.loops.turn_fakes import chunk

    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("review complete")])
    _init_repo(tmp_path / "project")
    role(folder)
    await dispatch(request, branch_name="agent/empty", base_branch="main")
    payload = await result_of(request)
    assert payload["error"] == "no commit on branch"
    assert payload.get("error_kind") == "run"


@needs_git
@pytest.mark.asyncio
async def test_bound_branch_followup(tmp_path, monkeypatch):
    from ayder_cli.core.result import ToolError
    from tests.agents.test_integration import KEPT, kept_call, result_of, role, session
    from tests.loops.turn_fakes import chunk

    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("first answer")], [chunk("second answer")]
    )
    _init_repo(tmp_path / "project")
    role(folder, KEPT)
    key = await kept_call(request, branch_name="agent/x", base_branch="main")
    for n in (1, 2):
        if n == 2:
            await kept_call(request, "again", key=key)
        result = await result_of(request, n)
        assert result["status"] == "done" and result["commits"] == 0
        assert result["result"] == ("first answer" if n == 1 else "second answer")
        assert result["branch_name"] == "agent/x"
        assert Path(result["worktree_path"]).is_dir()
        assert "agent/x" in _git(tmp_path / "project", "worktree", "list")
    assert "first answer" in str(provider.requests[1])
    reply = await request("call", name="a", task="move", context_id=key, branch_name="agent/y")
    assert isinstance(reply, ToolError) and "agent/x" in reply and key in reply
    assert len(registry.snapshot()) == 2


@needs_git
@pytest.mark.asyncio
async def test_branch_in_context_list(tmp_path, monkeypatch):
    from tests.agents.test_integration import KEPT, kept_call, result_of, role, session
    from tests.loops.turn_fakes import chunk

    busy = Stall()
    folder, _, _, request = session(tmp_path, monkeypatch, [busy, chunk("first answer")])
    _init_repo(tmp_path / "project")
    role(folder, KEPT)
    try:
        await dispatch(request, context="temp")
        await busy.entered.wait()
        key = await kept_call(request, branch_name="agent/x", base_branch="main")
        entry, = (await request())["agents"][0]["contexts"]
        assert "worktree_path" not in entry
    finally:
        busy.release.set()
    result = await result_of(request, 2)
    row, = (await request())["agents"]
    assert row.get("contexts")
    entry, = row["contexts"]
    assert entry["branch"] == "agent/x" and entry["id"] == key
    assert entry.get("worktree_path") == result["worktree_path"]


@needs_git
@pytest.mark.skipif(os.name != "posix", reason="uses a local post-checkout FIFO")
@pytest.mark.asyncio
async def test_stop_during_worktree_setup(tmp_path, monkeypatch):
    import shlex

    from tests.agents.test_integration import dispatch, result_of, role, session
    from tests.loops.turn_fakes import Stall, chunk

    stall = Stall()
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [stall, chunk("done")], [chunk("unexpected")], slots=2
    )
    repo = tmp_path / "project"
    _init_repo(repo)
    role(folder)
    role(folder, name="b")
    entered, release = tmp_path / "entered.fifo", tmp_path / "release.fifo"
    for pipe in (entered, release):
        os.mkfifo(pipe)
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        f"echo ready > {shlex.quote(str(entered))}\n"
        f"read reply < {shlex.quote(str(release))}\n"
    )
    hook.chmod(0o755)
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    # Opening both ends up front makes release safe even if checkout never starts.
    with entered.open("r+b", buffering=0) as reader, release.open("r+b", buffering=0) as writer:
        os.set_blocking(writer.fileno(), False)
        loop.add_reader(reader, ready.set)
        try:
            await dispatch(request)
            await asyncio.wait_for(stall.entered.wait(), 5)
            await dispatch(request, 2, "b", branch_name="agent/setup", base_branch="main")
            await asyncio.wait_for(ready.wait(), 10)
            assert (await request("read_result", run_id=2))["status"] == "working"
            listing = _git(repo, "worktree", "list", "--porcelain")
            location = listing.split("branch refs/heads/agent/setup")[0]
            checkout = Path(location.rsplit("worktree ", 1)[1].splitlines()[0])
            assert checkout.is_dir()
            assert registry.get_running_count("b") == 1
            assert registry.cancel("b")
            assert not registry._runs[2].done_event.is_set()
        finally:
            loop.remove_reader(reader)
            writer.write(b"continue\n")
            stall.release.set()
            if 2 in registry._runs:
                await asyncio.wait_for(registry._runs[2].done_event.wait(), 10)
    _assert_not_started(await result_of(request, 2), "cancelled")
    assert provider.calls == 1 and not checkout.exists()
    assert "agent/setup" not in _git(repo, "worktree", "list")


def _skill_in_layer(layer, name, marker):
    folder = layer / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\ndescription: {marker}\n---\n{marker}")


@needs_git
@pytest.mark.asyncio
async def test_tracked_extensions_excluded(tmp_path, monkeypatch, install_global_plugins):
    from ayder_cli.core import skills
    from ayder_cli.tools import mcp
    from tests.agents.test_integration import (
        calls, dispatch, offered, result_of, role, session, tool_results,
    )
    from tests.loops.turn_fakes import chunk
    from tests.tools.plugin_fixtures import write_plugin
    from tests.tools.test_mcp import configure, fake_client, tool

    install_global_plugins(dict(name="demo", tags=("core",), skills=("guide",)))
    _skill_in_layer(skills.USER_SKILLS_DIR, "personal", "USER_SKILL")
    _skill_in_layer(skills.PACKAGED_SKILLS_DIR, "builtin", "BUILTIN_SKILL")
    scripts = [
        [calls(("skill", {"action": "list"}))],
        [calls(("skill", {"action": "load", "name": "local"}))],
        [chunk("done")],
    ]
    folder, _, provider, request = session(tmp_path, monkeypatch, *scripts, *scripts)
    repo = tmp_path / "project"
    _init_repo(repo)
    monkeypatch.setattr(mcp, "_clients", {})
    _, factory = fake_client(monkeypatch, [[tool("search_remote")]] * 2)
    configure(repo, {"remote": {"url": "http://localhost/mcp"}})
    write_plugin(folder.parent / "plugins", "localext", tags=("core",), skills=("extra",))
    _skill_in_layer(folder.parent / "skills", "local", "PROJECT_SKILL")
    subprocess.run(["git", "add", "-f", ".ayder"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "extensions"], cwd=repo, check=True)
    role(folder, 'skills=["local","personal","builtin","plugin:guide","plugin:extra"]')
    await dispatch(request, branch_name="agent/x")
    await result_of(request)
    assert not factory.called
    await dispatch(request, 2)
    assert (await result_of(request, 2))["status"] == "done"
    factory.assert_called_once_with(repo.resolve())
    for index in (0, 3):
        names = offered(provider, index)
        assert {"demo_tool", "skill"} <= names
        assert ("localext_tool" in names) == (index == 3)
        assert ("search_remote" in names) == (index == 3)
        for catalog in (provider.requests[index][0]["content"], tool_results(provider, index + 1)[0]):
            assert all(item in catalog for item in ("personal", "builtin", "plugin:guide"))
            assert ("PROJECT_SKILL" in catalog) == (index == 3)
            assert ("plugin:extra" in catalog) == (index == 3)
        loaded = tool_results(provider, index + 2)[-1]
        assert ("PROJECT_SKILL" in loaded) == (index == 3)


@needs_git
@pytest.mark.asyncio
async def test_late_project_skill_cannot_shadow_user(
    tmp_path, monkeypatch, install_global_plugins
):
    from pathlib import Path

    from ayder_cli.core import skills
    from tests.agents.test_integration import calls, dispatch, result_of, role, session, tool_results
    from tests.loops.turn_fakes import Stall, chunk

    install_global_plugins()
    _skill_in_layer(skills.USER_SKILLS_DIR, "personal", "USER_BODY")
    stall = Stall()
    folder, _, provider, request = session(
        tmp_path, monkeypatch,
        [stall, calls(("skill", {"action": "load", "name": "personal"}))],
        [chunk("ok")],
    )
    _init_repo(tmp_path / "project")
    role(folder, 'skills=["personal"]')
    try:
        await dispatch(request, branch_name="agent/x")
        await stall.entered.wait()
        checkout = Path((await request("read_result", run_id=1))["worktree_path"])
        _skill_in_layer(checkout / ".ayder/skills", "personal", "CHECKOUT_BODY")
    finally:
        stall.release.set()
    await result_of(request)
    loaded = tool_results(provider)[0]
    assert "USER_BODY" in loaded and "CHECKOUT_BODY" not in loaded


@needs_git
@pytest.mark.asyncio
async def test_global_plugin_in_untracked_project(
    tmp_path, monkeypatch, install_global_plugins
):
    from tests.agents.test_integration import dispatch, offered, result_of, role, session
    from tests.loops.turn_fakes import chunk

    install_global_plugins(dict(name="demo", tags=("core",), skills=("guide",)))
    folder, _, provider, request = session(tmp_path, monkeypatch, [chunk("ok")])
    _init_repo(tmp_path / "project")
    _skill_in_layer(folder.parent / "skills", "local", "PROJECT_SKILL")
    role(folder, 'skills=["local","plugin:guide"]')
    await dispatch(request, branch_name="agent/x")
    await result_of(request)
    assert "demo_tool" in offered(provider)
    prompt = provider.requests[0][0]["content"]
    assert "plugin:guide" in prompt and "PROJECT_SKILL" not in prompt


@needs_git
@pytest.mark.asyncio
async def test_two_calls_one_free_branch(tmp_path, monkeypatch):
    import threading

    from ayder_cli.agents.tool import create_agent_handler

    occupied, winner = Stall(), Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [occupied, chunk("ok")], [winner, chunk("ok")]
    )
    barrier = threading.Barrier(2)
    handler = create_agent_handler(registry)

    def compete():
        barrier.wait()
        return handler(action="call", name="a", task="race", branch_name="agent/x")

    try:
        await dispatch(request)
        await occupied.entered.wait()
        replies = await asyncio.gather(asyncio.to_thread(compete), asyncio.to_thread(compete))
        failures = [r for r in replies if isinstance(r, ToolError)]
        assert len(failures) == 1 and "run #2" in failures[0], replies
        assert len(registry.snapshot()) == 2 and provider.calls == 1
        assert not _git(repo, "branch", "--list", "agent/x")
        occupied.release.set()
        await winner.entered.wait()
        assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2
    finally:
        occupied.release.set()
        winner.release.set()
        await registry.stop_and_settle()


@needs_git
@pytest.mark.asyncio
async def test_queued_temp_owns_until_stop(tmp_path, monkeypatch):
    stall = Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [stall, chunk("ok")], [chunk("ok")]
    )
    try:
        await dispatch(request)
        await stall.entered.wait()
        await dispatch(request, 2, branch_name="agent/x")
        refusal = await _refusal(registry, provider, request, branch_name="agent/x")
        assert "run #2" in refusal and "agent/x" in refusal
        assert not _git(repo, "branch", "--list", "agent/x")
        assert not (repo / ".ayder/worktrees").exists()
        assert (await request("stop", run_id=2))["cancelled"] == [2]
        await dispatch(request, 3, branch_name="agent/x")
    except BaseException:
        await registry.stop_and_settle()
        raise
    finally:
        stall.release.set()
    await result_of(request, 3)
    assert _git(repo, "branch", "--list", "agent/x")


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_first_base_survives_wait_and_join(tmp_path, monkeypatch, cancel_first):
    from tests.agents.test_integration import context_id

    stall = Stall()
    repo, registry, _, request = _branch_session(
        tmp_path, monkeypatch, [stall, chunk("ok")], [chunk("ok")]
    )
    role(repo / ".ayder/agents", name="b")
    original = _marker(repo)
    try:
        await dispatch(request)
        await stall.entered.wait()
        first = await dispatch(
            request, 2, branch_name="agent/x", context="preserved", base_branch="dev"
        )
        _git(repo, "switch", "dev")
        _git(repo, "commit", "--allow-empty", "-m", "advance")
        _git(repo, "switch", "main")
        join = await dispatch(
            request, 3, "b", context_id=context_id(first), base_branch="main"
        )
        assert "main" in join and "not applied" in join
        later = await dispatch(
            request, 4, "b", context_id=context_id(first), base_branch="missing"
        )
        assert "missing" in later and "not applied" in later
        assert not _git(repo, "branch", "--list", "agent/x")
        assert not (repo / ".ayder/worktrees").exists()
        if cancel_first:
            assert (await request("stop", run_id=2))["cancelled"] == [2]
    except BaseException:
        await registry.stop_and_settle()
        raise
    finally:
        stall.release.set()

    await result_of(request, 4)
    assert _git(repo, "rev-parse", "refs/heads/agent/x") == original


@needs_git
@pytest.mark.asyncio
async def test_context_exclusive_across_generations(tmp_path, monkeypatch):
    from tests.agents.test_integration import context_id, destroy

    stall = Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [stall, chunk("ok")], [chunk("ok")]
    )
    role(repo / ".ayder/agents", name="reviewer")
    try:
        key = context_id(await dispatch(
            request, branch_name="agent/x", context="preserved"
        ))
        await stall.entered.wait()
        await dispatch(request, 2, "reviewer", context_id=key)
        refusal = await _refusal(
            registry, provider, request, branch_name="agent/x", context="preserved"
        )
        assert all(part in refusal for part in (key, "a, reviewer", "run #1"))
    except BaseException:
        await registry.stop_and_settle()
        raise
    finally:
        stall.release.set()
    await result_of(request, 2)
    registry.new_generation()
    refusal = await _refusal(registry, provider, request, branch_name="agent/x")
    assert key in refusal and "reviewer" in refusal
    await destroy(request)
    await destroy(request, "reviewer")
    await dispatch(request, 3, branch_name="agent/x")
    await result_of(request, 3)


@needs_git
@pytest.mark.asyncio
async def test_three_project_reviews_overlap(tmp_path, monkeypatch):
    stalls = [Stall() for _ in range(3)]
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, *([stall, calls(_READ_MARKER)] for stall in stalls),
        [chunk("ok")], slots=3
    )
    (repo / "DEVMARK").write_text("project marker")
    try:
        for n, (name, stall) in enumerate(zip(("a", "b", "c"), stalls), 1):
            role(repo / ".ayder/agents", 'tools=["read_file"]', name)
            await dispatch(request, n, name)
            await stall.entered.wait()
        assert registry.active_count == 3
        assert not (repo / ".ayder/worktrees").exists()
    finally:
        for stall in stalls:
            stall.release.set()
    for n in (1, 2, 3):
        assert (await result_of(request, n))["status"] == "done"
    for i in (3, 4, 5):
        assert "project marker" in tool_results(provider, i)[0]


@needs_git
@pytest.mark.asyncio
async def test_same_leaf_distinct_dispatch_paths(tmp_path, monkeypatch):
    from tests.agents.test_integration import context_id

    first, second = Stall(), Stall()
    repo, registry, _, request = _branch_session(
        tmp_path, monkeypatch, [first, chunk("ok")], [second, chunk("ok")], slots=2
    )
    try:
        kept = await dispatch(request, branch_name="agent/fix", context="preserved")
        await first.entered.wait()
        temp = await dispatch(request, 2, branch_name="feat/fix")
        prefix = ".ayder/worktrees/fix-"
        assert prefix + context_id(kept) in kept
        assert prefix in temp
        await second.entered.wait()
        listing = _git(repo, "worktree", "list", "--porcelain")
        paths = []
        for n, reply in enumerate((kept, temp), 1):
            path = Path((await request("read_result", run_id=n))["worktree_path"])
            assert not path.is_absolute() and str(path) in reply
            assert str(repo / path) in listing
            assert path not in paths
            paths.append(path)
            assert not (path / "marker").exists()
            (path / "marker").write_text(str(n))
        assert [(p / "marker").read_text() for p in paths] == ["1", "2"]
    finally:
        first.release.set()
        second.release.set()
        await asyncio.gather(*(r.done_event.wait() for r in registry._runs.values()))
    for n, path in enumerate(paths, 1):
        assert (await result_of(request, n))["worktree_path"] == str(path)


@needs_git
@pytest.mark.asyncio
async def test_worktree_root_rejects_link_to_scratch(tmp_path, monkeypatch):
    repo, registry, provider, request = _branch_session(tmp_path, monkeypatch)
    (repo / ".ayder/worktrees").symlink_to(tmp_path / "scratch")
    reply = await _refusal(registry, provider, request, branch_name="agent/x")
    assert "worktrees" in reply
    assert not list((tmp_path / "scratch").iterdir())


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("join", [True, False])
@pytest.mark.parametrize("handler", [False, True])
async def test_admission_rechecks_changed_checkout(tmp_path, monkeypatch, join, handler):
    """Hold the handoff after a real probe, then complete creation or removal."""
    import threading

    from ayder_cli.agents.tool import create_agent_handler
    from ayder_cli.agents.worktree import BranchBinding, check_branch
    from tests.agents.test_integration import context_id

    occupied, active = Stall(), Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [occupied, chunk("ok")], [active, chunk("ok")],
        [chunk("ok")],
    )
    checked = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()

    class Handoff:
        """Forward all operations, gating only the second trip to the loop."""

        trips = 0

        def __getattr__(self, name):
            return getattr(registry, name)

        def _on_loop(self, fn):
            self.trips += 1
            if self.trips == 2:
                loop.call_soon_threadsafe(checked.set)
                resume.wait()
            return registry._on_loop(fn)

    target = "agent/x"
    key = None
    try:
        await dispatch(request)
        await occupied.entered.wait()
        first = await dispatch(
            request, 2, branch_name=target, context="preserved" if join else "temp"
        )
        if join:
            key = context_id(first)
        else:
            occupied.release.set()
            await active.entered.wait()
        branch = None if join else target
        opts = dict(branch_name=branch, context_id=key)
        if handler:
            call = create_agent_handler(Handoff())
            pending = asyncio.create_task(asyncio.to_thread(
                call, action="call", name="a", task="next", **opts
            ))
            await checked.wait()
        else:
            binding = registry.branch_binding(key, branch)
            proof = await asyncio.to_thread(check_branch, binding, None)
            assert proof.existing is not join
            assert bool(proof.checkouts) is not join

        if join:
            occupied.release.set()
            await active.entered.wait()
            assert _git(repo, "branch", "--list", target)
        else:
            active.release.set()
            await result_of(request, 2)
            assert target not in _git(repo, "worktree", "list")
        resume.set()
        if handler:
            reply = await pending
            assert not isinstance(reply, ToolError) and "run #3" in reply
        else:
            fresh = registry.create_run("a", "next", checked=proof, **opts)
            assert isinstance(fresh, BranchBinding), fresh
            assert len(registry.snapshot()) == 2
            proof = await asyncio.to_thread(check_branch, fresh, None)
            assert registry.create_run("a", "next", checked=proof, **opts) == 3
        active.release.set()
        await result_of(request, 3)
        assert provider.calls == 3
    finally:
        resume.set()
        occupied.release.set()
        active.release.set()
        await registry.stop_and_settle()


def _assert_not_started(result, status):
    assert result["status"] == status
    assert result.get("worktree_state") == "not_started"
    assert not {"worktree_path", "commits", "uncommitted"}.intersection(result)
    assert result["result"] and result["error"]


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("obstructed", [False, True])
async def test_no_checkout_result(tmp_path, monkeypatch, obstructed):
    from tests.agents.test_integration import context_id

    busy = Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [busy, chunk("ok")]
    )
    try:
        first = await dispatch(request, **(
            {} if obstructed else dict(branch_name="agent/x", context="preserved")
        ))
        await busy.entered.wait()
        if obstructed:
            reply = await dispatch(request, 2, branch_name="agent/x")
            path = repo / reply.split(", worktree ")[1].split(". Poll")[0]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("occupied")
            busy.release.set()
            result = await result_of(request, 2)
            assert path.read_text() == "occupied"
            _assert_not_started(result, "error")
            assert result.get("error_kind") == "run"
            assert "worktree_state" not in await result_of(request)
        else:
            await dispatch(request, 2, context_id=context_id(first))
            assert (await request("stop", run_id=2))["cancelled"] == [2]
            _assert_not_started(await result_of(request, 2), "cancelled")
            assert (await request("read_result", run_id=1))["status"] == "working"
        assert provider.calls == 1
    finally:
        busy.release.set()
        await registry.stop_and_settle()


@needs_git
@pytest.mark.asyncio
async def test_branch_result_counts_and_paths(tmp_path, monkeypatch):
    busy = Stall()
    repo, registry, _, request = _branch_session(
        tmp_path, monkeypatch, [busy, chunk("ok")]
    )
    (repo / "delete").write_text("old")
    _git(repo, "add", "delete")
    _git(repo, "commit", "-m", "fixture")
    odd = "line\nbreak" if os.name == "posix" else "line break"
    try:
        await dispatch(request, branch_name="agent/x")
        await busy.entered.wait()
        path = repo / registry.read_result(1)["worktree_path"]
        _commit_file(path, "added")
        _git(path, "mv", "README.md", "new name")
        (path / "new name").write_text("edited again")
        (path / "delete").unlink()
        (path / "folder").mkdir()
        for name in ("file", odd):
            (path / "folder" / name).write_text("x")
    finally:
        busy.release.set()
    result = await result_of(request)
    assert result.get("commits") == 1
    assert result.get("uncommitted") == ["delete", "folder/file", f"folder/{odd}", "new name"]
    tip = _git(repo, "commit-tree", "agent/x^{tree}", "-p", "agent/x", "-m", "later")
    _git(repo, "update-ref", "refs/heads/agent/x", tip)
    assert await result_of(request) == result


def _commit_file(path, name):
    (path / name).write_text("committed")
    _git(path, "add", name)
    _git(path, "commit", "-m", name)


async def _edited_run(tmp_path, monkeypatch, end, *, kept=False, follow=()):
    from tests.agents.test_integration import report

    busy = Stall()
    ending = {
        "refused": [[calls(report())], [chunk("declined")]],
        "provider": [[RuntimeError("auth 401")]],
        "stop": [[busy]], "timeout": [[busy]],
        "done": [[busy, chunk("ready")]],
    }
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("wip.txt"))], *ending[end], *follow
    )
    try:
        await dispatch(
            request, branch_name="agent/x", context="preserved" if kept else "temp",
            timeout_s=1 if end == "timeout" else None,
        )
        if end in ("stop", "timeout", "done"):
            await busy.entered.wait()
            if end == "stop":
                await request("stop", run_id=1)
            if end == "done":
                _commit_file(repo / registry.read_result(1)["worktree_path"], "added")
                busy.release.set()
        result = await result_of(request)
    finally:
        busy.release.set()
    return repo, registry, provider, request, result


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["refused", "provider", "stop", "timeout"])
async def test_status_independent_worktree_result(tmp_path, monkeypatch, end):
    *_, result = await _edited_run(tmp_path, monkeypatch, end)
    expected = {"refused": "refused", "stop": "cancelled"}.get(end, "error")
    assert result["status"] == expected
    if end != "stop":
        assert result["error_kind"] == ("provider" if end == "provider" else "run")
    assert result.get("commits") == 0
    assert result.get("uncommitted") == ["wip.txt"]


@needs_git
@pytest.mark.asyncio
async def test_rewind_is_not_a_new_commit(tmp_path, monkeypatch):
    busy = Stall()
    repo, _, _, request = _branch_session(tmp_path, monkeypatch, [busy, chunk("ok")])
    _git(repo, "switch", "-c", "agent/x")
    _git(repo, "commit", "--allow-empty", "-m", "ahead")
    _git(repo, "switch", "main")
    try:
        await dispatch(request, branch_name="agent/x")
        await busy.entered.wait()
        _git(repo, "update-ref", "refs/heads/agent/x", "main")
    finally:
        busy.release.set()
    result = await result_of(request)
    assert result["status"] == "error" and result["error_kind"] == "run"
    assert result.get("commits") == 0


def _late_writer(monkeypatch, install_global_plugins):
    import sys
    import threading
    from types import ModuleType

    from ayder_cli.tools import plugin_manager
    from tests.tools.plugin_fixtures import write_plugin

    control = ModuleType("late_write_control")
    control.entered = threading.Event()
    control.release = threading.Event()
    control.written = threading.Event()
    monkeypatch.setitem(sys.modules, control.__name__, control)
    plugin = write_plugin(plugin_manager.GLOBAL_PLUGINS_DIR, "latewrite", tags=("core",))
    (plugin / "latewrite_impl.py").write_text(
        "import late_write_control as control\n"
        "from ayder_cli.core.result import ToolSuccess\n\n"
        "def run():\n"
        "    control.entered.set()\n"
        "    control.release.wait()\n"
        "    control.marker.write_text('late')\n"
        "    control.written.set()\n"
        "    return ToolSuccess('saved')\n"
    )
    install_global_plugins()
    return control


async def _start_late_writer(tmp_path, monkeypatch, install_global_plugins, kept):
    busy = Stall()
    control = _late_writer(monkeypatch, install_global_plugins)
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch,
        [busy, calls(("latewrite_tool", {}), text="Working.")],
        [chunk("project")], [chunk("follow-up")],
    )
    role(repo / ".ayder/agents", name="b")
    try:
        await dispatch(
            request, branch_name="agent/x", context="preserved" if kept else "temp"
        )
        await busy.entered.wait()
        control.marker = repo / registry.read_result(1)["worktree_path"] / "late"
        busy.release.set()
        await asyncio.to_thread(control.entered.wait)
    except BaseException:
        busy.release.set()
        control.release.set()
        raise
    return control, registry, provider, request


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [False, True])
async def test_pending_branch_result_until_tool_returns(
    tmp_path, monkeypatch, install_global_plugins, kept
):
    control, registry, provider, request = await _start_late_writer(
        tmp_path, monkeypatch, install_global_plugins, kept
    )
    try:
        await request("stop", run_id=1)
        result = await result_of(request)
        assert result["status"] == "cancelled" and result["result"]
        assert result.get("worktree_state") == "pending"
        assert result["worktree_path"] and "commits" not in result and "uncommitted" not in result
        if kept:
            await dispatch(request, 2, "b", context_id=result["context_id"])
        else:
            refusal = await _refusal(registry, provider, request, branch_name="agent/x")
            assert "run #1" in refusal
        project = 3 if kept else 2
        await dispatch(request, project, "b")
        assert (await result_of(request, project))["result"] == "project"
        assert provider.calls == 2
    finally:
        control.release.set()
    await registry._runs[1].finalized.wait()
    assert control.written.is_set()
    result = await result_of(request)
    assert result["status"] == "cancelled" and result.get("commits") == 0
    assert result.get("uncommitted") == ["late"]
    if not kept:
        assert control.marker.exists() and control.marker.read_text() == "late"
    if kept:
        await result_of(request, 2)
        assert provider.calls == 3


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [False, True])
async def test_unreadable_index_keeps_checkout(tmp_path, monkeypatch, kept):
    busy = Stall()
    repo, registry, _, request = _branch_session(tmp_path, monkeypatch, [busy, chunk("ok")])
    await dispatch(request, branch_name="agent/x", context="preserved" if kept else "temp")
    try:
        await busy.entered.wait()
        path = repo / registry.read_result(1)["worktree_path"]
        index = Path(_git(path, "rev-parse", "--absolute-git-dir")) / "index"
        saved = index.read_bytes()
        index.write_bytes(b"bad index")
    finally:
        busy.release.set()
    try:
        result = await result_of(request)
        assert result.get("worktree_state") == "unknown"
        assert path.is_dir() and "index" in str(result).lower()
        assert result["commits"] is None and result["uncommitted"] is None
        if kept:
            assert result["status"] == "done"
            row, = (await request())["agents"][0]["contexts"]
            assert row.get("worktree_path") == result["worktree_path"]
        else:
            assert result["status"] == "error" and result["error_kind"] == "run"
    finally:
        if index.exists():
            index.write_bytes(saved)


@needs_git
@pytest.mark.asyncio
async def test_temp_without_shell_recovers_edits(tmp_path, monkeypatch):
    busy = Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("wip.txt"))], [chunk("ready")],
        [calls(("read_file", {"file_path": "wip.txt"}))], [busy, chunk("ok")],
    )
    role(repo / ".ayder/agents", 'tools=["file_editor"]')
    role(repo / ".ayder/agents", name="b")
    await dispatch(request, branch_name="agent/x")
    result = await result_of(request)
    path = repo / result["worktree_path"]
    assert path.is_dir() and (path / "wip.txt").read_text().strip() == "mark"
    assert result["error_kind"] == "run" and result["status"] == "error"
    assert result["worktree_path"] in result["result"]
    assert not registry._provider_failures and result["note_path"]
    try:
        reply = await dispatch(request, 2, "b", branch_name="agent/x")
        assert result["worktree_path"] in reply
        await busy.entered.wait()
        assert "mark" in tool_results(provider, 3)[-1]
        _git(path, "add", "wip.txt")
        _git(path, "commit", "-m", "recover")
    finally:
        busy.release.set()
    recovered = await result_of(request, 2)
    assert recovered["commits"] == 1 and recovered["uncommitted"] == []
    assert not path.exists() and str(path) not in _git(repo, "worktree", "list")


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["stop", "timeout", "refused", "provider", "done"])
async def test_dirty_temp_survives_every_outcome(tmp_path, monkeypatch, end):
    busy = Stall()
    follow = (
        [busy, chunk("free")], [calls(("read_file", {"file_path": "wip.txt"}))],
        [chunk("ok")],
    )
    repo, registry, provider, request, result = await _edited_run(
        tmp_path, monkeypatch, end, follow=follow
    )
    path = repo / result["worktree_path"]
    assert path.is_dir() and result["uncommitted"] == ["wip.txt"]
    if end == "done":
        assert result["status"] == "done" and result["commits"] == 1
    role(repo / ".ayder/agents", name="b")
    try:
        await dispatch(request, 2, "b")
        await busy.entered.wait()
        notice = await dispatch(request, 3, "b", branch_name="agent/x")
        assert result["worktree_path"] in notice
        await request("stop", run_id=3)
        _assert_not_started(await result_of(request, 3), "cancelled")
    finally:
        busy.release.set()
    await result_of(request, 2)
    registry.new_generation()
    await dispatch(request, 4, "b", branch_name="agent/x")
    assert (await result_of(request, 4))["worktree_path"] == result["worktree_path"]
    assert "mark" in tool_results(provider, -1)[-1]


@needs_git
@pytest.mark.asyncio
async def test_ignored_only_is_clean(tmp_path, monkeypatch):
    repo, _, _, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("ignored"))], [chunk("ok")]
    )
    (repo / ".gitignore").write_text("ignored\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore")
    await dispatch(request, branch_name="agent/x")
    result = await result_of(request)
    assert result["uncommitted"] == [] and result["status"] == "error"
    assert not (repo / result["worktree_path"]).exists()


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["done", "stop", "timeout"])
async def test_kept_checkout_continues(tmp_path, monkeypatch, end):
    busy = Stall()
    follow = (
        [calls(("read_file", {"file_path": "wip.txt"}))], [busy, chunk("saved")],
        [chunk("clean")],
    )
    repo, registry, provider, request, first = await _edited_run(
        tmp_path, monkeypatch, end, kept=True, follow=follow
    )
    path = repo / first["worktree_path"]
    assert path.is_dir() and (path / "wip.txt").exists()
    key = first["context_id"]
    try:
        await dispatch(request, 2, context_id=key)
        await busy.entered.wait()
        assert registry.read_result(2)["worktree_path"] == first["worktree_path"]
        assert "mark" in tool_results(provider, -1)[-1]
        tasks = [m["content"] for m in provider.requests[-1] if m["role"] == "user"]
        assert len(tasks) == 2 and all("agent/x" in task for task in tasks)
        _git(path, "add", "wip.txt")
        _git(path, "commit", "-m", "saved")
    finally:
        busy.release.set()
    assert (await result_of(request, 2))["commits"] == 1
    await dispatch(request, 3, context_id=key)
    clean = await result_of(request, 3)
    assert clean["status"] == "done" and clean["commits"] == 0
    assert (repo / clean["worktree_path"]) == path and path.is_dir()


@needs_git
@pytest.mark.asyncio
async def test_shared_branch_serializes_and_lists(tmp_path, monkeypatch):
    from tests.agents.test_integration import context_id

    busy = Stall()
    repo, registry, provider, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("wip.txt"))], [busy, chunk("ready")],
        [calls(("read_file", {"file_path": "wip.txt"}))], [chunk("seen")],
    )
    role(repo / ".ayder/agents", name="b")
    try:
        key = context_id(await dispatch(request, branch_name="agent/x", context="preserved"))
        await busy.entered.wait()
        path = registry.read_result(1)["worktree_path"]
        await dispatch(request, 2, "b", context_id=key)
        assert registry.read_result(2)["status"] == "queued" and provider.calls == 2
        for row in (await request())["agents"]:
            assert row["contexts"][0].get("worktree_path") == path
    finally:
        busy.release.set()
    assert (await result_of(request, 2))["worktree_path"] == path
    assert "mark" in tool_results(provider, -1)[-1]


@needs_git
@pytest.mark.asyncio
async def test_preserved_adopts_temp_path(tmp_path, monkeypatch):
    from tests.agents.test_integration import context_id, destroy

    busy = Stall()
    repo, _, _, request = _branch_session(
        tmp_path, monkeypatch, [calls(write("wip.txt"))], [chunk("ready")],
        [busy, chunk("saved")], [chunk("done")],
    )
    await dispatch(request, branch_name="agent/x")
    original = (await result_of(request))["worktree_path"]
    path = repo / original
    assert path.is_dir()
    try:
        reply = await dispatch(request, 2, branch_name="agent/x", context="preserved")
        assert original in reply
        await busy.entered.wait()
        _git(path, "add", "wip.txt")
        _git(path, "commit", "-m", "adopt")
    finally:
        busy.release.set()
    assert (await result_of(request, 2))["commits"] == 1
    assert path.is_dir()
    await dispatch(request, 3, context_id=context_id(reply))
    assert (await result_of(request, 3))["worktree_path"] == original
    assert path.is_dir()
    await destroy(request)
    assert not path.exists()


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["switch", "remove", "replace"])
async def test_changed_checkout_refuses_reuse(tmp_path, monkeypatch, change):
    repo, _, provider, request = _branch_session(tmp_path, monkeypatch)
    await dispatch(request, branch_name="agent/x", context="preserved")
    first = await result_of(request)
    path = repo / first["worktree_path"]
    assert path.is_dir()
    if change == "switch":
        _git(path, "checkout", "-b", "other")
    else:
        _git(repo, "worktree", "remove", str(path))
        if change == "replace":
            path.mkdir()
            (path / "external").touch()
    await dispatch(request, 2, context_id=first["context_id"])
    result = await result_of(request, 2)
    _assert_not_started(result, "error")
    fact = {"switch": "other", "remove": "missing", "replace": "replaced"}[change]
    assert all(word in result["result"] for word in (fact, "agent/x", path.name))
    assert provider.calls == 1
    failed = await request("destroy", name="a", raw=True)
    assert isinstance(failed, ToolError) and path.name in failed
    if change == "replace":
        assert (path / "external").exists()
    elif change == "switch":
        assert _git(path, "branch", "--show-current") == "other"
    else:
        assert not path.exists()


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("locked_first", [True, False])
async def test_destroy_counts_current_files_and_keeps_locked_owner(
    tmp_path, monkeypatch, locked_first
):
    import json

    from tests.agents.test_integration import destroy

    repo, registry, provider, request = _branch_session(tmp_path, monkeypatch)
    order = ["locked", "free"] if locked_first else ["free", "locked"]
    history = {}
    for n, branch in enumerate(order, 1):
        await dispatch(request, n, context="preserved", branch_name="agent/" + branch)
        result = await result_of(request, n)
        history[branch] = result["context_id"], repo / result["worktree_path"]
    locked, path = history["locked"]
    dropped, free = history["free"]
    _git(repo, "worktree", "lock", str(path))
    try:
        (free / "first").touch()
        (free / "second").touch()
        reply = await request("destroy", name="a", raw=True)
        assert isinstance(reply, ToolError) and reply.category == "execution"
        assert dropped in reply and locked in reply and path.name in reply
        assert "uncommitted" in reply
        data = json.loads(reply)
        assert data["dropped"] == [dropped] and data["uncommitted"] == {dropped: 2}
        assert path.is_dir() and not free.exists()
        assert (tmp_path / "scratch" / locked).is_dir()
        assert not (tmp_path / "scratch" / dropped).exists()
        assert locked in await _refusal(
            registry, provider, request, branch_name="agent/locked"
        )
    finally:
        _git(repo, "worktree", "unlock", str(path))
    retry = await destroy(request)
    assert retry["dropped"] == [locked] and retry["uncommitted"] == {locked: 0}
    assert not path.exists()


@needs_git
@pytest.mark.asyncio
async def test_destroy_waits_for_last_write(tmp_path, monkeypatch, install_global_plugins):
    from tests.agents.test_integration import destroy

    control, registry, _, request = await _start_late_writer(
        tmp_path, monkeypatch, install_global_plugins, True
    )
    removing = asyncio.create_task(destroy(request))
    try:
        run = registry._runs[1]
        await run.done_event.wait()
        result = registry.read_result(1)
        assert result["status"] == "cancelled" and result["worktree_state"] == "pending"
        assert not removing.done() and control.marker.parent.is_dir()
    finally:
        control.release.set()
    reply = await removing
    assert control.written.is_set()
    assert reply.get("uncommitted") == {result["context_id"]: 1}
    assert not control.marker.parent.exists()
    assert str(control.marker.parent) not in _git(tmp_path / "project", "worktree", "list")


@needs_git
@pytest.mark.asyncio
async def test_user_wins_at_admission(tmp_path, monkeypatch):
    from ayder_cli.agents.tool import create_agent_handler
    from tests.agents.test_integration import SecondTrip, create

    repo, registry, provider, request = _branch_session(tmp_path, monkeypatch)
    (repo / ".ayder/agents/a.md").unlink()
    await create(registry)
    gate = SecondTrip(registry)
    pending = asyncio.create_task(
        asyncio.to_thread(
            create_agent_handler(gate),
            action="call",
            name="a",
            task="inspect",
            branch_name="agent/user",
        )
    )
    try:
        await gate.entered.wait()
        role(tmp_path / "home/.ayder/agents")
    finally:
        gate.release.set()
    assert "run #1" in await pending
    await result_of(request)
    assert "Review." in provider.requests[0][0]["content"]


@needs_git
@pytest.mark.asyncio
async def test_usage_override_in_worktree(tmp_path, monkeypatch, install_global_plugins):
    from ayder_cli.core import skills
    from tests.agents.test_integration import offered

    install_global_plugins()
    name = "agentic-usage"
    _skill_in_layer(skills.PACKAGED_SKILLS_DIR, name, "BUILTIN_USAGE")
    _skill_in_layer(skills.USER_SKILLS_DIR, name, "USER_USAGE")
    _skill_in_layer(skills.USER_SKILLS_DIR, "other", "OTHER_GUIDE")
    folder, _, provider, request = session(
        tmp_path, monkeypatch,
        [calls(("skill", {"action": "list"}))],
        [calls(("skill", {"action": "load", "name": name}))],
        [chunk("done")],
    )
    _init_repo(tmp_path / "project")
    role(folder, 'skills=["agentic-usage","other"]')
    await dispatch(request, branch_name="agent/usage")
    await result_of(request)
    assert "skill" in offered(provider)
    for text in (provider.requests[0][0]["content"], tool_results(provider)[0]):
        assert name not in text and "OTHER_GUIDE" in text
    refused = tool_results(provider, 2)[-1]
    assert "Unknown or disabled" in refused and "USER_USAGE" not in refused
