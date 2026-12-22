"""Real agent dispatch on the owning loop with scripted provider requests."""

import asyncio
import json
import re
import sys
from unittest.mock import MagicMock

import httpx2
import pytest

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.tool import create_agent_handler
from ayder_cli.context.facts import ContextOverflow
from ayder_cli.core import config
from ayder_cli.core.config import load_config, load_config_for_provider
from ayder_cli.core.result import ToolError
from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from tests.agents.test_catalog import matrix, setup_project
from tests.loops.turn_fakes import ScriptedProvider, Stall, chunk, delta
from tests.providers.facts_suite import ChatServer
from tests.providers.llm_http_fakes import (
    anthropic_call,
    anthropic_model,
    patch_anthropic,
    stream_ok,
)


@pytest.fixture(autouse=True)
def _isolate_global_plugins(install_global_plugins):
    """Replace import-time plugins before each test adds its own fixtures."""
    install_global_plugins()


def session(
    tmp_path,
    monkeypatch,
    *scripts,
    slots=1,
    cloud=False,
    grants=None,
    tags=None,
    retry="enabled=false",
    profiles=None,
):
    ctx = setup_project(tmp_path, monkeypatch)
    provider = ScriptedProvider(*scripts)
    with config.CONFIG_PATH.open("a") as file:
        file.write(f"\n[retry]\n{retry}\n")
        if cloud:
            file.write('[llm.cloud]\ndriver="anthropic"\nmodel="C"\napi_key="dummy"\n')
            monkeypatch.setitem(sys.modules, "anthropic", None)
    create = provider_orchestrator.create

    def scripted(cfg):
        if profiles is not None:
            profiles.append(cfg.provider)
        if cloud and cfg.provider == "cloud":
            return create(cfg)
        return provider

    monkeypatch.setattr(provider_orchestrator, "create", scripted)
    from ayder_cli.tools.registry import create_default_registry

    main = create_default_registry(ctx)
    registry = AgentRegistry(
        catalog=AgentCatalog(ctx),
        parent_config=load_config(),
        project_ctx=ctx,
        process_manager=MagicMock(),
        permissions={"r", "w", "x", "http"} if grants is None else grants,
        read_tags=lambda: tags,
        read_inventory=main.selected_names,
        max_concurrent_agents=slots,
    )
    registry.set_loop(asyncio.get_running_loop())
    handler = create_agent_handler(registry)

    async def request(action="list", *, raw=False, **kwargs):
        result = await asyncio.to_thread(handler, action=action, **kwargs)
        if raw or action == "call":
            return result
        return json.loads(result)

    return ctx.harness_dir("agents"), registry, provider, request


async def collect(request, number, expected):
    result = await request("read_result", run_id=number, wait=True, timeout_s=5)
    assert result["status"] == "done" and expected in result["result"]


@pytest.mark.asyncio
async def test_files_to_create_run_flow(tmp_path, monkeypatch):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review completed")], [chunk("pin completed")]
    )
    causes = matrix(folder)
    payload = await request()
    rows = {r["name"]: r for r in payload["agents"]}
    assert set(rows) == set(causes) | {"good", "pinned"}
    assert payload["profiles"] == ["local", "remote"]
    assert rows["good"] == dict(
        name="good",
        description="(no description)",
        model="L",
        provider="local",
        tools="all",
        deny_tools=None,
        context="temp",
        contexts=[],
        source="project",
        status="idle",
        running_count=0,
    )
    assert "prompt" not in str(rows["pinned"])
    for name, cause in causes.items():
        problem = rows[name]["problem"]
        assert cause in problem and f"{name}.md" in problem
        result = await request("call", name=name, task="test")
        assert (
            isinstance(result, ToolError)
            and result.category == "validation"
            and result == problem
        )
    unknown = await request("call", name="ghost", task="test")
    assert isinstance(unknown, ToolError) and all(name in unknown for name in rows)
    assert not registry.snapshot() and not provider.calls
    for i, (name, reply, body) in enumerate(
        [("good", "review completed", "plain"), ("pinned", "pin completed", "prompt")],
        1,
    ):
        assert f"run #{i}" in await request("call", name=name, task="review")
        await collect(request, i, reply)
        assert body in provider.requests[-1][0]["content"]
    assert provider.models == ["L", "R"]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [False, True])
async def test_folder_links_list_and_dispatch(tmp_path, monkeypatch, parent):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("role completed")]
    )
    roles = tmp_path / "project/roles"
    roles.mkdir()
    folder.parent.mkdir(exist_ok=True)
    folder.symlink_to(roles)
    (roles / "r.md").write_text("ROLE_MARKER_486")
    assert [r["name"] for r in (await request())["agents"]] == ["r"]
    assert "run #1" in await request("call", name="r", task="review")
    await collect(request, 1, "role completed")
    assert "ROLE_MARKER_486" in str(provider.requests)
    folder.unlink()
    outside = tmp_path / "outside"
    target = outside / "agents" if parent else outside
    target.mkdir(parents=True)
    (target / "sentinel.md").touch()
    link = folder
    if parent:
        link = folder.parent
        link.rename(tmp_path / "old")
    link.symlink_to(outside)
    payload = await request()
    assert payload["agents"] == [] and payload["profiles"] == ["local", "remote"]
    assert link.name in payload["problem"] and "sentinel" not in str(payload)
    assert isinstance(await request("call", name="sentinel", task="test"), ToolError)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_list_and_call_see_file_changes(tmp_path, monkeypatch):
    folder, _, provider, request = session(tmp_path, monkeypatch, [chunk("read B")])
    assert not (await request())["agents"]
    folder.mkdir(parents=True)
    path = folder / "r.md"
    path.write_text("ROLE_A_173")
    assert [r["name"] for r in (await request())["agents"]] == ["r"]
    path.write_text('---\ndescription="updated"\n---\nROLE_B_294')
    assert (await request())["agents"][0]["description"] == "updated"
    assert "run #1" in await request("call", name="r", task="review")
    await collect(request, 1, "read B")
    assert "ROLE_B_294" in str(provider.requests)
    path.unlink()
    assert not (await request())["agents"]
    assert isinstance(await request("call", name="r", task="review"), ToolError)
    assert provider.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_definition_while_queued(tmp_path, monkeypatch, delete):
    stall = Stall()
    folder, registry, provider, request = session(
        tmp_path,
        monkeypatch,
        [stall, chunk("busy")],
        [chunk("queued result")],
        [chunk("updated result")],
    )
    folder.mkdir(parents=True)
    (folder / "blocker.md").touch()
    path = folder / "r.md"
    path.write_text("ROLE_A_173")
    assert "run #1" in await request("call", name="blocker", task="hold")
    try:
        await asyncio.wait_for(stall.entered.wait(), 5)
        assert "run #2" in await request("call", name="r", task="review")
        assert (
            next(r["status"] for r in registry.snapshot() if r["run_id"] == 2)
            == "queued"
        )
        if delete:
            path.unlink()
        else:
            path.write_text("ROLE_B_294")
    finally:
        stall.release.set()
    await collect(request, 2, "queued result")
    assert "ROLE_A_173" in str(provider.requests[1]) and "ROLE_B_294" not in str(
        provider.requests[1]
    )
    result = await request("call", name="r", task="review")
    if delete:
        assert isinstance(result, ToolError) and provider.calls == 2
    else:
        assert "run #3" in result
        await collect(request, 3, "updated result")
        assert "ROLE_B_294" in str(provider.requests[2])


@pytest.mark.asyncio
async def test_preserved_defaults_start_independent_histories(tmp_path, monkeypatch):
    stall = Stall()
    folder, registry, provider, request = session(
        tmp_path,
        monkeypatch,
        [stall, chunk("first result")],
        [chunk("second result")],
        grants={"r", "w"},
    )
    folder.mkdir(parents=True)
    (folder / "r.md").write_text(
        '---\ncontext="preserved"\ntools=["read_file"]\ndeny_tools=["bash"]\n---'
    )
    rows = (await request())["agents"]
    assert rows and rows[0]["context"] == "preserved"
    assert rows[0]["tools"] == ["read_file"] and rows[0]["deny_tools"] == ["bash"]
    assert "run #1" in await request("call", name="r", task="first")
    try:
        await asyncio.wait_for(stall.entered.wait(), 5)
        active = (await request())["agents"][0]
        assert (active["status"], active["running_count"]) == ("running", 1)
    finally:
        stall.release.set()
    await collect(request, 1, "first result")
    registry.set_parent_config(load_config_for_provider("remote"))
    assert "run #2" in await request("call", name="r", task="second")
    await collect(request, 2, "second result")
    assert len({row["context_id"] for row in registry.snapshot()}) == 2
    assert provider.models == ["L", "R"]
    for task, messages, schemas in zip(
        ["first", "second"], provider.requests, provider.schemas, strict=True
    ):
        assert [m["content"] for m in messages if m["role"] == "user"] == [task]
        assert "first result" not in str(messages)
        names = {s["function"]["name"] for s in schemas}
        assert names == {"read_file", "report_outcome"}


ECHO = "task_id: TASK-1\ntask_preview: inspect"
TOO_LONG = "this prompt does not fit into what the server has room for"


def calls(*tools, text=""):
    return chunk(
        text,
        calls=[
            delta(f"call_{i}", name, json.dumps(args))
            for i, (name, args) in enumerate(tools)
        ],
    )


READ = ("read_file", {"file_path": "README.md"})


def role(folder, header="", name="a"):
    folder.mkdir(parents=True, exist_ok=True)
    prefix = f"---\n{header}\n---\n" if header else ""
    (folder / f"{name}.md").write_text(prefix + "Review.")


async def dispatch(request, number=1, name="a", **kwargs):
    reply = await request("call", name=name, task="inspect", **kwargs)
    assert f"run #{number}" in reply, reply
    return reply


async def result_of(request, number=1, *, raw=False):
    return await request("read_result", run_id=number, wait=True, timeout_s=5, raw=raw)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,header,kind",
    [
        ([RuntimeError("auth 401")], "", "provider"),
        ([], "", "provider"),
        ([chunk(ECHO)], "", "run"),
        ([chunk("   ")], "", "run"),
        ([calls(READ)], "max_iterations=1", "run"),
    ],
)
async def test_failure_kind_reaches_result(tmp_path, monkeypatch, reply, header, kind):
    folder, _, _, request = session(tmp_path, monkeypatch, reply)
    role(folder, header)
    await dispatch(request)
    payload = await result_of(request)
    assert payload["status"] == "error"
    assert payload.get("error_kind") == kind
    if kind == "provider":
        assert payload["error"] in payload["result"]
        assert payload["result"].strip() != payload["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", ECHO + "\n"])
async def test_verdict_is_a_deliverable(tmp_path, monkeypatch, prefix):
    answer = prefix + "VERDICT: REJECTED"
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk(answer)])
    role(folder)
    await dispatch(request)
    payload = await result_of(request)
    assert payload["status"] == "done"
    assert payload["result"] == answer
    assert "error_kind" not in payload


