"""Agent runs report honest outcomes (tier 1, plan B1-B5).

Dispatch -> wait -> collect must never report a false state: tool-level
failures and failed runs come back as ToolError, a cancelled parent task
settles its run, a wait cannot block past its own timeout, and an agent
can carry a description of its own.

Kind: red tests through the real AgentRegistry and the real handler; the
AgentRunner is faked at its interface, as in test_registry.py.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.agents.test_catalog import agent_files
from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.run import AgentRun
from ayder_cli.agents.runner import AgentRunOutcome
from ayder_cli.agents.tool import create_agent_handler
from ayder_cli.core.config import Config
from ayder_cli.core.result import ToolError


def _registry(tmp_path, text="You review code."):
    files = agent_files(tmp_path, reviewer=text)
    return AgentRegistry(
        catalog=files,
        parent_config=Config(model="parent-model"),
        project_ctx=files.ctx,
        process_manager=MagicMock(),
        permissions={"r"},
        agent_timeout=300,
    )


async def _call(handler, **kwargs):
    """The tool pipeline runs handlers in a worker thread; so do the tests."""
    return await asyncio.to_thread(handler, **kwargs)


class TestToolLevelFailuresAreToolErrors:
    """B1: every failure handle_agent returns is a ToolError; the text is unchanged."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"action": "call", "task": "x"},                      # no name
            {"action": "call", "name": "ghost", "task": "x"},     # unknown agent
            {"action": "call", "name": "reviewer", "task": "  "},  # empty task
            {"action": "read_result"},                            # no run_id
            {"action": "read_result", "run_id": 99},              # no such run
            {"action": "bogus"},                                  # unknown action
        ],
        ids=["no-name", "unknown-agent", "empty-task", "no-run-id", "no-such-run", "bad-action"],
    )
    @pytest.mark.anyio
    async def test_validation_failures(self, tmp_path, kwargs):
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        result = await _call(create_agent_handler(registry), **kwargs)
        assert isinstance(result, ToolError), result
        assert result.category == "validation"

    @pytest.mark.anyio
    async def test_unknown_task_id_is_a_validation_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ayder_cli.agents.registry.read_task", lambda ctx, ident: None)
        monkeypatch.setattr("ayder_cli.agents.registry.list_task_ids", lambda ctx: [])
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        result = await _call(
            create_agent_handler(registry), action="call", name="reviewer", task="x", task_id="7"
        )
        assert isinstance(result, ToolError), result
        assert result.category == "validation"

    @pytest.mark.anyio
    async def test_failed_in_this_cycle_is_an_execution_error(self, tmp_path):
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        registry._settled["reviewer"] = "error"
        result = await _call(
            create_agent_handler(registry), action="call", name="reviewer", task="x"
        )
        assert isinstance(result, ToolError), result
        assert result.category == "execution"
        assert "failed in this cycle" in result

    @pytest.mark.anyio
    async def test_a_successful_dispatch_is_not_an_error(self, tmp_path):
        """Preservation: the dispatch text is unchanged and not an error."""
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
            MockRunner.return_value.agent_name = "reviewer"
            MockRunner.return_value.run = AsyncMock(
                return_value=AgentRunOutcome("done", "ok", None, None)
            )
            result = await _call(
                create_agent_handler(registry), action="call", name="reviewer", task="x"
            )
            await registry._runs[1].done_event.wait()
        assert not isinstance(result, ToolError)
        assert result.startswith("Dispatched 'reviewer' as run #1")


