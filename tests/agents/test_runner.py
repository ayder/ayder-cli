"""Tests for AgentRunner — wraps one ChatLoop execution per agent dispatch."""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.runner import AgentRunner, AgentRunOutcome
from ayder_cli.loops.chat_loop import TurnOutcome
from tests.conversations import conversation

# Longer than the 200-character slice the pre-redaction call logged, so a
# regression that reinstates `[:200]` still leaks the head and fails.
SYSTEM_ERROR_SENTINEL = (
    "Error: stream failed - upstream said token=hunter2 " + "P" * 200
)


class TestAgentRunner:
    def _make_runner(self, **overrides):
        agent_cfg = AgentDefinition(name="test-agent", system_prompt="You are a test.")
        parent_cfg = MagicMock()
        parent_cfg.model_copy.return_value = parent_cfg
        parent_cfg.model = "test-model"
        parent_cfg.max_output_tokens = 2048
        parent_cfg.stop_sequences = []
        parent_cfg.tool_tags = ["core"]
        parent_cfg.provider = "openai"

        defaults = dict(
            agent_config=agent_cfg,
            parent_config=parent_cfg,
            project_ctx=MagicMock(),
            process_manager=MagicMock(),
            permissions={"r", "w"},
            timeout=10,
        )
        defaults.update(overrides)
        return AgentRunner(**defaults)

    def test_init(self):
        runner = self._make_runner()
        assert runner.agent_name == "test-agent"
        assert runner.status == "idle"

    def test_cancel(self):
        runner = self._make_runner()
        assert runner.cancel() is True
        assert runner.status == "cancelled"

    @pytest.mark.anyio
    async def test_run_passes_configured_agent_identity_prompt_to_chat_loop(self):
        """AgentRunner sends the configured agent name in the ChatLoop system prompt."""
        agent_cfg = AgentDefinition(
            name="file_lister",
            system_prompt="You are a filesystem specialist.",
        )
        runner = self._make_runner(agent_config=agent_cfg)

        mock_rt = MagicMock()
        mock_rt.config = runner._parent_config
        mock_rt.llm_provider = MagicMock()
        mock_rt.tool_registry = MagicMock()
        mock_rt.system_prompt = (
            "You are the specialized agent named 'file_lister'.\n"
            "When asked for your agent name, report this configured name exactly.\n\n"
            "You are a filesystem specialist."
        )
        mock_rt.conversation = conversation([{"role": "system", "content": mock_rt.system_prompt}])

        with patch("ayder_cli.agents.runner.create_agent_runtime", return_value=mock_rt), \
             patch("ayder_cli.agents.runner.ChatLoop") as MockLoop:
            mock_loop = MockLoop.return_value
            mock_loop.run = AsyncMock()

            result = await runner.run("What is your configured agent name?")

        messages = MockLoop.call_args.kwargs["conversation"].snapshot.messages()
        assert messages[0] == {"role": "system", "content": mock_rt.system_prompt}
        assert "specialized agent named 'file_lister'" in messages[0]["content"]
        assert messages[1] == {"role": "user", "content": "What is your configured agent name?"}
        # The mocked loop produced no assistant message, so the deliverable is
        # vacuous -> run() settles 'error' (F1b) rather than a hollow "done".
        assert isinstance(result, AgentRunOutcome)
        assert result.status == "error"
        assert "deliverable" in (result.error or "").lower()

    @pytest.mark.anyio
    async def test_run_started_log_does_not_leak_task_content(self, loguru_caplog):
        """The `run started` INFO record must carry the task's length, never
        the task text itself. Regression for the agents/runner.py:120 leak
        found in security review: `task[:120]` truncates but still emits up
        to 120 raw characters of the task/prompt, and truncation is not
        redaction."""
        secret = "sk-proj-SENTINEL-DO-NOT-LOG-1234567890"
        task = f"please rotate this key: {secret}"
        runner = self._make_runner()

        mock_rt = MagicMock()
        mock_rt.config = runner._parent_config
        mock_rt.llm_provider = MagicMock()
        mock_rt.tool_registry = MagicMock()
        mock_rt.system_prompt = "test"
        mock_rt.conversation = conversation([{"role": "system", "content": mock_rt.system_prompt}])

        with patch("ayder_cli.agents.runner.create_agent_runtime", return_value=mock_rt), \
             patch("ayder_cli.agents.runner.ChatLoop") as MockLoop:
            mock_loop = MockLoop.return_value
            mock_loop.run = AsyncMock()
            await runner.run(task)

        # Point 1: prove the secret genuinely reached AgentRunner.run's input.
        messages = MockLoop.call_args.kwargs["conversation"].snapshot.messages()
        assert any(secret in m.get("content", "") for m in messages), (
            "test setup didn't actually exercise run() with the secret"
        )

        hits = [r for r in loguru_caplog.records if r["message"].startswith("run started:")]
        assert hits, "run started record never emitted"
        hit = hits[0]
        assert hit["level"].name == "INFO"
        assert hit["extra"]["channel"] == "agent"
        assert str(len(task)) in hit["message"], "expected the task length to be logged"
        assert secret not in hit["message"]
        assert secret not in loguru_caplog.text

    @pytest.mark.anyio
    async def test_run_timeout(self):
        """AgentRunner.run() produces error outcome when exceeding timeout."""
        runner = self._make_runner(timeout=0.01)  # 10ms timeout

        mock_rt = MagicMock()
        mock_rt.config = runner._parent_config
        mock_rt.llm_provider = MagicMock()
        mock_rt.tool_registry = MagicMock()
        mock_rt.system_prompt = "test"
        mock_rt.conversation = conversation([{"role": "system", "content": mock_rt.system_prompt}])

        async def slow_run(**kwargs):
            await asyncio.sleep(5)

        with patch("ayder_cli.agents.runner.create_agent_runtime", return_value=mock_rt), \
             patch("ayder_cli.agents.runner.ChatLoop") as MockLoop:
            mock_loop = MockLoop.return_value
            mock_loop.run = slow_run

            result = await runner.run("Do something")

        assert result.status == "error"
        assert "timeout" in result.error.lower()
        # The orchestrator must be told this was a timeout AND how to recover:
        # re-dispatch with a larger timeout, not a smaller scope (see real-run
        # misdiagnosis where the orchestrator shrank scope instead).
        assert "timeout_s" in result.error
        assert "more time" in result.error.lower()