@pytest.mark.asyncio
async def test_blank_final_does_not_return_tool_prose(tmp_path, monkeypatch):
    folder, _, _, request = session(
        tmp_path, monkeypatch, [calls(READ, text="working")], [chunk("   ")]
    )
    role(folder)
    await dispatch(request)
    payload = await result_of(request)
    assert payload["status"] == "error"
    assert payload.get("error_kind") == "run"


@pytest.mark.asyncio
async def test_cancelled_result_omits_kind(tmp_path, monkeypatch):
    stall = Stall()
    folder, registry, _, request = session(tmp_path, monkeypatch, [stall])
    role(folder)
    await dispatch(request)
    await asyncio.wait_for(stall.entered.wait(), 5)
    registry.cancel("a")
    await asyncio.wait_for(registry._runs[1].done_event.wait(), 5)
    assert not registry.snapshot()[0]["has_unread_result"]
    assert not registry.pending_nudge()
    payload = await result_of(request)
    assert payload["status"] == "cancelled"
    assert "error_kind" not in payload


@pytest.mark.asyncio
async def test_unavailable_sdk_is_provider_failure(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("ok")], cloud=True)
    role(folder, 'provider="cloud"')
    await dispatch(request)
    payload = await result_of(request)
    assert "ayder-cli[anthropic]" in payload["error"]
    assert payload.get("error_kind") == "provider"
    assert payload["error"] in payload["result"]
    assert payload["result"].strip() != payload["error"]


CALL_A = ("agent", {"action": "call", "name": "a", "task": "inspect"})
WAIT_A = ("agent", {"action": "read_result", "run_id": 1, "wait": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["echo", "limit", "timeout"])
async def test_soft_failure_allows_retry(tmp_path, monkeypatch, case):
    first = {"echo": chunk(ECHO), "limit": calls(READ), "timeout": Stall()}[case]
    folder, _, _, request = session(tmp_path, monkeypatch, [first], [chunk("fixed")])
    role(folder, "max_iterations=1" if case == "limit" else "")
    await dispatch(request, timeout_s=1)
    assert (await result_of(request))["error_kind"] == "run"
    await dispatch(request, 2)
    await collect(request, 2, "fixed")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["sdk", "stream", "empty"])
async def test_only_provider_failure_blocks_its_name(tmp_path, monkeypatch, case):
    scripts = (
        []
        if case == "sdk"
        else [[RuntimeError("auth 401")] if case == "stream" else []]
    )
    folder, registry, _, request = session(
        tmp_path, monkeypatch, *scripts, [chunk("other")], cloud=case == "sdk"
    )
    role(folder, 'provider="cloud"' if case == "sdk" else "")
    role(folder, name="b")
    await dispatch(request)
    payload = await result_of(request)
    refusal = await request("call", name="a", task="retry")
    assert isinstance(refusal, ToolError) and refusal.category == "execution"
    assert payload["error"] in refusal
    assert len(registry.snapshot()) == 1
    await dispatch(request, 2, "b")
    await collect(request, 2, "other")


@pytest.mark.asyncio
async def test_later_success_does_not_clear_provider_block(tmp_path, monkeypatch):
    stall = Stall()
    folder, _, _, request = session(
        tmp_path,
        monkeypatch,
        [stall, chunk("done")],
        [RuntimeError("auth 401")],
        slots=2,
    )
    role(folder)
    await dispatch(request)
    await asyncio.wait_for(stall.entered.wait(), 5)
    try:
        await dispatch(request, 2)
        assert (await result_of(request, 2))["error_kind"] == "provider"
    finally:
        stall.release.set()
    await collect(request, 1, "done")
    assert "auth 401" in await request("call", name="a", task="retry")


def report(status="refused", reason="needs edits"):
    return "report_outcome", {"status": status, "reason": reason}


def offered(provider, i=0):
    return {schema["function"]["name"] for schema in provider.schemas[i]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason", [("refused", "needs edits"), ("error", "bad input")]
)
async def test_reported_status_is_collectable(tmp_path, monkeypatch, status, reason):
    folder, registry, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(report(status, reason))],
        [chunk("cannot proceed")],
        [chunk("fixed")],
    )
    role(folder)
    await dispatch(request)
    await asyncio.wait_for(registry._runs[1].done_event.wait(), 5)
    row = (await request("status"))["agents"][0]
    assert row["status"] == status and row["has_unread_result"]
    assert "report_outcome" in offered(provider)
    assert provider.requests[1][-1]["content"]
    pending = registry.pending_nudge()
    assert [r.run_id for r in pending] == [1]
    registry.mark_nudged(pending)
    assert not registry.pending_nudge()
    raw = await result_of(request, raw=True)
    assert isinstance(raw, ToolError) and raw.category == "execution"
    payload = json.loads(raw)
    assert (payload["error"], payload["result"]) == (reason, "cannot proceed")
    assert payload["error_kind"] == "run"
    assert "cannot proceed" in (folder.parent.parent / payload["note_path"]).read_text()
    assert not registry.snapshot()[0]["has_unread_result"]
    await dispatch(request, 2)
    await collect(request, 2, "fixed")


@pytest.mark.asyncio
async def test_last_valid_report_wins(tmp_path, monkeypatch):
    folder, _, provider, request = session(
        tmp_path,
        monkeypatch,
        [
            calls(
                report("error", "first"),
                report("refused", "second"),
                report("done", "invalid"),
            )
        ],
        [chunk("final")],
    )
    role(folder)
    await dispatch(request)
    result = await result_of(request)
    assert (result["status"], result["error"]) == ("refused", "second")
    assert provider.requests[1][-1]["content"] != provider.requests[1][-2]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,case",
    [
        ("refused", "blank"),
        ("refused", "empty"),
        ("refused", "request"),
        ("refused", "limit"),
        ("error", "request"),
    ],
)
async def test_report_survives_blank_or_failed_final(
    tmp_path, monkeypatch, status, case
):
    followup = {
        "blank": [[chunk("   ")]],
        "empty": [[]],
        "request": [[RuntimeError("auth 401")]],
        "limit": [],
    }
    folder, _, _, request = session(
        tmp_path,
        monkeypatch,
        [calls(report(status), text="working")],
        *followup[case],
        [chunk("fixed")],
    )
    role(folder, "max_iterations=1" if case == "limit" else "")
    await dispatch(request)
    result = await result_of(request)
    assert result["status"] == status and result["error_kind"] == "run"
    assert result["result"] == ""
    assert "needs edits" in result["error"]
    if case == "blank":
        assert result["error"] == "needs edits"
    else:
        expected = {
            "empty": "empty response",
            "request": "auth 401",
            "limit": "max_iterations",
        }
        assert expected[case] in result["error"]
    await dispatch(request, 2)
    await collect(request, 2, "fixed")


@pytest.mark.asyncio
async def test_overflow_is_run_local(tmp_path, monkeypatch, loguru_caplog):
    """Baseline regression: a request too long for the model counts as a failed provider, which
    refuses the agent's next task."""
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [ContextOverflow(TOO_LONG)], [chunk("fixed")]
    )
    role(folder)
    await dispatch(request)
    payload = await result_of(request)

    assert (payload["status"], payload["error_kind"]) == ("error", "run")
    assert TOO_LONG in payload["error"]
    problems = loguru_caplog.at_level("WARNING")
    assert (len(problems), problems.channels) == (1, {"llm"})
    await dispatch(request, 2)
    await collect(request, 2, "fixed")
    assert provider.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["refused", "error"])
async def test_report_precedes_overflow(tmp_path, monkeypatch, status):
    """Preservation (R5): the agent's own report decides the run; the refusal is added to it."""
    folder, _, _, request = session(
        tmp_path, monkeypatch,
        [calls(report(status), text="working")], [ContextOverflow(TOO_LONG)], [chunk("fixed")],
    )
    role(folder)
    await dispatch(request)
    payload = await result_of(request)

    assert (payload["status"], payload["error_kind"]) == (status, "run")
    assert payload["error"].startswith("needs edits\n")
    assert TOO_LONG in payload["error"]
    await dispatch(request, 2)
    await collect(request, 2, "fixed")


class ClaudeServer(ChatServer):
    """One role's model: its entry is served when the test says so, and a lookup that ends without
    an answer is noted. ``chatting`` is set when the first chat request arrives."""

    def __init__(self, maximum, *replies):
        super().__init__(httpx2, *replies, listing=self._entry)
        self._maximum = maximum
        self.trace = []
        self.release, self.chatting = asyncio.Event(), asyncio.Event()

    async def _entry(self):
        self.trace.append("asked")
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.trace.append("ended")
            raise
        return anthropic_model(max_tokens=self._maximum)

    def __call__(self, request):
        if request.method == "POST":
            self.chatting.set()
        return super().__call__(request)

    async def reached(self, *signs):
        """Wait until the server has seen all of ``signs``, or give up after many turns of the
        event loop: a version that never sends them must fail an assertion, not hang."""
        for _ in range(2000):
            if all(sign() for sign in signs):
                return
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_agent_lookups_are_isolated(tmp_path, monkeypatch):
    """Baseline regression: a role without a cap looks one up for each request, and a role that
    sets its own never does. Now each run has one lookup of its own, which ends with that run."""
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("unused")], slots=2)
    with config.CONFIG_PATH.open("a") as file:
        file.write('[llm.claude]\ndriver="anthropic"\nmodel="base"\napi_key="k"\n')

    async def never(body):
        await asyncio.Event().wait()

    servers = {
        "open": ClaudeServer(64000, lambda body: anthropic_call(*READ), lambda body: stream_ok("anthropic")),
        "capped": ClaudeServer(8000, never),
    }
    build = ProviderOrchestrator().create

    def connected(cfg):
        with pytest.MonkeyPatch.context() as patched:
            patch_anthropic(patched, servers[cfg.model])
            return build(cfg)

    monkeypatch.setattr(provider_orchestrator, "create", connected)
    role(folder, 'provider="claude"\nmodel="open"', "a")
    role(folder, 'provider="claude"\nmodel="capped"\nmax_output_tokens=2048', "b")
    await dispatch(request, 1, "a")
    await dispatch(request, 2, "b")
    cold, capped = servers["open"], servers["capped"]
    await cold.reached(lambda: cold.trace)
    await capped.reached(lambda: capped.trace, capped.chatting.is_set)

    registry.cancel("b")
    assert (await result_of(request, 2))["status"] == "cancelled"
    waited = list(cold.chats)
    cold.release.set()
    await collect(request, 1, "ok")

    assert {"waited": waited, "cold": ([body["max_tokens"] for body in cold.chats], cold.trace),
            "capped": ([body["max_tokens"] for body in capped.chats], capped.trace)} == {
        "waited": [], "cold": ([64000, 64000], ["asked"]), "capped": ([2048], ["asked", "ended"]),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [True, False])
async def test_stop_and_timeout_override_report(tmp_path, monkeypatch, stop):
    stall = Stall()
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [calls(report())], [stall], [chunk("fixed")]
    )
    role(folder)
    await dispatch(request, timeout_s=1)
    await asyncio.wait_for(stall.entered.wait(), 5)
    if stop:
        registry.cancel("a")
    result = await result_of(request)
    assert "report_outcome" in offered(provider)
    assert provider.requests[1][-1]["content"]
    assert "needs edits" not in result["error"]
    if stop:
        assert result["status"] == "cancelled" and "error_kind" not in result
    else:
        assert result["status"] == "error" and result["error_kind"] == "run"
        assert "timeout" in result["error"]
    await dispatch(request, 2)
    await collect(request, 2, "fixed")


