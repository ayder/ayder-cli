"""Worktree isolation lifecycle (spec 05, Task 5)."""

import asyncio
import os
import shutil
import subprocess

import pytest

from ayder_cli.core.config import Config
from tests.agents.test_catalog import agent_files

from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.runner import AgentRunOutcome
from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.builtins.notes import write_agent_note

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


def _registry(pctx, cap=2):
    return AgentRegistry(
        catalog=agent_files(pctx.root, coder="x"), parent_config=Config(model='test-model'), project_ctx=pctx,
        process_manager=None, permissions={"r", "w", "x"},
        agent_timeout=30, max_concurrent_agents=cap,
    )


def _committing_runner():
    """Fake runner: writes+commits a file in its (worktree) project_ctx, and
    persists a note via notes_ctx — proving both the cwd swap and note routing."""
    class _R:
        def __init__(self, *a, **k):
            self.agent_name = "coder"
            self.status = "idle"
            self._project_ctx = k["project_ctx"]
            self._notes_ctx = k["notes_ctx"]
            self.run_id = k["run_id"]

        def cancel(self):
            self.status = "cancelled"
            return True

        async def run(self, task):
            root = str(self._project_ctx.root)
            with open(os.path.join(root, f"file_{self.run_id}.txt"), "w") as f:
                f.write("work")
            subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True)
            subprocess.run(["git", "commit", "-m", f"work {self.run_id}"],
                           cwd=root, capture_output=True)
            note = write_agent_note(
                self._notes_ctx, agent_name="coder", run_id=self.run_id,
                generation=0, status="done", task=task, content="did it",
                timestamp=f"t{self.run_id}",
            )
            return AgentRunOutcome("done", "did it", None, note)
    return _R


def _noncommitting_runner():
    """Fake coder that writes a file but never commits — its work would be lost
    when the worktree is reaped. Returns a 'done' outcome to prove the registry
    (not the runner) catches the missing commit."""
    class _R:
        def __init__(self, *a, **k):
            self.agent_name = "coder"
            self.status = "idle"
            self._project_ctx = k["project_ctx"]
            self.run_id = k["run_id"]

        def cancel(self):
            return True

        async def run(self, task):
            root = str(self._project_ctx.root)
            with open(os.path.join(root, "wip.txt"), "w") as f:
                f.write("started but did not commit")
            return AgentRunOutcome("done", "I started the work", None, None)
    return _R


@needs_git
@pytest.mark.asyncio
async def test_branch_run_without_commit_settles_error(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    reg = _registry(ProjectContext(repo), cap=1)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _noncommitting_runner())

    rid = reg.create_run("coder", "x", branch_name="agent/nocommit")
    await reg.await_run(rid, timeout_s=10)

    assert reg._runs[rid].status == "error"
    assert "commit" in (reg._runs[rid].error or "").lower()
    # worktree still cleaned up despite the override
    assert not os.path.isdir(os.path.join(repo, ".ayder", "worktrees", "nocommit"))


@needs_git
@pytest.mark.asyncio
async def test_two_coders_isolated_committed_and_cleaned(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    reg = _registry(ProjectContext(repo), cap=2)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _committing_runner())

    r1 = reg.create_run("coder", "a", branch_name="agent/a")
    r2 = reg.create_run("coder", "b", branch_name="agent/b")
    await reg.await_run(r1, timeout_s=10)
    await reg.await_run(r2, timeout_s=10)

    assert reg._runs[r1].status == "done" and reg._runs[r2].status == "done"
    # each commit landed on its own branch (object store survives worktree removal)
    log_a = subprocess.run(["git", "log", "--oneline", "agent/a"], cwd=repo,
                           capture_output=True, text=True).stdout
    log_b = subprocess.run(["git", "log", "--oneline", "agent/b"], cwd=repo,
                           capture_output=True, text=True).stdout
    assert "work 1" in log_a and "work 2" in log_b
    # worktrees removed; git knows only the main worktree
    assert not os.path.isdir(os.path.join(repo, ".ayder", "worktrees", "a"))
    assert not os.path.isdir(os.path.join(repo, ".ayder", "worktrees", "b"))
    wl = subprocess.run(["git", "worktree", "list"], cwd=repo,
                        capture_output=True, text=True).stdout
    assert ".ayder/worktrees" not in wl
    # parent status clean of worktree files
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                            capture_output=True, text=True).stdout
    assert ".ayder/worktrees" not in status
    # deliverable notes survive at the parent
    notes_dir = os.path.join(repo, ".ayder", "notes")
    assert os.path.isdir(notes_dir) and os.listdir(notes_dir)