def _fake_rt():
    rt = MagicMock()
    rt.system_prompt = "sys"
    rt.config = MagicMock(model="m", provider="p", max_context_tokens=None, max_output_tokens=1,
                          stop_sequences=[], tool_tags=None)
    rt.conversation = conversation([{"role": "system", "content": rt.system_prompt}])
    return rt


@pytest.mark.anyio
async def test_run_returns_final_message_not_transcript(tmp_path):
    from ayder_cli.core.context import ProjectContext
    cfg = AgentDefinition(name="reporter", system_prompt="Write a report.")
    runner = AgentRunner(
        agent_config=cfg, parent_config=MagicMock(), project_ctx=ProjectContext(str(tmp_path)),
        process_manager=MagicMock(), permissions=set(), timeout=5, run_id=42, generation=3,
    )

    def loop_ctor(**kwargs):
        owner = kwargs["conversation"]
        m = MagicMock()
        async def _run(*a, **k):
            owner.append({"role": "assistant", "content": "Let me check the files."})
            owner.append({"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]})
            owner.append({"role": "tool", "content": "file contents"})
            owner.append({"role": "assistant", "content": "# Final Report\nAll done."})
        m.run = _run
        return m

    import ayder_cli.agents.runner as rm
    with patch.object(rm, "create_agent_runtime", return_value=_fake_rt()), \
         patch.object(rm, "ChatLoop", side_effect=loop_ctor):
        out = await runner.run("Write the report")

    assert isinstance(out, AgentRunOutcome)
    assert out.status == "done"
    assert out.content == "# Final Report\nAll done."
    assert "Let me check the files." not in out.content
    assert out.note_path is not None
    assert (tmp_path / out.note_path).read_text(encoding="utf-8").count("# Final Report") == 1


@pytest.mark.anyio
async def test_run_reports_error_when_stream_fails_after_text(loguru_caplog):
    cfg = AgentDefinition(name="x", system_prompt="s")
    runner = AgentRunner(
        agent_config=cfg, parent_config=MagicMock(), project_ctx=MagicMock(),
        process_manager=MagicMock(), permissions=set(), timeout=5, run_id=1, generation=1,
    )

    def loop_ctor(**kwargs):
        cb = kwargs["callbacks"]
        owner = kwargs["conversation"]
        m = MagicMock()
        async def _run(*a, **k):
            owner.append({"role": "assistant", "content": "intermediate text"})
            cb.last_content = "intermediate text"          # cumulative, non-empty
            # Sentinel-bearing: the turn's failure message is arbitrary upstream
            # text (model/provider prose), so it must never reach a log message.
            m.outcome = TurnOutcome("failed", "llm", SYSTEM_ERROR_SENTINEL)  # late failure
        m.run = _run
        return m

    import ayder_cli.agents.runner as rm
    with patch.object(rm, "create_agent_runtime", return_value=_fake_rt()), \
         patch.object(rm, "ChatLoop", side_effect=loop_ctor):
        out = await runner.run("t")

    assert out.status == "error"               # NOT "done"
    assert out.error == SYSTEM_ERROR_SENTINEL

    # The outcome still carries the full error; the LOG must carry only its
    # size. Absence is asserted across the whole capture, not one record.
    assert SYSTEM_ERROR_SENTINEL not in loguru_caplog.text
    assert "hunter2" not in loguru_caplog.text
    hits = [r for r in loguru_caplog.records
            if r["message"].startswith("run failed (turn outcome):")]
    assert hits, "turn-outcome record never emitted"
    assert hits[0]["level"].name == "ERROR"
    # The UN-truncated length, not the 200-char slice the old call logged.
    assert len(SYSTEM_ERROR_SENTINEL) > 200
    assert f"error_chars={len(SYSTEM_ERROR_SENTINEL)}" in hits[0]["message"]


def test_persist_note_uses_notes_ctx_not_project_ctx(tmp_path):
    """When notes_ctx differs from project_ctx (worktree case), the note is
    written under notes_ctx (the parent), not the worktree project_ctx."""
    from ayder_cli.agents.runner import AgentRunner
    from ayder_cli.core.context import ProjectContext

    parent = tmp_path / "parent"
    worktree = tmp_path / "parent" / ".ayder" / "worktrees" / "x"
    parent.mkdir(parents=True)
    worktree.mkdir(parents=True)

    class _Cfg:
        name = "coder"
        system_prompt = "x"

    runner = AgentRunner(
        agent_config=_Cfg(), parent_config=_Cfg(),
        project_ctx=ProjectContext(str(worktree)),
        notes_ctx=ProjectContext(str(parent)),
        process_manager=None, permissions={"r"}, run_id=7, generation=0,
    )
    rel = runner._persist_note(task="do x", status="done", content="did x", error=None)
    assert rel is not None
    # Note exists under the PARENT notes dir, not the worktree's.
    parent_notes = parent / ".ayder" / "notes"
    assert parent_notes.is_dir() and any(parent_notes.iterdir())
    worktree_notes = worktree / ".ayder" / "notes"
    assert not worktree_notes.exists()


def test_final_message_skips_think_blocks():
    msgs = [
        {"role": "assistant", "content": "<think>reasoning</think>"},
        {"role": "assistant", "content": "Real answer."},
    ]
    assert AgentRunner._final_message(msgs) == "Real answer."


def test_final_message_returns_last_real_skipping_trailing_think():
    msgs = [
        {"role": "assistant", "content": "First answer."},
        {"role": "assistant", "content": "<think>re-thinking</think>"},
    ]
    assert AgentRunner._final_message(msgs) == "First answer."


def test_final_message_empty_when_no_real_assistant_text():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "content": "tool output"},
    ]
    assert AgentRunner._final_message(msgs) == ""