@pytest.mark.asyncio
async def test_queued_file_uses_current_profile(tmp_path, monkeypatch):
    stall = Stall()
    folder, reg, provider, request = session(
        tmp_path, monkeypatch, [stall, chunk("busy")], [chunk("review complete")]
    )
    role(folder, name="b")
    role(folder)
    await dispatch(request, name="b")
    try:
        await asyncio.wait_for(stall.entered.wait(), 5)
        await dispatch(request, 2)
        (folder / "a.md").write_text("REPLACEMENT")
        reg.set_parent_config(load_config_for_provider("remote"))
    finally:
        stall.release.set()
    await collect(request, 2, "review complete")
    assert "Review." in provider.requests[1][0]["content"]
    assert provider.models == ["L", "R"]


def write(path):
    return "file_editor", {
        "operation": "write",
        "file_path": str(path),
        "content": "mark",
    }


def tool_results(provider, i=1):
    return [msg["content"] for msg in provider.requests[i] if msg["role"] == "tool"]


@pytest.mark.asyncio
async def test_file_patterns_control_offers_and_execution(
    tmp_path, monkeypatch, install_global_plugins
):
    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.application.runtime_factory import create_agent_runtime
    from ayder_cli.core.context_manager_factory import context_manager_factory
    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME

    install_global_plugins(
        dict(name="demo", tags=("demo",), system_prompt="DEMO_BLOCK"),
        dict(name="bad", tags=("bad",), system_prompt="BAD_BLOCK"),
    )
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
    rejected = [
        write("victim"),
        ("bad_tool", {}),
        ("agent", {"action": "list"}),
        ("invented", {}),
    ]
    folder, reg, provider, request = session(
        tmp_path, monkeypatch, [calls(*rejected)], [chunk("review complete")]
    )
    role(
        folder,
        'tools=["file_*","read*","*tool","skill"]\ndeny_tools=["*editor","bad_*"]',
    )
    await dispatch(request)
    result = await result_of(request)
    expected = {"file_explorer", "read_file", "demo_tool", "skill", "report_outcome"}
    assert offered(provider) == offered(provider, 1) == expected
    assert provider.schemas[0] == provider.schemas[1] == frozen[0][1]
    prompt = provider.requests[0][0]["content"]
    assert prompt == frozen[0][0] == provider.requests[1][0]["content"]
    block = TOOL_DEFINITIONS_BY_NAME["skill"].system_prompt
    assert block and block in prompt
    assert "DEMO_BLOCK" in prompt and "BAD_BLOCK" not in prompt
    for (name, _), error in zip(rejected, tool_results(provider), strict=True):
        assert name in error and "not given" in error
    assert not (tmp_path / "project/victim").exists()
    assert "permission_denied" not in result
    rt = create_agent_runtime(
        agent_config=AgentDefinition.parse("a.md", (folder / "a.md").read_text()),
        parent_config=load_config(),
        project_ctx=reg._project_ctx,
        process_manager=MagicMock(),
        permissions={"r", "w"},
        session_tags=None,
    )
    assert set(rt.tool_registry.get_registered_tools()) == expected
    refusal = rt.tool_registry.execute("file_editor", {})
    assert isinstance(refusal, ToolError) and "not given" in refusal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header,extra",
    [
        ("tools=[]", set()),
        ('tools=["read?file","[b]ash"]', set()),
        ('deny_tools=["*"]', set()),
        ('tools=["read*_file","*ash"]', {"read_file", "bash"}),
    ],
)
async def test_empty_and_literal_patterns(tmp_path, monkeypatch, header, extra):
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")]
    )
    role(folder, header)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert offered(provider) == extra | {"report_outcome"}


EXCLUSIONS = ['tools=["read_file"]', 'deny_tools=["bash"]']


@pytest.mark.asyncio
@pytest.mark.parametrize("header", EXCLUSIONS)
async def test_bash_exclusion(tmp_path, monkeypatch, header):
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")]
    )
    role(folder, header)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert "bash" not in offered(provider)


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["", 'tools=["*"]'])
async def test_default_fleet_has_all_session_tools(tmp_path, monkeypatch, header):
    from ayder_cli.tools.definition import _BUILTIN_DEFINITIONS

    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")]
    )
    role(folder, header)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert offered(provider) == {td.name for td in _BUILTIN_DEFINITIONS} | {
        "report_outcome"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["", *EXCLUSIONS])
async def test_shell_block_tracks_bash(tmp_path, monkeypatch, header):
    from ayder_cli.application.runtime_factory import AGENT_SHELL_BLOCK

    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")]
    )
    role(folder, header)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert AGENT_SHELL_BLOCK
    assert (AGENT_SHELL_BLOCK in provider.requests[0][0]["content"]) == (not header)


@pytest.mark.asyncio
async def test_unmatched_allow_is_advisory(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("review complete")])
    role(
        folder,
        'tools=["read*","absent_*","typo"]\ndeny_tools=["read_file","also_absent"]',
    )
    row = (await request())["agents"][0]
    reply = await dispatch(request)
    await collect(request, 1, "review complete")
    for text in (str(row.get("warnings", [])), reply):
        assert "absent_*" in text and "typo" in text
        assert not any(
            pattern in text for pattern in ("read*", "read_file", "also_absent")
        )


@pytest.mark.asyncio
async def test_no_allow_warning_for_default(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("review complete")])
    role(folder)
    assert not (await request())["agents"][0].get("warnings")
    assert "warning" not in (await dispatch(request)).lower()
    await collect(request, 1, "review complete")


DENIAL = "Permission denied for 'file_editor': requires 'w' (session: readOnly, noExecute, noHttp)"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["done", "refused", "timeout", "cancelled"])
async def test_read_only_denial_and_scratch(tmp_path, monkeypatch, end):
    stall = Stall()
    target = tmp_path / "scratch/ok"
    name, args = write(target)
    args["path"] = args.pop("file_path")
    tools = [write("project.txt"), (name, args)]
    if end == "refused":
        tools.append(report())
    folder, reg, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(*tools)],
        [stall, chunk("review complete")],
        grants={"r"},
    )
    role(folder)
    await dispatch(request, timeout_s=1 if end == "timeout" else 10)
    try:
        await asyncio.wait_for(stall.entered.wait(), 5)
        assert not (tmp_path / "project/project.txt").exists()
        assert target.read_text() == "mark"
        assert tool_results(provider)[0] == DENIAL
        status = (await request("status"))["agents"][0]
        assert status["status"] == "working"
        assert status["permission_denied"] == ["file_editor (w)"]
        assert (await request("read_result", run_id=1))["permission_denied"] == [
            "file_editor (w)"
        ]
        if end == "cancelled":
            reg.cancel("a")
        elif end != "timeout":
            stall.release.set()
        result = await result_of(request)
        assert result["permission_denied"] == ["file_editor (w)"]
        assert (await request("read_result", run_id=1))["permission_denied"] == [
            "file_editor (w)"
        ]
        assert result["status"] == ("error" if end == "timeout" else end)
        if end == "done":
            assert (
                "review complete"
                in (folder.parent.parent / result["note_path"]).read_text()
            )
    finally:
        stall.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["symlink", "no_scratch", "traversal", "absolute"])
async def test_scratch_boundary(tmp_path, monkeypatch, case):
    scratch = tmp_path / "scratch"
    candidate = {
        "symlink": scratch / "link/out",
        "no_scratch": scratch / "out",
        "traversal": scratch / "../project/out",
        "absolute": tmp_path / "project/out",
    }[case]
    folder, reg, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(write(candidate))],
        [chunk("review complete")],
        grants={"r"},
    )
    if case == "symlink":
        (scratch / "link").symlink_to(tmp_path / "project")
    elif case == "no_scratch":
        reg._project_ctx.scratch_dir = None
    role(folder)
    await dispatch(request)
    result = await result_of(request)
    assert tool_results(provider) == [DENIAL]
    assert result["permission_denied"] == ["file_editor (w)"]
    assert not candidate.exists()


async def run_path_plugin(tmp_path, monkeypatch, args):
    from tests.tools.plugin_fixtures import write_plugin

    folder, _, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(("move_tool", args))],
        [chunk("review complete")],
        grants={"r"},
    )
    role(folder)
    plugin = write_plugin(folder.parent / "plugins", "move", tags=("core",))
    definition = next(plugin.glob("*_defs.py"))
    definition.write_text(
        definition.read_text()
        .replace(
            "parameters=", "permission='w', path_parameters=('src', 'dst'), parameters="
        )
        .replace(
            "'properties': {}",
            "'properties': {'src': {'type': 'string'}, 'dst': {'type': 'string'}}",
        )
    )
    implementation = next(plugin.glob("*_impl.py"))
    implementation.write_text(
        implementation.read_text().replace("run()", "run(src=None, dst=None)")
    )
    await dispatch(request)
    result = await result_of(request)
    assert "move_tool" in offered(provider)
    return tool_results(provider), result


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["none", "empty", "mixed"])
async def test_all_supplied_write_paths_must_be_scratch(
    tmp_path, monkeypatch, restore_tool_tables, case
):
    args = {
        "none": {},
        "empty": {"src": ""},
        "mixed": {"src": str(tmp_path / "scratch/in"), "dst": "project.txt"},
    }[case]
    messages, result = await run_path_plugin(tmp_path, monkeypatch, args)
    assert messages == [DENIAL.replace("file_editor", "move_tool")]
    assert result["permission_denied"] == ["move_tool (w)"]


@pytest.mark.asyncio
async def test_two_scratch_paths_run(tmp_path, monkeypatch, restore_tool_tables):
    args = {key: str(tmp_path / "scratch" / key) for key in ["src", "dst"]}
    messages, result = await run_path_plugin(tmp_path, monkeypatch, args)
    assert messages == ["ran move"]
    assert "permission_denied" not in result