@needs_git
@pytest.mark.asyncio
async def test_worktree_path_in_payload(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    reg = _registry(ProjectContext(repo), cap=2)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _committing_runner())

    rid = reg.create_run("coder", "a", branch_name="agent/feat")
    await reg.await_run(rid, timeout_s=10)
    payload = reg.read_result(rid)
    assert payload["worktree_path"].endswith(os.path.join(".ayder", "worktrees", "feat"))


@needs_git
@pytest.mark.asyncio
async def test_base_branch_param_used(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path)
    subprocess.run(["git", "branch", "dev"], cwd=repo, check=True)
    # put a marker commit on dev so we can prove the worktree forked from it
    subprocess.run(["git", "switch", "dev"], cwd=repo, capture_output=True, check=True)
    with open(os.path.join(repo, "DEVMARK"), "w") as f:
        f.write("x")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "devmark"], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "switch", "main"], cwd=repo, capture_output=True, check=True)

    seen = {}
    class _R:
        def __init__(self, *a, **k):
            self.agent_name = "coder"; self.status = "idle"
            seen["root"] = str(k["project_ctx"].root)
        def cancel(self): return True
        async def run(self, task):
            return AgentRunOutcome("done", "ok", None, None)
    reg = _registry(ProjectContext(repo), cap=1)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _R)

    rid = reg.create_run("coder", "x", branch_name="agent/fromdev", base_branch="dev")
    await reg.await_run(rid, timeout_s=10)
    # the worktree forked from dev -> DEVMARK present in the worktree checkout
    # (captured before cleanup via the marker file having existed). Assert the
    # branch's base contains the dev commit:
    base = subprocess.run(["git", "log", "--oneline", "agent/fromdev"], cwd=repo,
                          capture_output=True, text=True).stdout
    assert "devmark" in base


@pytest.mark.asyncio
async def test_non_git_dir_fails_fast(tmp_path, monkeypatch):
    # A plain (non-git) project dir: a branch-carrying call must settle error and
    # create no worktree. No runner should ever run.
    ran = {"n": 0}
    class _R:
        def __init__(self, *a, **k): self.agent_name = "coder"; self.status = "idle"
        def cancel(self): return True
        async def run(self, task):
            ran["n"] += 1
            return AgentRunOutcome("done", "ok", None, None)
    reg = _registry(ProjectContext(str(tmp_path)), cap=1)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _R)

    rid = reg.create_run("coder", "x", branch_name="agent/x")
    await reg.await_run(rid, timeout_s=10)
    assert reg._runs[rid].status == "error"
    assert "git" in (reg._runs[rid].error or "").lower()
    assert ran["n"] == 0
    assert not os.path.isdir(os.path.join(str(tmp_path), ".ayder", "worktrees", "x"))


@pytest.mark.asyncio
async def test_queued_branch_run_cancelled_creates_no_worktree(tmp_path, monkeypatch):
    # cap=1: run1 holds the slot; run2 (branch-carrying) is queued then cancelled.
    # add_worktree must never be called for run2.
    adds = []
    monkeypatch.setattr("ayder_cli.agents.registry.add_worktree",
                        lambda repo, wt, br, base: adds.append(br))
    monkeypatch.setattr("ayder_cli.agents.registry.remove_worktree",
                        lambda repo, wt: None)
    monkeypatch.setattr("ayder_cli.agents.registry.is_git_repo", lambda root: True)

    gate = asyncio.Event()
    class _R:
        def __init__(self, *a, **k): self.agent_name = "coder"; self.status = "idle"
        def cancel(self): self.status = "cancelled"; return True
        async def run(self, task):
            await gate.wait()
            return AgentRunOutcome("done", "ok", None, None)
    reg = _registry(ProjectContext(str(tmp_path)), cap=1)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _R)

    reg.create_run("coder", "first", branch_name="agent/first")  # takes slot, blocks
    rid2 = reg.create_run("coder", "second", branch_name="agent/second")  # queued
    await asyncio.sleep(0.05)
    reg.cancel("coder")
    gate.set()
    for rid in list(reg._runs):
        await reg.await_run(rid, timeout_s=5)
    assert reg._runs[rid2].status == "cancelled"
    assert "agent/second" not in adds  # cancelled-while-queued never made a worktree


