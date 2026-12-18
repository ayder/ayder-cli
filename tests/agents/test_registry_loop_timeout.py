"""Every agent-registry read has a timeout (tier 2, item 5).

The agent tool reads registry state through AgentRegistry._on_loop, which
waited on the event loop with no timeout, so a busy or closing loop blocked
the tool call for good. It now gives up after the transport margin and the
tool returns an execution error; for `call` the text warns that the dispatch
may have gone through.

Kind: red tests through the real handler and a real registry whose loop is
set but never runs.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.runner import AgentRunOutcome
from ayder_cli.agents.tool import create_agent_handler
from ayder_cli.core.config import Config
from ayder_cli.core.result import ToolError
from tests.agents.test_catalog import agent_files


@pytest.fixture
def stalled_handler(tmp_path):
    files = agent_files(tmp_path, reviewer="x")
    registry = AgentRegistry(
        catalog=files,
        parent_config=Config(),
        project_ctx=files.ctx,
        process_manager=MagicMock(),
        permissions={"r"},
    )
    idle_loop = asyncio.new_event_loop()  # set, but never run
    registry.set_loop(idle_loop)
    try:
        yield create_agent_handler(registry)
    finally:
        # Draining a timed-out call can still dispatch it. Finish it locally
        # before closing the loop, without starting a provider in teardown.
        with patch("ayder_cli.agents.registry.AgentRunner") as runner:
            runner.return_value.run = AsyncMock(
                return_value=AgentRunOutcome("done", "ok", None, None)
            )
            idle_loop.run_until_complete(asyncio.sleep(0))
            pending = asyncio.all_tasks(idle_loop)
            if pending:
                idle_loop.run_until_complete(asyncio.wait(pending))
        idle_loop.close()


@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    "kwargs",
    [{"action": "list"}, {"action": "status"}, {"action": "read_result", "run_id": 1}],
    ids=["list", "status", "read_result"],
)
def test_a_read_from_a_stalled_loop_is_an_error(stalled_handler, kwargs):
    result = stalled_handler(**kwargs)
    assert isinstance(result, ToolError), result
    assert result.category == "execution"
    assert "did not answer" in result and result.rstrip().endswith("Retry.")


@pytest.mark.timeout(20)
def test_a_call_to_a_stalled_loop_warns_against_dispatching_twice(stalled_handler):
    result = stalled_handler(action="call", name="reviewer", task="review x")
    assert isinstance(result, ToolError), result
    assert result.category == "execution"
    assert "dispatch may have gone through" in result
    assert 'agent(action="status")' in result