@pytest.mark.asyncio
async def test_read_only_exact_tools(tmp_path, monkeypatch):
    from ayder_cli.application.runtime_factory import AGENT_SHELL_BLOCK

    folder, _, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(("bash", {"command": "true"}))],
        [chunk("review complete")],
        grants={"r"},
    )
    role(folder)
    await dispatch(request)
    result = await result_of(request)
    assert offered(provider) == {
        "file_explorer",
        "read_file",
        "search_codebase",
        "get_project_structure",
        "skill",
        "file_editor",
        "report_outcome",
    }
    assert AGENT_SHELL_BLOCK not in provider.requests[0][0]["content"]
    (error,) = tool_results(provider)
    assert "bash" in error and "not given" in error
    assert "permission_denied" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grants,expected",
    [
        ({"r"}, ["readOnly", "noExecute", "noHttp"]),
        ({"r", "x"}, ["readOnly", "noHttp"]),
        ({"r", "w", "http"}, ["noExecute"]),
        ({"r", "w", "x", "http"}, []),
    ],
)
async def test_permission_flags_at_list_call_and_start(
    tmp_path, monkeypatch, grants, expected
):
    from ayder_cli.prompts import (
        ENVIRONMENT_PROMPT,
        READ_ONLY_GUIDANCE,
        agent_permission_block,
    )

    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants=grants
    )
    role(folder)
    payload = await request()
    reply = await dispatch(request)
    await collect(request, 1, "review complete")
    assert payload.get("permission_flags", []) == expected
    flags = ["readOnly", "noExecute", "noHttp"]
    assert [flag for flag in flags if flag in reply] == expected
    prompt = provider.requests[0][0]["content"]
    block = agent_permission_block(expected)
    if expected:
        assert block and block in prompt
        assert prompt.index(ENVIRONMENT_PROMPT.split("{")[0]) < prompt.index(block)
        assert ", ".join(expected) in block
    else:
        assert not block and agent_permission_block(flags) not in prompt
    assert [flag for flag in flags if flag in prompt] == expected
    assert (READ_ONLY_GUIDANCE in prompt) == ("w" not in grants)


async def ollama_run(tmp_path, monkeypatch, status, configured=False):
    from ollama import ResponseError

    message = {404: "model 'ghost' not found", 500: "server error", -1: "EOF"}[status]
    retry = "enabled=true\nmax_attempts=2\ninitial_delay_seconds=0\njitter=false"
    if configured:
        retry += '\nretry_on_names=["ResponseError"]'
    folder, _, provider, request = session(
        tmp_path, monkeypatch,
        [ResponseError(message, status_code=status)], [chunk("review complete")],
        grants={"r"}, retry=retry,
    )
    role(folder, 'model="ghost"')
    await dispatch(request)
    return provider, await result_of(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_ollama_missing_model_stops_run(tmp_path, monkeypatch, configured):
    provider, result = await ollama_run(tmp_path, monkeypatch, 404, configured)
    assert provider.calls == 1
    assert result["status"] == "error" and result["error_kind"] == "provider"
    assert "model 'ghost' not found" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, -1])
async def test_ollama_transient_run_recovers(tmp_path, monkeypatch, status):
    provider, result = await ollama_run(tmp_path, monkeypatch, status)
    assert provider.calls == 2
    assert result["status"] == "done" and "review complete" in result["result"]


CREATION = dict(name="a", description="Reviewer", system_prompt="ROLE_A")
CUSTOM = dict(
    provider="remote",
    model="M-unknown",
    tools=["read_*"],
    deny_tools=["read_secret"],
    context="preserved",
)


async def create(registry, **overrides):
    from ayder_cli.agents.tool import make_create_agent_handler

    return await asyncio.to_thread(
        make_create_agent_handler(registry), **(CREATION | overrides)
    )


def remove_remote():
    path = config.CONFIG_PATH
    original = path.read_text()
    before, _, after = original.partition("[llm.remote]")
    path.write_text(before + "[retry]" + after.partition("[retry]")[2])
    return original


@pytest.mark.asyncio
async def test_create_session_and_dispatch(tmp_path, monkeypatch):
    profiles = []
    folder, registry, provider, request = session(
        tmp_path,
        monkeypatch,
        [chunk("review complete")],
        grants={"r"},
        profiles=profiles,
    )
    await create(registry, **CUSTOM)
    rows = (await request())["agents"]
    assert [row["source"] for row in rows] == ["session"]
    expected = CUSTOM | {"name": "a", "description": "Reviewer"}
    assert {key: rows[0][key] for key in expected} == expected
    assert not (folder / "a.md").exists() and not registry.snapshot()
    assert not AgentCatalog(registry.catalog.ctx).scan().present
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert profiles == ["remote"] and provider.models == ["M-unknown"]
    assert "ROLE_A" in provider.requests[0][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields,cause",
    [
        ({"name": "../a"}, "name"),
        ({"provider": "ghost"}, "ghost"),
        ({"tools": ["agent"]}, "reserved agent tool agent"),
        ({"deny_tools": ["create_agent"]}, "reserved agent tool create_agent"),
        ({"context": "forever"}, "context"),
        ({"description": " "}, "description"),
        ({"system_prompt": ""}, "system_prompt"),
    ],
)
async def test_create_invalid_fields(tmp_path, monkeypatch, fields, cause):
    _, registry, _, request = session(tmp_path, monkeypatch, [], grants={"r"})
    error = await create(registry, **fields)
    assert isinstance(error, ToolError) and cause in error
    assert not (await request())["agents"]


@pytest.mark.asyncio
async def test_session_name_ownership(tmp_path, monkeypatch):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    await create(registry)
    duplicate = await create(registry, system_prompt="OTHER")
    assert isinstance(duplicate, ToolError) and "session" in duplicate
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "a.md"
    for text in ("FILE_A", "---\n"):
        path.write_text(text)
        duplicate = await create(registry)
        assert isinstance(duplicate, ToolError) and "a.md" in duplicate
        assert "project" in duplicate
        (row,) = (await request())["agents"]
        assert row["source"] == "project"
        if text == "FILE_A":
            await dispatch(request)
            await collect(request, 1, "review complete")
            assert "FILE_A" in provider.requests[0][0]["content"]
        else:
            assert row["problem"] == await request("call", name="a", task="inspect")
    path.unlink()
    assert (await request())["agents"][0]["source"] == "session"
    await dispatch(request, 2)
    await collect(request, 2, "review complete")
    assert "ROLE_A" in provider.requests[1][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [True, False])
async def test_session_folder_recovery(tmp_path, monkeypatch, link):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    await create(registry)
    folder.parent.mkdir(exist_ok=True)
    if link:
        folder.symlink_to(tmp_path)
    else:
        folder.touch()
    listing = await request()
    assert not listing["agents"] and listing["problem"]
    assert await create(registry, name="b") == listing["problem"]
    assert await request("call", name="a", task="inspect") == listing["problem"]
    folder.unlink()
    assert [r["name"] for r in (await request())["agents"]] == ["a"]
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert "ROLE_A" in provider.requests[0][0]["content"]


@pytest.mark.asyncio
async def test_session_profile_recovery(tmp_path, monkeypatch):
    _, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    await create(registry, provider="remote")
    original = remove_remote()
    rows = (await request())["agents"]
    assert [row["source"] for row in rows] == ["session"]
    problem = rows[0]["problem"]
    assert "remote" in problem and "session" in await create(registry)
    assert await request("call", name="a", task="inspect") == problem
    config.CONFIG_PATH.write_text(original)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert provider.models == ["R"]


@pytest.mark.asyncio
async def test_replace_during_run(tmp_path, monkeypatch):
    stall = Stall()
    _, registry, provider, request = session(
        tmp_path,
        monkeypatch,
        [stall, chunk("first")],
        [chunk("second")],
        [chunk("third")],
        grants={"r"},
    )
    await create(registry)
    await dispatch(request)
    try:
        await asyncio.wait_for(stall.entered.wait(), 5)
        await dispatch(request, 2)
        assert registry.read_result(2)["status"] == "queued"
        reply = await create(
            registry, replace=True, system_prompt="ROLE_B", provider="remote"
        )
        assert not isinstance(reply, ToolError)
    finally:
        stall.release.set()
        await collect(request, 1, "first")
        await collect(request, 2, "second")
    await dispatch(request, 3)
    await collect(request, 3, "third")
    assert provider.models == ["L", "L", "R"]
    for messages, marker in zip(provider.requests, ("ROLE_A", "ROLE_A", "ROLE_B")):
        assert marker in messages[0]["content"]


@pytest.mark.asyncio
async def test_replace_new_or_missing_profile(tmp_path, monkeypatch):
    _, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    made = await create(registry, replace=True, provider="remote")
    assert not isinstance(made, ToolError)
    remove_remote()
    assert "remote" in (await request())["agents"][0]["problem"]
    repaired = await create(registry, replace=True, provider="local")
    assert not isinstance(repaired, ToolError)
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert provider.models == ["L"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["FILE_A", "---\n", None])
async def test_replace_honors_project_and_folder(tmp_path, monkeypatch, text):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    await create(registry)
    if text is None:
        folder.parent.mkdir(exist_ok=True)
        folder.symlink_to(tmp_path)
        obstruction = folder
        cause = (await request())["problem"]
    else:
        folder.mkdir(parents=True, exist_ok=True)
        obstruction = folder / "a.md"
        obstruction.write_text(text)
        cause = "a.md"
    reply = await create(registry, replace=True, system_prompt="ROLE_B")
    assert isinstance(reply, ToolError) and cause in reply
    obstruction.unlink()
    await dispatch(request)
    await collect(request, 1, "review complete")
    assert "ROLE_A" in provider.requests[0][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("link", [False, True])
async def test_save_round_trip_and_delete(tmp_path, monkeypatch, replace, link):
    from ayder_cli.agents.definition import AgentDefinition

    folder, registry, _, request = session(tmp_path, monkeypatch, [], grants={"r", "w"})
    if link:
        roles = tmp_path / "project/roles"
        roles.mkdir()
        folder.parent.mkdir(exist_ok=True)
        folder.symlink_to(roles)
    if replace:
        await create(registry)
    fields = CUSTOM | {"system_prompt": "Réviser\n---\nROLE_B"}
    await create(registry, save=True, replace=replace, **fields)
    path = folder / "a.md"
    assert path.is_file()
    expected = AgentDefinition(**(CREATION | fields))
    assert AgentDefinition.parse(path.name, path.read_bytes().decode()) == expected
    assert (await request())["agents"][0]["source"] == "project"
    path.unlink()
    assert not (await request())["agents"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,replace",
    [("session", False)]
    + [(kind, flag) for kind in ("FILE_A", "---\n", "link") for flag in (False, True)],
)
async def test_save_name_conflicts(tmp_path, monkeypatch, kind, replace):
    folder, registry, _, request = session(tmp_path, monkeypatch, [], grants={"r", "w"})
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "a.md"
    target = tmp_path / "missing"
    if kind == "session":
        await create(registry)
    elif kind == "link":
        path.symlink_to(target)
    else:
        path.write_text(kind)
    reply = await create(registry, save=True, replace=replace, system_prompt="OTHER")
    cause = "session" if kind == "session" else "a.md"
    assert isinstance(reply, ToolError) and cause in reply
    if kind == "session":
        assert (
            not path.exists() and (await request())["agents"][0]["source"] == "session"
        )
        assert registry.catalog.scan().definitions["a"].system_prompt == "ROLE_A"
    elif kind == "link":
        assert path.readlink() == target and not target.exists()
    else:
        assert path.read_bytes() == kind.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [False, True])