class TestCollectingAFailedRun:
    """B2: read_result of an error/timeout/cancelled run is a ToolError with the same JSON."""

    @pytest.mark.anyio
    async def test_an_errored_run_is_collected_as_a_tool_error(self, tmp_path):
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        handler = create_agent_handler(registry)
        with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
            MockRunner.return_value.agent_name = "reviewer"
            MockRunner.return_value.run = AsyncMock(
                return_value=AgentRunOutcome("error", "it broke", "provider down", None)
            )
            await _call(handler, action="call", name="reviewer", task="x")
            result = await _call(handler, action="read_result", run_id=1, wait=True, timeout_s=5)
        assert isinstance(result, ToolError), result
        assert result.category == "execution"
        payload = json.loads(result)
        assert payload["status"] == "error"
        assert payload["error"] == "provider down"

    @pytest.mark.anyio
    async def test_a_done_run_is_collected_as_a_result(self, tmp_path):
        """Preservation: a done run's payload is not an error."""
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        handler = create_agent_handler(registry)
        with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
            MockRunner.return_value.agent_name = "reviewer"
            MockRunner.return_value.run = AsyncMock(
                return_value=AgentRunOutcome("done", "all good", None, None)
            )
            await _call(handler, action="call", name="reviewer", task="x")
            result = await _call(handler, action="read_result", run_id=1, wait=True, timeout_s=5)
        assert not isinstance(result, ToolError)
        assert json.loads(result)["result"] == "all good"

    @pytest.mark.anyio
    async def test_a_pending_run_is_reported_as_pending(self, tmp_path):
        """Preservation: a run still working returns its status dict, not an error."""
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        handler = create_agent_handler(registry)
        release = asyncio.Event()

        async def slow(task):
            await release.wait()
            return AgentRunOutcome("done", "late", None, None)

        with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
            MockRunner.return_value.agent_name = "reviewer"
            MockRunner.return_value.run = slow
            await _call(handler, action="call", name="reviewer", task="x")
            result = await _call(handler, action="read_result", run_id=1)
            release.set()
            await registry._runs[1].done_event.wait()
        assert not isinstance(result, ToolError)
        assert json.loads(result)["status"] in ("queued", "working")


class TestParentCancelSettlesTheRun:
    """B3: a cancelled _run_and_queue task settles the run as cancelled."""

    @pytest.mark.anyio
    async def test_cancelling_the_run_task_writes_a_terminal_status(self, tmp_path):
        registry = _registry(tmp_path)
        registry.set_loop(asyncio.get_running_loop())
        started = asyncio.Event()

        async def forever(task):
            started.set()
            await asyncio.Event().wait()

        with patch("ayder_cli.agents.registry.AgentRunner") as MockRunner:
            MockRunner.return_value.agent_name = "reviewer"
            MockRunner.return_value.run = forever
            run_id = registry.create_run("reviewer", "x")
            await started.wait()
            (run_task,) = [
                t for t in asyncio.all_tasks()
                if t.get_coro().__qualname__ == "AgentRegistry._run_and_queue"
            ]
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task

        run = registry._runs[run_id]
        assert run.done_event.is_set()
        assert registry.read_result(run_id)["status"] == "cancelled"
        assert registry.get_status("reviewer") == "cancelled"


class TestReadResultWaitHasItsOwnTimeout:
    """B4: read_result with wait returns an error when the loop never answers."""

    @pytest.mark.timeout(15)
    def test_a_loop_that_never_answers_gives_a_tool_error(self, tmp_path):
        registry = _registry(tmp_path)
        idle_loop = asyncio.new_event_loop()  # set, but never run
        try:
            registry.set_loop(idle_loop)
            registry._runs[1] = AgentRun(
                run_id=1, generation=0, agent_name="reviewer",
                started_at=0.0, status="queued",
            )
            result = create_agent_handler(registry)(
                action="read_result", run_id=1, wait=True, timeout_s=1
            )
            assert isinstance(result, ToolError), result
            assert result.category == "execution"
            assert "did not answer" in result
        finally:
            # Let the cancelled hand-off settle so its coroutine is closed, not leaked.
            idle_loop.run_until_complete(asyncio.sleep(0))
            idle_loop.close()


def test_a_configured_description_is_listed(tmp_path):
    registry = _registry(tmp_path, '---\ndescription="Reviews diffs"\n---')
    assert [a["description"] for a in registry.list_agents()] == ["Reviews diffs"]


def test_no_prompt_preview_in_list(tmp_path, monkeypatch):
    from tests.cli_harness import make_cli_env
    from tests.loops.turn_fakes import ScriptedProvider, chunk, delta
    from tests.test_cli_agent import turn

    env = make_cli_env(tmp_path)
    folder = env.work / ".ayder/agents"
    folder.mkdir(parents=True)
    body = "A" * 250
    (folder / "reviewer.md").write_text(body)
    with env.cfg.open("a") as f:
        f.write(f'\n[agents.reviewer]\nsystem_prompt="{body}"\n')
    call = delta("one", "agent", '{"action":"list"}')
    provider = ScriptedProvider([chunk(calls=[call])], [chunk("done")])
    assert turn(env, monkeypatch, provider, "--agent", "list") == 0
    output = [m["content"] for m in provider.requests[-1] if m["role"] == "tool"]
    assert "(no description)" in str(output) and body[:200] not in str(output)