def test_is_vacuous_detects_empty_and_echo_only():
    # empty / whitespace
    assert AgentRunner._is_vacuous("") is True
    assert AgentRunner._is_vacuous("   \n\t ") is True
    # Only the task echoes are vacuous.
    assert AgentRunner._is_vacuous("task_id: none") is True
    assert AgentRunner._is_vacuous("task_id: TASK-1\nVERDICT: APPROVED") is False
    assert AgentRunner._is_vacuous("task_preview: x\ntask_id: none") is True
    # real deliverable -> not vacuous
    assert AgentRunner._is_vacuous("task_id: TASK-1\nLGTM, ships.\nVERDICT: APPROVED") is False
    assert AgentRunner._is_vacuous("# Plan\n1. do the thing") is False


@pytest.mark.anyio
async def test_run_flags_echo_only_deliverable_as_error(tmp_path):
    """F1b: an agent that only echoes the task_id (no real deliverable) must
    settle 'error', not 'done' with a placeholder."""
    from ayder_cli.core.context import ProjectContext
    cfg = AgentDefinition(name="coder", system_prompt="x")
    runner = AgentRunner(
        agent_config=cfg, parent_config=MagicMock(),
        project_ctx=ProjectContext(str(tmp_path)), process_manager=MagicMock(),
        permissions=set(), timeout=5, run_id=1, generation=0,
    )

    def loop_ctor(**kwargs):
        owner = kwargs["conversation"]
        m = MagicMock()
        async def _run(*a, **k):
            owner.append({"role": "assistant", "content": "task_id: none"})
        m.run = _run
        return m

    import ayder_cli.agents.runner as rm
    with patch.object(rm, "create_agent_runtime", return_value=_fake_rt()), \
         patch.object(rm, "ChatLoop", side_effect=loop_ctor):
        out = await runner.run("do it")

    assert out.status == "error"
    assert "deliverable" in (out.error or "").lower()