async def test_save_outside_refused(tmp_path, monkeypatch, parent):
    folder, registry, _, request = session(tmp_path, monkeypatch, [], grants={"r", "w"})
    await create(registry)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = folder.parent if parent else folder
    link.parent.mkdir(exist_ok=True)
    original = tmp_path / "original"
    if link.exists():
        link.rename(original)
    link.symlink_to(outside)
    problem = (await request())["problem"]
    for name in ("b", "a"):
        reply = await create(
            registry, name=name, save=True, replace=name == "a", system_prompt="OTHER"
        )
        assert isinstance(reply, ToolError) and reply == problem
    assert not list(outside.iterdir())
    link.unlink()
    if original.exists():
        original.rename(link)
    assert [r["name"] for r in (await request())["agents"]] == ["a"]
    assert registry.catalog.scan().definitions["a"].system_prompt == "ROLE_A"


@pytest.mark.asyncio
async def test_create_with_task(tmp_path, monkeypatch):
    _, registry, provider, request = session(
        tmp_path, monkeypatch, [chunk("review complete")], grants={"r"}
    )
    reply = await create(registry, task="inspect")
    assert len(registry.snapshot()) == 1
    await collect(request, 1, "review complete")
    first, _, dispatch_reply = reply.partition("\n")
    assert re.search(r"\ba\b", first) and "run #1" in dispatch_reply
    assert "ROLE_A" in provider.requests[0][0]["content"]
    assert [m["content"] for m in provider.requests[0] if m["role"] == "user"] == [
        "inspect"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["", "  ", "inspect"])
async def test_create_dispatch_refusal(tmp_path, monkeypatch, task):
    _, registry, provider, request = session(
        tmp_path, monkeypatch, [RuntimeError("auth 401")], grants={"r"}
    )
    blocked = task == "inspect"
    if blocked:
        await create(registry)
        await dispatch(request)
        assert (await result_of(request))["error_kind"] == "provider"
    reply = await create(registry, task=task, replace=blocked, system_prompt="ROLE_B")
    assert isinstance(reply, ToolError)
    refusal = await request("call", name="a", task=task)
    assert isinstance(refusal, ToolError) and reply.category == refusal.category
    first, _, rest = reply.partition("\n")
    assert re.search(r"\ba\b", first) and rest == refusal
    assert [r["name"] for r in (await request())["agents"]] == ["a"]
    assert registry.catalog.scan().definitions["a"].system_prompt == "ROLE_B"
    assert len(registry.snapshot()) == provider.calls == int(blocked)


def creation_tools(registry):
    from ayder_cli.agents.tool import (
        AGENT_TOOL_DEFINITION,
        CREATE_AGENT_TOOL_DEFINITION,
        make_create_agent_handler,
    )
    from ayder_cli.tools.registry import create_default_registry

    tools = create_default_registry(registry.catalog.ctx)
    tools.register_dynamic_tool(AGENT_TOOL_DEFINITION, create_agent_handler(registry))
    tools.register_dynamic_tool(
        CREATE_AGENT_TOOL_DEFINITION, make_create_agent_handler(registry)
    )
    return tools


@pytest.mark.asyncio
@pytest.mark.parametrize("save", [True, "true"])
async def test_create_permission_from_request(tmp_path, monkeypatch, save):
    from ayder_cli.application.execution_policy import (
        ExecutionPolicy,
        PermissionDeniedError,
        ToolRequest,
    )

    folder, registry, _, request = session(tmp_path, monkeypatch, [], grants={"r"})
    tools = creation_tools(registry)
    policy = ExecutionPolicy({"r"})
    write_request = ToolRequest("create_agent", CREATION | {"save": save})
    denied = await asyncio.to_thread(policy.execute_with_registry, write_request, tools)
    assert not denied.success and isinstance(denied.error, PermissionDeniedError)
    assert denied.error.required_permission == "w"
    assert not policy.execute(write_request).success
    assert policy.get_confirmation_requirement(
        "create_agent", arguments=write_request.arguments
    ).requires_confirmation
    assert not (await request())["agents"] and not (folder / "a.md").exists()
    for name, options in (("b", {}), ("c", {"save": False}), ("d", {"save": "false"})):
        args = CREATION | {"name": name} | options
        assert not policy.get_confirmation_requirement(
            "create_agent", arguments=args
        ).requires_confirmation
        result = await asyncio.to_thread(
            policy.execute_with_registry, ToolRequest("create_agent", args), tools
        )
        assert result.success and not (folder / f"{name}.md").exists()
    policy = ExecutionPolicy({"r", "w"})
    result = await asyncio.to_thread(policy.execute_with_registry, write_request, tools)
    assert result.success and (folder / "a.md").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"save": False}, {"save": True}])
async def test_cut_off_creation_requires_resend(tmp_path, monkeypatch, options):
    from tests.loops.turn_fakes import make_loop, tool_messages

    grants = {"r", "w"}
    folder, registry, _, _ = session(tmp_path, monkeypatch, [], grants=grants)
    args = CREATION | options
    listing = ("agent", {"action": "list"})
    main = ScriptedProvider(
        [chunk(calls=[delta("cut", "create_agent", json.dumps(args)[:-1])])],
        [calls(listing)],
        [calls(("create_agent", args))],
        [calls(listing)],
        [chunk("ack")],
    )
    loop = make_loop(
        main,
        registry=creation_tools(registry),
        permissions=grants,
        tool_tags=frozenset({"agents"}),
    )
    await loop.run()
    messages = tool_messages(loop)
    assert json.loads(messages[1]["content"])["agents"] == []
    rows = json.loads(messages[3]["content"])["agents"]
    saved = options.get("save", False)
    assert [row["source"] for row in rows] == ["project" if saved else "session"]
    assert (folder / "a.md").exists() is saved


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list", "cancel", "stop", "destroy"])
async def test_reserved_agent_names(tmp_path, monkeypatch, name):
    folder, registry, provider, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, name=name)
    row, = (await request())["agents"]
    assert f"{name}.md" in row.get("problem", "")
    problems = [row["problem"]]
    assert isinstance(await request("call", name=name, task="inspect"), ToolError)
    path = folder / f"{name}.md"
    path.unlink()
    for save in (False, True):
        result = await create(registry, name=name, save=save)
        assert isinstance(result, ToolError) and result.category == "validation"
        assert not path.exists()
        problems.append(str(result))
    assert not registry.snapshot() and not provider.calls
    for problem in problems:
        assert "reserved" in problem.lower() and "/agent" in problem


KEPT = 'context="preserved"'


def context_id(reply):
    found = re.search(r"\b[0-9a-f]{4}-[0-9a-f]{4}\b", reply)
    assert found, reply
    return found.group()


@pytest.mark.asyncio
async def test_default_kept_dispatch_ids(tmp_path, monkeypatch):
    stops = [Stall() for _ in range(3)]
    folder, _, provider, request = session(
        tmp_path, monkeypatch, *([s, chunk("ok")] for s in stops), slots=3
    )
    role(folder, KEPT)
    ids = {}
    try:
        for n, task in enumerate(("one", "two", "three"), 1):
            ids[n] = context_id(await request("call", name="a", task=task))
            await asyncio.wait_for(stops[n - 1].entered.wait(), 5)
            pending = await request("read_result", run_id=n)
            assert pending.get("context_id") == ids[n]
            assert [m["content"] for m in provider.requests[-1] if m["role"] == "user"] == [task]
        assert len(set(ids.values())) == 3
        rows = (await request("status"))["agents"]
        assert {r["run_id"]: r.get("context_id") for r in rows} == ids
        for key in ids.values():
            assert (tmp_path / "scratch" / key).is_dir()
    finally:
        for stop in stops:
            stop.release.set()
    for n, key in ids.items():
        assert (await result_of(request, n))["context_id"] == key


@pytest.mark.asyncio
async def test_context_override_and_create_task(tmp_path, monkeypatch):
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    role(folder, name="b")
    key = context_id(await dispatch(request, name="b", context="preserved"))
    assert (await result_of(request))["context_id"] == key
    await dispatch(request, 2, context="temp")
    assert "context_id" not in await result_of(request, 2)
    reply = await create(registry, name="c", context="preserved", task="inspect")
    assert context_id(reply) == (await result_of(request, 3))["context_id"]
    assert isinstance(await request("call", name="a", task=" "), ToolError)
    assert len(registry.snapshot()) == 3


async def kept_call(request, task="first", *, name="a", key=None, **extra):
    if key is not None:
        extra["context_id"] = key
    reply = await request("call", name=name, task=task, **extra)
    assert not isinstance(reply, ToolError), reply
    actual = context_id(reply)
    if key is not None:
        assert actual == key
    return actual


def users(messages):
    return [m["content"] for m in messages if m["role"] == "user"]


@pytest.mark.asyncio
async def test_continue_then_share(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from ayder_cli.application import runtime_factory

    class Clock:
        instant = datetime(2026, 12, 19, 8)

        @classmethod
        def now(cls):
            return cls.instant

    monkeypatch.setattr(runtime_factory, "datetime", Clock)
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("first answer")], [chunk("second answer")]
    )
    role(folder, KEPT)
    (folder / "b.md").write_text('---\nprovider="remote"\ntools=["read_file"]\n---\nROLE_B')
    key = await kept_call(request)
    await collect(request, 1, "first answer")
    Clock.instant += timedelta(minutes=5)
    await kept_call(request, "again", key=key)
    await collect(request, 2, "second answer")
    one, two = provider.requests
    assert two == one + [
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "again"},
    ]
    marker = tmp_path / "scratch" / key / "marker.txt"
    marker.write_text("shared-marker")
    provider.iterations.extend([
        [calls(("read_file", {"file_path": str(marker)}))], [chunk("done")]
    ])
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 3, "done")
    three = provider.requests[2]
    assert three[1:-1] == two[1:] + [
        {"role": "assistant", "content": "second answer"},
    ]
    assert three[-1]["role"] == "user"
    assert_switch(three[-1]["content"], "review", "a", "b")
    assert "Review." not in three[0]["content"]
    assert "ROLE_B" in three[0]["content"] and "ROLE_B" not in two[0]["content"]
    assert provider.models[2] == "R" and offered(provider, 2) == {"read_file", "report_outcome"}
    assert "shared-marker" in tool_results(provider, 3)[0]


@pytest.mark.asyncio
async def test_followup_rebuilds_changed_inputs(tmp_path, monkeypatch):
    from tests.tools.test_skill_tool import _write_skill

    folder, registry, provider, request = session(tmp_path, monkeypatch, [chunk("ok")])
    await create(registry, context="preserved")
    key = await kept_call(request)
    await collect(request, 1, "ok")
    await create(registry, replace=True, system_prompt="EDITED")
    await kept_call(request, "replace", key=key)
    await collect(request, 2, "ok")
    assert "EDITED" in provider.requests[-1][0]["content"]
    _write_skill(tmp_path / "project", "alpha")
    folder.mkdir(exist_ok=True)
    for n, header in enumerate(('', 'tools=["read_file"]', 'skills=["alpha"]'), 3):
        (folder / "a.md").write_text(f"---\n{header}\n---\nCHANGED")
        await kept_call(request, f"step {n}", key=key)
        await collect(request, n, "ok")
        messages = provider.requests[-1]
        assert "CHANGED" in messages[0]["content"]
        assert len(users(messages)) == n
        assert messages[0] != provider.requests[-2][0]
    assert offered(provider, 3) == {"read_file", "report_outcome"}
    assert "alpha" in messages[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["blank", "stream", "timeout"])