@needs_git
def test_atexit_prunes_only_session_worktrees(tmp_path):
    repo = _init_repo(tmp_path)
    # one worktree this "session" made, one pre-existing (NOT tracked)
    session_wt = os.path.join(repo, ".ayder", "worktrees", "mine")
    other_wt = os.path.join(repo, ".worktrees", "theirs")
    subprocess.run(["git", "worktree", "add", session_wt, "-b", "agent/mine", "main"],
                   cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "worktree", "add", other_wt, "-b", "other/theirs", "main"],
                   cwd=repo, capture_output=True, check=True)

    reg = _registry(ProjectContext(repo), cap=1)
    reg._session_worktrees.add(session_wt)  # only this one is "ours"
    reg._prune_session_worktrees()

    assert not os.path.isdir(session_wt)      # ours: removed
    assert os.path.isdir(other_wt)            # theirs: untouched
    assert reg._session_worktrees == set()    # tracking cleared


def test_call_threads_base_branch_to_create_run(monkeypatch):
    # tool.py: base_branch and timeout_s flow from the call into create_run.
    from ayder_cli.agents.tool import create_agent_handler

    captured = {}
    class _Reg:
        _loop = None
        def _on_loop(self, fn): return fn()
        def create_run(self, name, task, task_id=None, branch_name=None,
                       context=None, context_id=None, base_branch=None, timeout=None):
            captured.update(name=name, branch_name=branch_name,
                            base_branch=base_branch, timeout=timeout)
            return 1
        def run_label(self, rid): return None
        def dispatch_details(self, rid): return [], [], None
    handler = create_agent_handler(_Reg())
    handler(action="call", name="coder", task="x",
            branch_name="agent/x", base_branch="dev")
    assert captured["base_branch"] == "dev"
    assert captured["timeout"] is None  # omitted -> registry default

    handler(action="call", name="coder", task="x", timeout_s=1200)
    assert captured["timeout"] == 1200  # explicit per-call override threads through


@needs_git
@pytest.mark.asyncio
async def test_worktree_agent_keeps_the_session_scratch_dir(tmp_path, monkeypatch):
    """The worktree's ProjectContext still admits the parent's scratch directory."""
    repo = _init_repo(tmp_path / "repo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    seen = {}

    class _R:
        def __init__(self, *a, **k):
            self.agent_name = "coder"; self.status = "idle"
            seen["scratch"] = k["project_ctx"].scratch_dir
        def cancel(self): return True
        async def run(self, task):
            return AgentRunOutcome("done", "ok", None, None)

    reg = _registry(ProjectContext(repo, scratch_dir=scratch), cap=1)
    reg.set_loop(asyncio.get_running_loop())
    monkeypatch.setattr("ayder_cli.agents.registry.AgentRunner", _R)

    rid = reg.create_run("coder", "x", branch_name="agent/scratch")
    await reg.await_run(rid, timeout_s=10)

    assert seen["scratch"] == scratch.resolve()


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
        assert result["error"] == "no commit on branch"
        assert result["branch_name"] == "agent/x"
        assert not (folder.parent / "worktrees/x").exists()
    assert "first answer" in str(provider.requests[1])
    reply = await request("call", name="a", task="move", context_id=key, branch_name="agent/y")
    assert isinstance(reply, ToolError) and "agent/x" in reply and key in reply
    assert len(registry.snapshot()) == 2


@needs_git
@pytest.mark.asyncio
async def test_branch_in_context_list(tmp_path, monkeypatch):
    from tests.agents.test_integration import KEPT, kept_call, result_of, role, session
    from tests.loops.turn_fakes import chunk

    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("first answer")])
    _init_repo(tmp_path / "project")
    role(folder, KEPT)
    key = await kept_call(request, branch_name="agent/x", base_branch="main")
    await result_of(request)
    row, = (await request())["agents"]
    assert row.get("contexts")
    entry, = row["contexts"]
    assert entry["branch"] == "agent/x" and entry["id"] == key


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
            assert registry.get_running_count("b") == 1
            assert registry.cancel("b")
            assert not registry._runs[2].done_event.is_set()
        finally:
            loop.remove_reader(reader)
            writer.write(b"continue\n")
            stall.release.set()
            if 2 in registry._runs:
                await asyncio.wait_for(registry._runs[2].done_event.wait(), 10)
    assert (await result_of(request, 2))["status"] == "cancelled"
    assert provider.calls == 1 and not (folder.parent / "worktrees/setup").exists()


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