@pytest.mark.anyio
async def test_run_reports_an_empty_provider_response_as_the_agents_error(tmp_path):
    """Baseline regression, N1: an agent whose provider streams nothing hides the cause.

    The real ``ChatLoop`` runs under the runner, with a provider whose stream is empty. The loop
    reports the failure through ``on_system_message``, and the agent callbacks capture only a
    message that starts with ``Error``. Today that message does not, so the run settles ``error``
    with "Agent produced no deliverable (empty or echo-only response)." After: it settles
    ``error`` with the loop's own message.
    """
    from ayder_cli.core.context import ProjectContext
    from tests.loops.turn_fakes import RecordingRegistry, ScriptedProvider

    cfg = AgentDefinition(name="coder", system_prompt="x")
    runner = AgentRunner(
        agent_config=cfg, parent_config=MagicMock(),
        project_ctx=ProjectContext(str(tmp_path)), process_manager=MagicMock(),
        permissions=set(), timeout=5, run_id=1, generation=0,
    )
    provider = ScriptedProvider([])  # one reply: an empty stream
    rt = _fake_rt()
    rt.llm_provider = provider
    rt.tool_registry = RecordingRegistry()

    import ayder_cli.agents.runner as rm
    with patch.object(rm, "create_agent_runtime", return_value=rt):
        out = await runner.run("do it")

    assert provider.calls == 1
    assert out.status == "error"
    assert out.error == (
        "Error: LLM returned an empty response. "
        "Check model compatibility or try switching chat_protocol in config."
    )


@pytest.mark.anyio
async def test_run_times_out_when_the_stream_stalls_past_the_deadline(tmp_path):
    """Baseline regression, B2: the stream swallows the deadline's cancellation, so it never fires.

    The real ``ChatLoop`` runs under the runner with a provider whose stream stalls, and a short
    timeout. Today ``run()`` returns normally after the cancellation, so the run settles
    ``error`` with "Agent produced no deliverable (empty or echo-only response)." After: the
    deadline fires, and the runner settles ``timeout`` with its timeout text.
    """
    from ayder_cli.core.context import ProjectContext
    from tests.loops.turn_fakes import RecordingRegistry, ScriptedProvider, Stall

    cfg = AgentDefinition(name="coder", system_prompt="x")
    runner = AgentRunner(
        agent_config=cfg, parent_config=MagicMock(),
        project_ctx=ProjectContext(str(tmp_path)), process_manager=MagicMock(),
        permissions=set(), timeout=0.3, run_id=1, generation=0,
    )
    rt = _fake_rt()
    rt.llm_provider = ScriptedProvider([Stall()])  # waits until it is cancelled
    rt.tool_registry = RecordingRegistry()

    import ayder_cli.agents.runner as rm
    with patch.object(rm, "create_agent_runtime", return_value=rt):
        out = await runner.run("do it")

    assert runner.status == "timeout"
    assert out.error is not None and "exceeded its 0.3s timeout" in out.error