async def test_no_old_deliverable(tmp_path, monkeypatch, failure):
    stall = Stall()
    script = {"blank": chunk("  "), "stream": RuntimeError("auth 401"), "timeout": stall}
    folder, _, _, request = session(
        tmp_path, monkeypatch, [chunk("first answer")], [script[failure]]
    )
    role(folder, KEPT)
    key = await kept_call(request)
    await collect(request, 1, "first answer")
    await kept_call(request, "again", key=key, timeout_s=1)
    if failure == "timeout":
        await asyncio.wait_for(stall.entered.wait(), 5)
    result = await result_of(request, 2)
    assert result["status"] == "error"
    assert result["error_kind"] == ("provider" if failure == "stream" else "run")
    assert "first answer" not in result["result"]
    if result["note_path"]:
        assert "first answer" not in (tmp_path / "project" / result["note_path"]).read_text()


def check_pairs(messages):
    pending = set()
    for message in messages:
        if message["role"] == "tool":
            assert message["tool_call_id"] in pending
            pending.remove(message["tool_call_id"])
        else:
            assert not pending
            pending.update(c["id"] for c in message.get("tool_calls") or [])
    assert not pending


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["refused", "stream", "timeout"])
async def test_continue_after_non_success(tmp_path, monkeypatch, end):
    stall = Stall()
    last = {"refused": chunk("declined"), "timeout": stall, "stream": RuntimeError("auth 401")}
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [calls(report() if end == "refused" else READ)],
        [last[end]], [chunk("done")]
    )
    role(folder, KEPT)
    role(folder, name="b")
    key = await kept_call(request, timeout_s=1)
    if end == "timeout":
        await asyncio.wait_for(stall.entered.wait(), 5)
    result = await result_of(request)
    assert result["status"] == ("refused" if end == "refused" else "error")
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 2, "done")
    turns = users(provider.requests[-1])
    assert turns[:-1] == ["first"]
    assert_switch(turns[-1], "review", "a", "b")
    assert tool_results(provider, 2)
    check_pairs(provider.requests[-1])
    if end == "stream":
        assert "auth 401" in await request("call", name="a", task="retry", context_id=key)


@pytest.mark.asyncio
async def test_context_waiter_uses_no_slot(tmp_path, monkeypatch):
    first, free, second = Stall(), Stall(), Stall()
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [first, chunk("one")], [free, chunk("other")],
        [second, chunk("two")], [chunk("three")], slots=2,
    )
    role(folder, KEPT)
    role(folder, name="b")
    try:
        key = await kept_call(request)
        await asyncio.wait_for(first.entered.wait(), 5)
        await kept_call(request, "second", name="b", key=key)
        await kept_call(request, "third", key=key)
        await kept_call(request, "free")
        await asyncio.wait_for(free.entered.wait(), 5)
        assert users(provider.requests[-1]) == ["free"]
        for n in (2, 3):
            assert (await request("read_result", run_id=n))["status"] == "queued"
        first.release.set()
        await asyncio.wait_for(second.entered.wait(), 5)
        turns = users(provider.requests[-1])
        assert turns[:-1] == ["first"]
        assert_switch(turns[-1], "second", "a", "b")
        second.release.set()
        await collect(request, 3, "three")
        final = users(provider.requests[-1])
        assert final[:-1] == turns
        assert_switch(final[-1], "third", "b", "a")
    finally:
        for gate in (first, free, second):
            gate.release.set()
    await collect(request, 4, "other")


@pytest.mark.asyncio
async def test_reject_context_mismatch(tmp_path, monkeypatch):
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    role(folder, name="b")
    key = await kept_call(request)
    await collect(request, 1, "ok")
    for args in (dict(context="temp", context_id=key),
                 dict(context_id="dead-beef" if key != "dead-beef" else "aaaa-bbbb"),
                 dict(context_id=key, branch_name="agent/x")):
        reply = await request("call", name="b", task="inspect", **args)
        assert isinstance(reply, ToolError) and reply.category == "validation"
        if "branch_name" in args:
            assert key in reply and "project" in reply
    assert len(registry.snapshot()) == 1


@pytest.mark.asyncio
async def test_context_listing_matches_history(tmp_path, monkeypatch):
    stall = Stall()
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [calls(READ)], [chunk("réponse")],
        [stall, chunk("reviewed")], [chunk("done")],
    )
    (tmp_path / "project/README.md").write_text("İzmir 🌿")
    role(folder, KEPT)
    role(folder, name="b")
    key = await kept_call(request)
    await collect(request, 1, "réponse")
    try:
        await kept_call(request, "review", name="b", key=key)
        await asyncio.wait_for(stall.entered.wait(), 5)
        await kept_call(request, "later", key=key)
        messages = provider.requests[-1]
        assert "İzmir" in str(messages)
        size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")))
        rows = (await request())["agents"]
        assert len(rows) == 2
        for row, peer in zip(rows, ["b", "a"], strict=True):
            assert row.get("contexts") == [{
                "id": key, "branch": None, "message_count": len(messages),
                "characters": size, "other_agents": [peer], "run_id": 2,
            }]
    finally:
        stall.release.set()
    await collect(request, 3, "done")
    assert (await request())["agents"][0]["contexts"][0]["run_id"] is None


class HoldCancellation(asyncio.Event):
    """Let a scripted stream acknowledge cancellation before it exits."""

    def __init__(self):
        super().__init__()
        self.stopping = asyncio.Event()
        self.finish = asyncio.Event()

    async def wait(self):
        try:
            return await super().wait()
        except asyncio.CancelledError:
            self.stopping.set()
            await self.finish.wait()
            raise


@pytest.mark.asyncio
async def test_cancel_settles_queue_immediately(tmp_path, monkeypatch):
    stall = Stall()
    folder, registry, provider, request = session(tmp_path, monkeypatch, [stall, chunk("ok")])
    role(folder)
    role(folder, name="b")
    completed = []
    registry._on_complete = lambda rid, run: completed.append(rid)
    try:
        await dispatch(request)
        await asyncio.wait_for(stall.entered.wait(), 5)
        await dispatch(request, 2, "b")
        started = asyncio.Event()

        async def read():
            started.set()
            return await registry.await_run(2, 5)

        waiter = asyncio.create_task(read())
        await started.wait()
        assert registry.cancel("b")
        assert registry._runs[2].done_event.is_set()
        assert (await waiter)["status"] == "cancelled"
        assert registry.create_run("b", "also queued") == 3
        assert registry.cancel("b") and registry._runs[3].done_event.is_set()
    finally:
        stall.release.set()
    await collect(request, 1, "ok")
    assert completed == [2, 3, 1] and provider.calls == 1


@pytest.mark.asyncio
async def test_stop_name_and_continue(tmp_path, monkeypatch):
    stall = Stall()
    hold = stall.release = HoldCancellation()
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [calls(READ)], [stall], [chunk("done")]
    )
    role(folder, KEPT)
    try:
        key = await kept_call(request)
        await asyncio.wait_for(stall.entered.wait(), 5)
        await kept_call(request, "second", key=key)
        waiting = asyncio.create_task(result_of(request, 2))
        reply = await request("stop", name="a")
        assert reply.get("cancelled") == [2] and reply.get("stopping") == [1]
        await asyncio.wait_for(hold.stopping.wait(), 5)
        assert (await waiting)["status"] == "cancelled"
        assert (await request("read_result", run_id=1))["status"] == "working"
    finally:
        hold.finish.set()
        hold.set()
    assert (await result_of(request))["status"] == "cancelled"
    await kept_call(request, "third", key=key)
    await collect(request, 3, "done")
    assert users(provider.requests[-1]) == ["first", "third"]
    assert tool_results(provider, 2)
    check_pairs(provider.requests[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True])
async def test_stop_one_visible_run(tmp_path, monkeypatch, reset):
    first, second = Stall(), Stall()
    folder, registry, _, request = session(
        tmp_path, monkeypatch, [first], [second, chunk("ok")], slots=2
    )
    role(folder, KEPT)
    try:
        await kept_call(request)
        await asyncio.wait_for(first.entered.wait(), 5)
        if reset:
            registry.new_generation()
        await kept_call(request, "other")
        await asyncio.wait_for(second.entered.wait(), 5)
        assert (await request("stop", run_id=1)).get("stopping") == [1]
        await asyncio.wait_for(registry._runs[1].done_event.wait(), 5)
        assert registry._runs[1].status == "cancelled"
        assert (await request("read_result", run_id=2))["status"] == "working"
    finally:
        first.release.set()
        second.release.set()
    await collect(request, 2, "ok")


@pytest.mark.asyncio
async def test_stop_target_validation(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder)
    idle = await request("stop", name="a", raw=True)
    assert not isinstance(idle, ToolError)
    await dispatch(request)
    await collect(request, 1, "ok")
    for reply in (json.loads(idle), await request("stop", run_id=1)):
        assert reply["cancelled"] == reply["stopping"] == []
        assert reply["message"]
    for args in (dict(name="ghost"), dict(run_id=999), {}, dict(name="a", run_id=1)):
        result = await request("stop", raw=True, **args)
        assert isinstance(result, ToolError) and result.category == "validation"


async def repaired_agent_call(registry, args):
    from tests.loops.turn_fakes import make_loop, tool_messages

    main = ScriptedProvider(
        [chunk(calls=[delta("cut", "agent", json.dumps(args)[:-1])])],
        [chunk("ack")],
    )
    loop = make_loop(main, registry=creation_tools(registry), tool_tags=frozenset({"agents"}))
    await loop.run()
    return tool_messages(loop)[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "destroy"])
async def test_repaired_agent_control(tmp_path, monkeypatch, action):
    stall = Stall()
    _, registry, _, request = session(tmp_path, monkeypatch, [stall])
    await create(registry, context="preserved")
    try:
        key = await kept_call(request)
        await asyncio.wait_for(stall.entered.wait(), 5)
        message = await repaired_agent_call(registry, dict(action=action, name="a"))
        assert "cut off" in message and "resend" in message.lower()
        assert (await request("read_result", run_id=1))["status"] == "working"
        assert (await request())["agents"][0]["contexts"][0]["id"] == key
        assert not isinstance(await request(action, name="a", raw=True), ToolError)
        assert (await result_of(request))["status"] == "cancelled"
    finally:
        stall.release.set()


@pytest.mark.asyncio
async def test_repaired_agent_list(tmp_path, monkeypatch):
    folder, registry, _, _ = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder)
    message = await repaired_agent_call(registry, dict(action="list"))
    assert '"name": "a"' in message


async def held_tool(tmp_path, monkeypatch, parallel):
    import threading
    from types import ModuleType

    from tests.tools.plugin_fixtures import write_plugin

    stall, next_call = Stall(), Stall()
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [stall, calls(("hold_tool", {}))],
        [next_call, chunk("free result")], [chunk("follow-up")],
    )
    role(folder, KEPT)
    role(folder, name="b")
    plugin = write_plugin(folder.parent / "plugins", "hold", tags=("core",))
    definition = plugin / "hold_defs.py"
    definition.write_text(definition.read_text().replace(
        "parameters=", f"parallel_safe={parallel}, parameters="
    ))
    control = ModuleType("held_tool_control")
    control.entered = asyncio.Event()
    control.loop = asyncio.get_running_loop()
    control.release = threading.Event()
    control.written = threading.Event()
    monkeypatch.setitem(sys.modules, control.__name__, control)
    (plugin / "hold_impl.py").write_text(
        "import held_tool_control as control\n"
        "from ayder_cli.core.result import ToolSuccess\n\n"
        "def run():\n"
        "    control.loop.call_soon_threadsafe(control.entered.set)\n"
        "    if not control.release.wait(15):\n"
        "        raise TimeoutError('test never released worker')\n"
        "    control.marker.write_text('finished')\n"
        "    control.written.set()\n"
        "    return ToolSuccess('late answer')\n"
    )
    handed_off = False
    try:
        key = await kept_call(request)
        await asyncio.wait_for(stall.entered.wait(), 5)
        control.marker = tmp_path / "scratch" / key / "marker"
        stall.release.set()
        await asyncio.wait_for(control.entered.wait(), 5)
        assert (await request("stop", name="a"))["stopping"] == [1]
        assert (await result_of(request))["status"] == "cancelled"
        handed_off = True
        return key, control, next_call, provider, request, registry
    finally:
        stall.release.set()
        if not handed_off:
            control.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_stopped_tool_delays_reuse_only(
    tmp_path, monkeypatch, restore_tool_tables, parallel
):
    key, control, next_call, provider, request, _ = await held_tool(
        tmp_path, monkeypatch, parallel
    )
    try:
        await kept_call(request, "review", name="b", key=key)
        await request("call", name="b", task="free")
        await asyncio.wait_for(next_call.entered.wait(), 5)
        assert users(provider.requests[-1]) == ["free"]
        assert (await request("read_result", run_id=2))["status"] == "queued"
    finally:
        control.release.set()
        next_call.release.set()
    await collect(request, 3, "free result")
    await collect(request, 2, "follow-up")
    assert control.marker.read_text() == "finished"
    turns = users(provider.requests[-1])
    assert turns[:-1] == ["first"]
    assert_switch(turns[-1], "review", "a", "b")
    assert len(tool_results(provider, 2)) == 1
    assert "late answer" not in tool_results(provider, 2)[0]
    check_pairs(provider.requests[-1])


async def destroy(request, name="a", **options):
    reply = await request("destroy", name=name, raw=True, **options)
    assert not isinstance(reply, ToolError), reply
    return json.loads(reply)


@pytest.mark.asyncio
async def test_destroy_shared_then_last(tmp_path, monkeypatch):
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    await create(registry, context="preserved")
    role(folder, name="b")
    key = await kept_call(request)
    await collect(request, 1, "ok")
    scratch = tmp_path / "scratch" / key
    marker = scratch / "keep"
    marker.write_text("ok")
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 2, "ok")
    for invalid in ({"name": "a", "context_id": ""}, {"name": "a", "run_id": 1}, {}):
        error = await request("destroy", raw=True, **invalid)
        assert isinstance(error, ToolError) and error.category == "validation"
    assert (await destroy(request, context_id=key))["dropped"] == []
    a_row, b_row = (await request())["agents"]
    assert a_row["contexts"] == [] and b_row["contexts"][0]["other_agents"] == []
    assert marker.read_text() == "ok"
    await kept_call(request, "again", name="b", key=key)
    await collect(request, 3, "ok")
    assert (await destroy(request, "b"))["dropped"] == [key]
    assert not scratch.exists() and (folder / "b.md").read_text() == "Review."
    assert isinstance(await request("call", name="b", task="new", context_id=key), ToolError)
    assert (await destroy(request))["message"]
    assert [row["name"] for row in (await request())["agents"]] == ["b"]
    assert (await result_of(request))["status"] == "done"


@pytest.mark.asyncio
async def test_destroy_stops_only_its_scope(tmp_path, monkeypatch):
    stalls = [Stall() for _ in range(3)]
    _, registry, _, request = session(
        tmp_path, monkeypatch, *([s] for s in stalls), slots=3
    )
    await create(registry, context="preserved")
    try:
        first = await kept_call(request)
        await asyncio.wait_for(stalls[0].entered.wait(), 5)
        second = await kept_call(request, "other")
        await asyncio.wait_for(stalls[1].entered.wait(), 5)
        await dispatch(request, 3, context="temp")
        await asyncio.wait_for(stalls[2].entered.wait(), 5)
        assert (await destroy(request, context_id=first))["dropped"] == [first]
        assert (await result_of(request))["status"] == "cancelled"
        assert [r["status"] for r in registry.snapshot()[:2]] == ["working", "working"]
        assert (await destroy(request))["dropped"] == [second]
        assert all(r["status"] == "cancelled" for r in registry.snapshot())
        assert not (await request())["agents"]
    finally:
        for stall in stalls:
            stall.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
async def test_destroy_hidden_session(tmp_path, monkeypatch, scoped):
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    await create(registry, context="preserved")
    key = await kept_call(request)
    await collect(request, 1, "ok")
    role(folder)
    await destroy(request, **({"context_id": key} if scoped else {}))
    assert (folder / "a.md").read_text() == "Review."
    (folder / "a.md").unlink()
    rows = (await request())["agents"]
    assert [row["source"] for row in rows] == (["session"] if scoped else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_destroy_excludes_new_work(tmp_path, monkeypatch, shared, scoped):
    stall = Stall()
    hold = stall.release = HoldCancellation()
    folder, registry, _, request = session(
        tmp_path, monkeypatch, [stall], [chunk("ok")], slots=2
    )
    await create(registry, context="preserved")
    role(folder, name="b")
    key = await kept_call(request)
    await asyncio.wait_for(stall.entered.wait(), 5)
    if shared:
        await kept_call(request, "join", name="b", key=key)
    draining = asyncio.create_task(destroy(request, context_id=key if scoped else None))
    stopping = asyncio.create_task(hold.stopping.wait())

    def refused(reply):
        assert isinstance(reply, ToolError) and "destroy" in reply.lower()

    try:
        await asyncio.wait([draining, stopping], return_when=asyncio.FIRST_COMPLETED)
        if draining.done():
            await draining
            pytest.fail("destroy returned before cancellation cleanup")
        assert (tmp_path / "scratch" / key).is_dir()
        assert (await request())["agents"][0]["contexts"][0]["id"] == key
        refused(await request("call", name="a", task="again", context_id=key))
        refused(await request("destroy", name="a", raw=True))
        refused(await create(registry, replace=True))
        independent = await request("call", name="a", task="separate")
        if scoped:
            assert not isinstance(independent, ToolError)
        else:
            refused(independent)
        other = await request("call", name="b", task="again", context_id=key)
        if shared:
            assert not isinstance(other, ToolError)
        else:
            refused(other)
    finally:
        stopping.cancel()
        hold.finish.set()
        hold.set()
    reply = await draining
    assert reply["dropped"] == ([] if shared else [key])
    for row in registry.snapshot():
        if row["run_id"] != 1:
            await collect(request, row["run_id"], "ok")
    assert (tmp_path / "scratch" / key).exists() is shared


@pytest.mark.asyncio
async def test_destroy_waits_for_started_tool(tmp_path, monkeypatch, restore_tool_tables):
    key, control, _, _, request, registry = await held_tool(tmp_path, monkeypatch, False)
    entered = asyncio.Event()

    async def remove():
        entered.set()
        return await registry.destroy("a")

    try:
        draining = asyncio.create_task(remove())
        await entered.wait()
        assert not draining.done()
        reply = await request("call", name="b", task="join", context_id=key)
        assert isinstance(reply, ToolError) and "destroy" in reply.lower()
        assert control.marker.parent.is_dir()
    finally:
        control.release.set()
    assert (await draining)["dropped"] == [key]
    assert control.written.is_set() and not control.marker.parent.exists()


@pytest.mark.asyncio
async def test_destroy_ignores_swapped_link(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    key = await kept_call(request)
    await collect(request, 1, "ok")
    scratch = tmp_path / "scratch" / key
    scratch.rename(tmp_path / "original")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("safe")
    scratch.symlink_to(outside)
    assert (await destroy(request))["dropped"] == [key]
    assert (outside / "keep").read_text() == "safe"


@pytest.mark.asyncio
@pytest.mark.parametrize("share", [False, True])
async def test_missing_owner_reserves_name(tmp_path, monkeypatch, share):
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    key = await kept_call(request)
    await collect(request, 1, "ok")
    path = folder / "a.md"
    path.unlink()
    rows = (await request())["agents"]
    assert rows and rows[0].get("problem") == "file missing"
    assert rows[0]["source"] is None and rows[0]["contexts"][0]["id"] == key
    result = await request("call", name="a", task="again", context_id=key)
    assert isinstance(result, ToolError) and "file missing" in result
    for save in (True, False):
        for replace in (True, False):
            error = await create(registry, save=save, replace=replace)
            assert isinstance(error, ToolError) and "file missing" in error
            assert not path.exists()
    if share:
        role(folder, name="b")
        await kept_call(request, "review", name="b", key=key)
        await collect(request, 2, "ok")
    assert (await destroy(request))["dropped"] == ([] if share else [key])
    assert not isinstance(await create(registry), ToolError)
    assert (await request())["agents"][0]["contexts"] == []


@pytest.mark.asyncio
async def test_reappearing_owner(tmp_path, monkeypatch):
    folder, _, provider, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    key = await kept_call(request)
    await collect(request, 1, "ok")
    path = folder / "a.md"
    path.unlink()
    rows = (await request())["agents"]
    assert rows and rows[0].get("problem") == "file missing"
    path.write_text("RESTORED")
    await kept_call(request, "again", key=key)
    await collect(request, 2, "ok")
    assert "RESTORED" in provider.requests[-1][0]["content"]
    assert users(provider.requests[-1]) == ["first", "again"]


def assert_switch(content, task, previous, current):
    line, _, rest = content.partition("\n")
    assert rest == task
    for name in (previous, current):
        assert re.search(rf"\b{name}\b", line)


@pytest.mark.asyncio
async def test_turn_author_changes_at_append(tmp_path, monkeypatch):
    replies = ["one", "two", "three", "four"]
    folder, _, provider, request = session(
        tmp_path, monkeypatch, *([chunk(reply)] for reply in replies)
    )
    role(folder, KEPT, "advisor")
    role(folder, name="checker")
    key = None
    history = []
    for n, name in enumerate(["advisor", "checker", "checker", "advisor"], 1):
        task = f"task {n}"
        key = await kept_call(request, task, name=name, key=key)
        await collect(request, n, replies[n - 1])
        turns = users(provider.requests[-1])
        assert turns[:-1] == history
        if n in (2, 4):
            assert_switch(turns[-1], task, "advisor", "checker")
        else:
            assert turns[-1] == task
        history = turns


@pytest.mark.asyncio
async def test_stopped_author_before_and_after_append(tmp_path, monkeypatch):
    first, third = Stall(), Stall()
    folder, _, provider, request = session(
        tmp_path, monkeypatch, [first, chunk("ok")], [chunk("ok")], [third], [chunk("ok")]
    )
    role(folder, KEPT, "advisor")
    role(folder, name="checker")
    try:
        key = await kept_call(request, name="advisor")
        await first.entered.wait()
        await kept_call(request, "queued", name="checker", key=key)
        assert (await request("stop", run_id=2))["cancelled"] == [2]
        first.release.set()
        await collect(request, 1, "ok")
        await kept_call(request, "again", name="advisor", key=key)
        await collect(request, 3, "ok")
        assert users(provider.requests[-1]) == ["first", "again"]
        await kept_call(request, "started", name="checker", key=key)
        await third.entered.wait()
        await request("stop", run_id=4)
        assert (await result_of(request, 4))["status"] == "cancelled"
        await destroy(request, "checker", context_id=key)
        await kept_call(request, "final", name="advisor", key=key)
        await collect(request, 5, "ok")
        assert_switch(users(provider.requests[-1])[-1], "final", "checker", "advisor")
    finally:
        first.release.set()
        third.release.set()


@pytest.mark.asyncio
async def test_destroy_reports_mixed_releases(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [chunk("ok")])
    role(folder, KEPT)
    role(folder, name="b")
    role(folder, name="c")
    private = await kept_call(request)
    await collect(request, 1, "ok")
    shared = await kept_call(request)
    await collect(request, 2, "ok")
    for n, name in enumerate(("c", "b"), 3):
        await kept_call(request, "review", name=name, key=shared)
        await collect(request, n, "ok")

    reply = await destroy(request)
    assert reply["dropped"] == [private]
    assert reply.get("shared") == [{"id": shared, "agents": ["b", "c"]}]
    reply = await destroy(request, "b", context_id=shared)
    assert reply["dropped"] == []
    assert reply.get("shared") == [{"id": shared, "agents": ["c"]}]
    reply = await destroy(request, "c")
    assert reply["dropped"] == [shared] and not reply.get("shared")


@pytest.mark.asyncio
async def test_list_tools_default(tmp_path, monkeypatch):
    folder, registry, _, request = session(tmp_path, monkeypatch, [])
    folder.mkdir(parents=True)
    (folder / "b.md").write_text("plain")
    await create(registry)
    assert [(r["name"], r["tools"]) for r in (await request())["agents"]] == [
        ("a", "all"), ("b", "all")
    ]


@pytest.mark.asyncio
async def test_list_tools_explicit_and_broken(tmp_path, monkeypatch):
    folder, _, _, request = session(tmp_path, monkeypatch, [])
    folder.mkdir(parents=True)
    (folder / "a.md").write_text("---\ntools=[]\n---")
    (folder / "b.md").write_text('---\ntools=["read_*"]\ndeny_tools=["read_x"]\n---')
    (folder / "c.md").write_text("---\n")
    rows = (await request())["agents"]
    assert [(r["tools"], r["deny_tools"]) for r in rows] == [
        ([], None), (["read_*"], ["read_x"]), (None, None)
    ]
    assert rows[-1].get("problem")


@pytest.mark.asyncio
async def test_user_across_projects(tmp_path, monkeypatch):
    profiles = []
    _, _, provider, request = session(
        tmp_path,
        monkeypatch,
        [calls(write("denied"))],
        [chunk("done")],
        profiles=profiles,
        grants={"r"},
    )
    home = tmp_path / "home/.ayder/agents"
    role(home, 'provider="remote"')
    other = tmp_path / "other"
    other.mkdir()
    from ayder_cli.core.context import ProjectContext

    for rows in (
        (await request())["agents"],
        AgentCatalog(ProjectContext(str(other))).scan().rows(),
    ):
        assert [(r["source"], r["model"], r["tools"]) for r in rows] == [
            ("user", "R", "all")
        ]
    await dispatch(request)
    assert (await result_of(request))["permission_denied"] == ["file_editor (w)"]
    assert profiles == ["remote"] and "Review." in provider.requests[0][0]["content"]
    assert not (tmp_path / "project/denied").exists()
    (home / "a.md").unlink()
    assert isinstance(await request("call", name="a", task="again"), ToolError)


@pytest.mark.asyncio
async def test_layer_claims(tmp_path, monkeypatch):
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, *[[chunk("done")] for _ in range(6)]
    )
    await create(registry)
    home = tmp_path / "home/.ayder/agents"
    user = home / "a.md"
    local = folder / "a.md"

    async def check(source, marker=None, name="a"):
        rows = [r for r in (await request())["agents"] if r["name"] == name]
        assert [r["source"] for r in rows] == [source]
        if not marker:
            assert rows[0].get("problem")
            assert (
                await request("call", name=name, task="inspect") == rows[0]["problem"]
            )
            return
        n = provider.calls + 1
        await dispatch(request, n, name)
        await collect(request, n, "done")
        assert marker in provider.requests[-1][0]["content"]

    await check("session", "ROLE_A")
    home.mkdir(parents=True)
    user.write_text("USER_BODY")
    await check("user", "USER_BODY")
    role(folder, name="b")
    local.write_text("PROJECT_BODY")
    await check("project", "PROJECT_BODY")
    local.write_text("---\n")
    await check("project")
    local.unlink()
    await check("user", "USER_BODY")
    user.write_text("---\n")
    await check("user")
    await check("project", "Review.", "b")
    user.unlink()
    await check("session", "ROLE_A")


@pytest.mark.asyncio
async def test_folder_failure_combinations(tmp_path, monkeypatch):
    folder, registry, _, request = session(
        tmp_path, monkeypatch, [chunk("done")], [chunk("done")]
    )
    home = tmp_path / "home/.ayder/agents"
    role(home)
    folder.parent.mkdir(exist_ok=True)
    folder.touch()
    listing = await request()
    assert not listing["agents"] and listing.get("problem")
    assert await request("call", name="a", task="go") == listing["problem"]
    assert await create(registry, name="other") == listing["problem"]
    home.rename(home.with_name("held"))
    home.touch()
    assert (await request())["problem"].count(".ayder/agents") == 2
    folder.unlink()
    role(folder, name="b")
    assert not isinstance(await create(registry), ToolError)
    assert not isinstance(await create(registry, replace=True), ToolError)
    listing = await request()
    assert listing.get("problem", "").count(".ayder/agents") == 1
    assert [r["source"] for r in listing["agents"]] == ["session", "project"]
    for n, name in enumerate(("a", "b"), 1):
        await dispatch(request, n, name)
        await collect(request, n, "done")
        if n == 2:
            home.unlink()
            home.symlink_to(tmp_path)
        assert not isinstance(
            await create(registry, name="saved" + name, save=True), ToolError
        )
        assert (folder / f"saved{name}.md").is_file()
    home.unlink()
    home.with_name("held").rename(home)
    listing = await request()
    assert not listing.get("problem") and listing["agents"][0]["source"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["review", "---\n"])
async def test_create_checks_user_files(tmp_path, monkeypatch, body):
    folder, registry, _, _ = session(tmp_path, monkeypatch, [])
    home = tmp_path / "home/.ayder/agents"
    home.mkdir(parents=True)
    (home / "a.md").write_text(body)
    for save in (True, False):
        for replace in (True, False):
            error = await create(registry, replace=replace, save=save)
            assert isinstance(error, ToolError) and "user" in error and "a.md" in error
    assert not isinstance(await create(registry, name="b", save=True), ToolError)
    assert (folder / "b.md").is_file()
    assert {p.name: p.read_bytes() for p in home.iterdir()} == {"a.md": body.encode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [True, False])
async def test_shared_folder_creation(tmp_path, monkeypatch, alias):
    folder, registry, _, request = session(tmp_path, monkeypatch, [])
    if alias:
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".ayder").mkdir(exist_ok=True)
        (tmp_path / ".ayder/agents").symlink_to(folder)
    else:
        monkeypatch.setenv("HOME", str(tmp_path / "project"))
    error = await create(registry, save=True)
    assert isinstance(error, ToolError) and "user" in error and "import" in error
    assert not folder.exists()
    role(folder, name="b")
    await create(registry)
    assert [r["source"] for r in (await request())["agents"]] == ["session", "project"]


class SecondTrip:
    """Forward registry calls, holding the worker before its second loop trip."""

    def __init__(self, registry):
        import threading

        self.registry = registry
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.trips = 0

    def __getattr__(self, name):
        return getattr(self.registry, name)

    def _on_loop(self, fn):
        self.trips += 1
        if self.trips == 2:
            self.loop.call_soon_threadsafe(self.entered.set)
            self.release.wait()
        return self.registry._on_loop(fn)


@pytest.mark.asyncio
async def test_user_queued_then_shadowed(tmp_path, monkeypatch):
    stall = Stall()
    folder, registry, provider, request = session(
        tmp_path, monkeypatch, [stall, chunk("done")], [chunk("done")], [chunk("done")]
    )
    home = tmp_path / "home/.ayder/agents"
    role(home, 'tools=["unmatched_xyz"]')
    assert [r["source"] for r in (await request())["agents"]] == ["user"]
    role(folder, name="b")
    gate = SecondTrip(registry)
    try:
        await dispatch(request, name="b")
        await stall.entered.wait()
        pending = asyncio.create_task(
            asyncio.to_thread(
                create_agent_handler(gate), action="call", name="a", task="inspect"
            )
        )
        await gate.entered.wait()
        (folder / "a.md").write_text("PROJECT_ROLE")
        gate.release.set()
        assert "unmatched_xyz" in await pending
    finally:
        gate.release.set()
        stall.release.set()
    await collect(request, 2, "done")
    assert "Review." in provider.requests[1][0]["content"]
    await dispatch(request, 3)
    await collect(request, 3, "done")
    assert "PROJECT_ROLE" in provider.requests[2][0]["content"]


@pytest.mark.asyncio
async def test_create_task_rescans_user(tmp_path, monkeypatch):
    _, registry, provider, request = session(tmp_path, monkeypatch, [chunk("done")])
    gate = SecondTrip(registry)
    pending = asyncio.create_task(create(gate, task="inspect"))
    try:
        await gate.entered.wait()
        role(tmp_path / "home/.ayder/agents")
    finally:
        gate.release.set()
    assert "run #1" in await pending
    await collect(request, 1, "done")
    assert "Review." in provider.requests[0][0]["content"]


@pytest.mark.asyncio
async def test_user_file_during_destroy(tmp_path, monkeypatch):
    stall = Stall()
    hold = stall.release = HoldCancellation()
    _, registry, _, request = session(tmp_path, monkeypatch, [stall])
    home = tmp_path / "home/.ayder/agents"
    role(home, name="b")
    assert not isinstance(await request("stop", name="b", raw=True), ToolError)
    await create(registry, context="preserved")
    await kept_call(request)
    await stall.entered.wait()
    draining = asyncio.create_task(destroy(request))
    try:
        await hold.stopping.wait()
        role(home)
    finally:
        hold.finish.set()
        hold.set()
    assert (await draining)["dropped"]
    assert not registry.catalog.session_definitions()
    assert (home / "a.md").read_text() == "Review."
    assert [r["source"] for r in (await request())["agents"]] == ["user", "user"]
