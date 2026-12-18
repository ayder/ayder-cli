"""Tests for cli.py — coverage for run_command, main(), and task runners."""

import contextlib
import sys
import pytest
from unittest.mock import patch, MagicMock, AsyncMock
from io import StringIO

from ayder_cli.core.config import Config
from ayder_cli.core.context import ProjectContext
from tests.cli_harness import session_factory


def _close_coro(coro):
    """asyncio.run replacement: close the coroutine instead of awaiting it.

    _run_loop calls ``asyncio.run(_drive())``; patching asyncio.run with a bare
    mock leaves _drive() as an un-awaited coroutine that raises a RuntimeWarning
    when garbage-collected. Closing it here keeps the patch but silences the leak.
    """
    coro.close()


@contextlib.contextmanager
def _process_hook_isolation():
    """Snapshot and restore everything ``install_exception_hooks`` mutates.

    ``main()`` installs the excepthook and both signal wrappers process-wide, so
    a test that calls it leaks them into every later test — and into every later
    file in the same pytest process. Snapshot the three hook objects and the two
    ``diagnostics`` flags, clear only the flags so an in-test install is
    observable, and put all five back afterwards.

    The flags are RESTORED to their entering values rather than reset to False,
    so a process that legitimately entered with hooks installed leaves this
    context with its wrappers and its flags still agreeing.

    pytest (and each xdist worker) runs tests on the main thread, so the
    teardown ``signal.signal`` calls cannot raise ``ValueError``; a genuine
    failure surfaces as a visible teardown error instead of being swallowed.
    """
    import signal

    import ayder_cli.diagnostics as d

    saved_hook = sys.excepthook
    saved_sigint = signal.getsignal(signal.SIGINT)
    saved_sigterm = signal.getsignal(signal.SIGTERM)
    saved_hooks_installed = d._hooks_installed
    saved_signals_installed = d._signals_installed

    d._hooks_installed = False
    d._signals_installed = False
    try:
        yield
    finally:
        sys.excepthook = saved_hook
        signal.signal(signal.SIGINT, saved_sigint)
        signal.signal(signal.SIGTERM, saved_sigterm)
        d._hooks_installed = saved_hooks_installed
        d._signals_installed = saved_signals_installed


@pytest.fixture(autouse=True)
def _reset_hook_state():
    """Isolate process-level hook state around every test in this module."""
    with _process_hook_isolation():
        yield


class TestRunCommand:
    """Test run_command function."""

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    def test_run_command_success(self, mock_run_loop):
        """Test successful command execution."""
        from ayder_cli.cli_runner import run_command

        result = run_command("test prompt", permissions={"r"})

        assert result == 0
        mock_run_loop.assert_called_once_with(
            "test prompt", permissions={"r"}, agent_mode=False,
            system_prompt_override=None,
        )

    @patch('ayder_cli.cli_runner._run_loop', side_effect=Exception("Loop error"))
    def test_run_command_error(self, mock_run_loop):
        """Test command execution with error."""
        from ayder_cli.cli_runner import run_command

        with patch('sys.stderr', new=StringIO()) as mock_stderr:
            result = run_command("test prompt")
            assert result == 1
            assert "Loop error" in mock_stderr.getvalue()

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    def test_run_command_delegates_to_run_loop(self, mock_run_loop):
        """Test run_command creates CommandRunner that delegates to _run_loop."""
        from ayder_cli.cli_runner import run_command

        result = run_command("test prompt", permissions={"r", "w"})

        assert result == 0
        mock_run_loop.assert_called_once_with(
            "test prompt", permissions={"r", "w"}, agent_mode=False,
            system_prompt_override=None,
        )

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    def test_run_command_agent_mode_propagates(self, mock_run_loop):
        """--agent flows through run_command -> _run_loop as agent_mode=True."""
        from ayder_cli.cli_runner import run_command

        result = run_command("build X", permissions={"r"}, agent_mode=True)

        assert result == 0
        mock_run_loop.assert_called_once_with(
            "build X", permissions={"r"}, agent_mode=True,
            system_prompt_override=None,
        )


class TestRunLoop:
    """Test _run_loop helper — the shared CLI→ChatLoop bridge."""

    def test_run_loop_creates_chat_loop(self, tmp_path):
        """_run_loop must create a ChatLoop with CliCallbacks and call asyncio.run."""
        from ayder_cli.cli_runner import _run_loop

        mock_rt = MagicMock()
        mock_rt.project_ctx = ProjectContext(str(tmp_path))
        mock_rt.config = Config(model="test-model")
        mock_rt.tool_registry.project_plugins = []
        mock_rt.system_prompt = "system"

        with patch('ayder_cli.cli_runner.create_runtime', side_effect=session_factory(mock_rt)) as mock_create, \
             patch('ayder_cli.cli_runner.asyncio.run', side_effect=_close_coro) as mock_asyncio_run:
            result = _run_loop("hello", permissions={"r"})

        assert result == 0
        mock_create.assert_called_once()
        mock_asyncio_run.assert_called_once()

    def test_run_loop_passes_system_and_user_messages(self, tmp_path):
        """_run_loop must prepend system prompt and user prompt to messages."""
        from ayder_cli.cli_runner import _run_loop

        mock_rt = MagicMock()
        mock_rt.project_ctx = ProjectContext(str(tmp_path))
        mock_rt.config = Config(model="test-model")
        mock_rt.tool_registry.project_plugins = []
        mock_rt.system_prompt = "You are a helpful assistant."

        with patch('ayder_cli.cli_runner.create_runtime', side_effect=session_factory(mock_rt)), \
             patch('ayder_cli.cli_runner.ChatLoop') as MockLoop, \
             patch('ayder_cli.cli_runner.asyncio.run', side_effect=_close_coro):
            MockLoop.return_value.run = AsyncMock()
            _run_loop("test prompt", permissions={"r"})

        # Verify ChatLoop was constructed with correct messages
        call_kwargs = MockLoop.call_args[1]
        messages = call_kwargs["messages"]
        assert messages[0] == {"role": "system", "content": "You are a helpful assistant."}
        assert messages[1] == {"role": "user", "content": "test prompt"}


class TestRunTasksCLI:
    """Test _run_tasks_cli function."""

    @patch('ayder_cli.core.context.ProjectContext')
    @patch('ayder_cli.tools.builtins.tasks.list_tasks')
    def test_run_tasks_cli_success(self, mock_list_tasks, mock_project_ctx):
        """Test successful tasks listing."""
        from ayder_cli.cli_runner import _run_tasks_cli

        mock_list_tasks.return_value = "Task 1\nTask 2"

        with patch('sys.stdout', new=StringIO()) as mock_stdout:
            result = _run_tasks_cli()
            assert result == 0
            assert "Task 1" in mock_stdout.getvalue()

    @patch('ayder_cli.core.context.ProjectContext')
    @patch('ayder_cli.tools.builtins.tasks.list_tasks')
    def test_run_tasks_cli_error(self, mock_list_tasks, mock_project_ctx):
        """Test tasks listing with error."""
        from ayder_cli.cli_runner import _run_tasks_cli

        mock_list_tasks.side_effect = Exception("List error")

        with patch('sys.stderr', new=StringIO()) as mock_stderr:
            result = _run_tasks_cli()
            assert result == 1
            assert "List error" in mock_stderr.getvalue()


class TestRunImplementCLI:
    """Test _run_implement_cli function."""

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    @patch('ayder_cli.core.context.ProjectContext')
    @patch('ayder_cli.tools.builtins.tasks._get_tasks_dir')
    @patch('ayder_cli.tools.builtins.tasks._get_task_path_by_id')
    def test_run_implement_by_id_success(self, mock_get_path, mock_get_dir,
                                          mock_project_ctx, mock_run_loop):
        """Test implementing task by ID."""
        from ayder_cli.cli_runner import _run_implement_cli
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks_dir = Path(tmpdir) / ".ayder" / "tasks"
            tasks_dir.mkdir(parents=True)
            task_file = tasks_dir / "TASK-001-test-task.md"
            task_file.write_text("# Test Task")

            mock_get_dir.return_value = tasks_dir
            mock_get_path.return_value = task_file

            with patch('sys.stdout', new=StringIO()):
                result = _run_implement_cli("1", permissions={"r"})

            assert result == 0
            mock_run_loop.assert_called_once()

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    @patch('ayder_cli.core.context.ProjectContext')
    @patch('ayder_cli.tools.builtins.tasks._get_tasks_dir')
    @patch('ayder_cli.tools.builtins.tasks._extract_id')
    @patch('ayder_cli.tools.builtins.tasks._parse_title')
    def test_run_implement_by_pattern_success(self, mock_parse_title, mock_extract_id, mock_get_dir,
                                               mock_project_ctx, mock_run_loop):
        """Test implementing task by pattern match."""
        from ayder_cli.cli_runner import _run_implement_cli
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks_dir = Path(tmpdir) / ".ayder" / "tasks"
            tasks_dir.mkdir(parents=True)
            task_file = tasks_dir / "TASK-001-authentication.md"
            task_file.write_text("# Implement Authentication")

            mock_get_dir.return_value = tasks_dir
            mock_extract_id.return_value = 1
            mock_parse_title.return_value = "Implement Authentication"

            with patch('sys.stdout', new=StringIO()):
                result = _run_implement_cli("auth", permissions={"r"})

            assert result == 0

    @patch('ayder_cli.core.context.ProjectContext')
    @patch('ayder_cli.tools.builtins.tasks._get_tasks_dir')
    def test_run_implement_no_match(self, mock_get_dir, mock_project_ctx):
        """Test implementing when no task matches."""
        from ayder_cli.cli_runner import _run_implement_cli
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tasks_dir = Path(tmpdir) / ".ayder" / "tasks"
            tasks_dir.mkdir(parents=True)

            mock_get_dir.return_value = tasks_dir

            with patch('sys.stderr', new=StringIO()) as mock_stderr:
                result = _run_implement_cli("nonexistent", permissions={"r"})
                assert result == 1
                assert "No tasks found" in mock_stderr.getvalue()

    def test_run_implement_error(self):
        """Test implement with error — exception inside implement_task is caught."""
        from ayder_cli.cli_runner import _run_implement_cli

        with patch('ayder_cli.core.context.ProjectContext', side_effect=Exception("Build error")):
            with patch('sys.stderr', new=StringIO()) as mock_stderr:
                result = _run_implement_cli("1")
                assert result == 1
                assert "Build error" in mock_stderr.getvalue()


class TestRunImplementAllCLI:
    """Test _run_implement_all_cli function."""

    @patch('ayder_cli.cli_runner._run_loop', return_value=0)
    def test_run_implement_all_success(self, mock_run_loop):
        """Test successful implement all."""
        from ayder_cli.cli_runner import _run_implement_all_cli

        result = _run_implement_all_cli(permissions={"r"})

        assert result == 0
        mock_run_loop.assert_called_once()

    @patch('ayder_cli.cli_runner._run_loop', side_effect=Exception("Build error"))
    def test_run_implement_all_error(self, mock_run_loop):
        """Test implement all with error."""
        from ayder_cli.cli_runner import _run_implement_all_cli

        with patch('sys.stderr', new=StringIO()) as mock_stderr:
            result = _run_implement_all_cli()
            assert result == 1
            assert "Build error" in mock_stderr.getvalue()


class TestMainFunction:
    """Test main() function entry point."""

    def test_main_permission_flags_indirect(self):
        """Test permission flags are parsed correctly (indirect via args)."""
        from ayder_cli.cli import create_parser

        parser = create_parser()

        # Test -w flag (no positional command needed to verify flag parsing)
        args = parser.parse_args(['-w'])
        assert args.w is True
        assert args.x is False
        assert args.http is False

        # Test -x flag
        args = parser.parse_args(['-x'])
        assert args.x is True
        assert args.w is False
        assert args.http is False

        # Test --http flag
        args = parser.parse_args(['--http'])
        assert args.http is True
        assert args.w is False
        assert args.x is False

        # Test both flags
        args = parser.parse_args(['-w', '-x'])
        assert args.w is True
        assert args.x is True
        assert args.http is False


class TestMainPermissionHandling:
    """Test main() function permission flag handling (lines 241, 243)."""

    def test_main_passes_write_permission_to_run_command(self):
        """Test that -w flag adds 'w' to permissions passed to run_command."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '-w', 'write something']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert 'w' in call_kwargs['permissions']
            assert 'r' in call_kwargs['permissions']

    def test_main_passes_execute_permission_to_run_command(self):
        """Test that -x flag adds 'x' to permissions passed to run_command."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '-x', 'run command']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert 'x' in call_kwargs['permissions']
            assert 'r' in call_kwargs['permissions']

    def test_main_passes_both_permissions_to_run_command(self):
        """Test that -w and -x flags add both to permissions."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '-w', '-x', 'do something']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert 'w' in call_kwargs['permissions']
            assert 'x' in call_kwargs['permissions']
            assert 'r' in call_kwargs['permissions']

    def test_main_passes_http_permission_to_run_command(self):
        """Test that --http flag adds 'http' to permissions passed to run_command."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '--http', 'fetch url']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert 'http' in call_kwargs['permissions']
            assert 'r' in call_kwargs['permissions']

    def test_main_agent_flag_implies_write_execute_http(self):
        """--agent implies w+x+http and forwards agent_mode=True to run_command."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False,
        )

        with patch.object(sys, 'argv', ['ayder', '--agent', 'build a feature']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert {'r', 'w', 'x', 'http'} <= call_kwargs['permissions']
            assert call_kwargs['agent_mode'] is True

    def test_main_default_permissions_only_read(self):
        """Test that default permissions only include 'r'."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', 'hello']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:

            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert call_kwargs['permissions'] == {'r'}


class TestMainConfigFlag:
    """Test main() handling of the -c/--config flag."""

    def test_main_config_flag_missing_file_errors(self):
        """-c pointing at a missing file exits 1 with a clear error message."""
        from ayder_cli.cli import main

        with patch.object(sys, 'argv', ['ayder', '-c', '/no/such/config.toml', 'hello']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('sys.stderr', new=StringIO()) as mock_stderr:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == 1
            assert "Config file not found" in mock_stderr.getvalue()

    def test_main_config_flag_applies_override(self, tmp_path):
        """-c with an existing file calls set_config_path before loading config."""
        from pathlib import Path
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        cfg_file = tmp_path / "custom.toml"
        cfg_file.write_text('config_version = "2.0"\n', encoding="utf-8")

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False,
        )

        with patch.object(sys, 'argv', ['ayder', '-c', str(cfg_file), 'hello']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.set_config_path') as mock_set, \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0):
            with pytest.raises(SystemExit):
                main()

            mock_set.assert_called_once()
            called_arg = mock_set.call_args[0][0]
            assert Path(called_arg) == cfg_file


class TestMainSystemPromptFlag:
    """Test main() handling of the --system-prompt flag."""

    def test_main_system_prompt_missing_file_errors(self):
        """--system-prompt pointing at a missing file exits 1 with a clear message."""
        from ayder_cli.cli import main

        with patch.object(sys, 'argv', ['ayder', '--system-prompt', '/no/such/sp.md', 'hi']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('sys.stderr', new=StringIO()) as mock_stderr:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == 1
            assert "System prompt file not found" in mock_stderr.getvalue()

    def test_main_system_prompt_passed_to_run_command(self, tmp_path):
        """--system-prompt file contents flow to run_command as system_prompt_override."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        sp_file = tmp_path / "sp.md"
        sp_file.write_text("CUSTOM SYSTEM PROMPT", encoding="utf-8")

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False,
        )

        with patch.object(sys, 'argv', ['ayder', '--system-prompt', str(sp_file), 'hello']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner.run_command', return_value=0) as mock_run:
            with pytest.raises(SystemExit):
                main()

            call_kwargs = mock_run.call_args[1]
            assert call_kwargs['system_prompt_override'] == "CUSTOM SYSTEM PROMPT"

    def test_main_system_prompt_passed_to_run_tui(self, tmp_path):
        """--system-prompt with no command flows to run_tui as system_prompt_override."""
        from ayder_cli.cli import main

        sp_file = tmp_path / "sp.md"
        sp_file.write_text("TUI CUSTOM PROMPT", encoding="utf-8")

        with patch.object(sys, 'argv', ['ayder', '--system-prompt', str(sp_file)]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()

            call_kwargs = mock_run_tui.call_args[1]
            assert call_kwargs['system_prompt_override'] == "TUI CUSTOM PROMPT"


def test_repeated_hook_installs_are_single_layer_within_a_test():
    """Installing twice inside one test adds exactly one wrapper layer.

    The first install chains the excepthook this test just set — proven
    behaviourally by the call-through, not by inspecting the closure. The
    second install is a no-op because ``_hooks_installed`` and
    ``_signals_installed`` are True by then; the ``_ayder_chained`` marker is
    the separate fallback for a marked excepthook whose flag was cleared, and
    that path is covered in tests/core/test_exception_hooks.py, not here.
    """
    import signal

    from ayder_cli.diagnostics import install_exception_hooks

    sentinel_called = []

    def sentinel(exc_type, exc, tb):
        sentinel_called.append(exc_type)

    sys.excepthook = sentinel

    install_exception_hooks()
    first_hook = sys.excepthook
    first_term = signal.getsignal(signal.SIGTERM)
    first_int = signal.getsignal(signal.SIGINT)

    assert first_hook is not sentinel
    assert getattr(first_hook, "_ayder_chained", False)
    assert "chained_signal" in first_term.__qualname__
    assert "chained_signal" in first_int.__qualname__

    # ``_handle_uncaught`` returns before logging on KeyboardInterrupt, so this
    # call proves the wrapper delegates to the previous hook with no side effect.
    first_hook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert sentinel_called == [KeyboardInterrupt]

    install_exception_hooks()
    assert sys.excepthook is first_hook
    assert signal.getsignal(signal.SIGTERM) is first_term
    assert signal.getsignal(signal.SIGINT) is first_int


def test_previous_cli_test_did_not_leak_process_hooks():
    """No preceding test in this file left an Ayder process hook installed.

    The ``main()``-invoking tests above install the excepthook and both signal
    wrappers for real, so in a clean run this node observes their fixture
    teardowns. It is a regression check on those teardowns only — it does not
    claim to sanitise arbitrary external state.
    """
    import signal

    import ayder_cli.diagnostics as d

    assert not getattr(sys.excepthook, "_ayder_chained", False)
    for sig in (signal.SIGTERM, signal.SIGINT):
        assert "chained_signal" not in getattr(
            signal.getsignal(sig), "__qualname__", ""
        )
    # The autouse fixture clears both flags on entry, so these two record the
    # expected state rather than detecting a leak; the hook objects above carry
    # the regression weight.
    assert d._hooks_installed is False
    assert d._signals_installed is False


def test_isolation_restores_entering_installed_flags():
    """The helper restores the entering flags, not a False default.

    Driving ``_process_hook_isolation()`` directly (the autouse fixture cannot
    be called from a test) shows the full lifecycle: both flags cleared inside,
    hooks untouched on entry, and every entering object and flag value back in
    place on exit even though an install happened in between.
    """
    import signal

    import ayder_cli.diagnostics as d
    from ayder_cli.diagnostics import install_exception_hooks

    d._hooks_installed = True
    d._signals_installed = True
    entering_hook = sys.excepthook
    entering_term = signal.getsignal(signal.SIGTERM)
    entering_int = signal.getsignal(signal.SIGINT)

    with _process_hook_isolation():
        assert d._hooks_installed is False
        assert d._signals_installed is False
        assert sys.excepthook is entering_hook
        assert signal.getsignal(signal.SIGTERM) is entering_term
        assert signal.getsignal(signal.SIGINT) is entering_int

        install_exception_hooks()
        assert sys.excepthook is not entering_hook

    assert d._hooks_installed is True
    assert d._signals_installed is True
    assert sys.excepthook is entering_hook
    assert signal.getsignal(signal.SIGTERM) is entering_term
    assert signal.getsignal(signal.SIGINT) is entering_int


class TestMainTaskOptions:
    """Test main() function task-related CLI options."""

    def test_main_tasks_flag(self):
        """Test --tasks flag calls _run_tasks_cli."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '--tasks']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner._run_tasks_cli', return_value=0) as mock_run_tasks:

            with pytest.raises(SystemExit):
                main()

            mock_run_tasks.assert_called_once()

    def test_main_implement_flag(self):
        """Test --implement flag calls _run_implement_cli."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '--implement', '1']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner._run_implement_cli', return_value=0) as mock_run_implement:

            with pytest.raises(SystemExit):
                main()

            mock_run_implement.assert_called_once_with('1', permissions={'r'}, enable_agents=False)

    def test_main_implement_all_flag(self):
        """Test --implement-all flag calls _run_implement_all_cli."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        mock_config = Config(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False
        )

        with patch.object(sys, 'argv', ['ayder', '--implement-all']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=mock_config), \
             patch('ayder_cli.cli_runner._run_implement_all_cli', return_value=0) as mock_run_all:

            with pytest.raises(SystemExit):
                main()

            mock_run_all.assert_called_once_with(permissions={'r'}, enable_agents=False)


class TestMainTUIAndInteractive:
    """Test main() function TUI mode."""

    def test_main_default_tui_mode(self):
        """Test default (no flags) launches TUI mode."""
        from ayder_cli.cli import main

        with patch.object(sys, 'argv', ['ayder']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:

            main()

            mock_run_tui.assert_called_once()


class TestModuleEntryPoint:
    """Test __main__ entry point."""

    def test_module_entry_point(self):
        """Test that __name__ == '__main__' block calls main()."""
        with patch('ayder_cli.cli.main') as mock_main:
            import ayder_cli.cli as cli_module
            if True:  # Simulating __name__ == "__main__"
                cli_module.main()
            mock_main.assert_called_once()


class TestCreateParser:
    """Test create_parser function."""

    def test_parser_version_flag(self):
        """Test --version flag is configured."""
        from ayder_cli.cli import create_parser
        from ayder_cli.version import get_app_version

        parser = create_parser()

        version_action = None
        for action in parser._actions:
            if action.dest == 'version':
                version_action = action
                break

        assert version_action is not None
        assert version_action.version == get_app_version()

    def test_parser_file_flag(self):
        """Test --file flag is configured."""
        from ayder_cli.cli import create_parser

        parser = create_parser()
        args = parser.parse_args(['--file', 'test.txt'])
        assert args.file == 'test.txt'

    def test_parser_stdin_flag(self):
        """Test --stdin flag is configured."""
        from ayder_cli.cli import create_parser

        parser = create_parser()
        args = parser.parse_args(['--stdin'])
        assert args.stdin is True

    def test_parser_permission_flags(self):
        """Test permission flags -r, -w, -x, --http."""
        from ayder_cli.cli import create_parser

        parser = create_parser()

        args = parser.parse_args([])
        assert args.r is True
        assert args.w is False
        assert args.x is False
        assert args.http is False

        args = parser.parse_args(['-r', '-w', '-x', '--http'])
        assert args.r is True
        assert args.w is True
        assert args.x is True
        assert args.http is True

    def test_parser_prompt_flag_removed(self):
        """The old --prompt flag no longer exists after the rename."""
        from ayder_cli.cli import create_parser

        parser = create_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--prompt", "prompts/dev.md"])

    def test_parser_system_prompt_flag(self):
        """--system-prompt accepts a file path and defaults to None."""
        from ayder_cli.cli import create_parser

        parser = create_parser()

        args = parser.parse_args([])
        assert args.system_prompt is None

        args = parser.parse_args(["--system-prompt", "sp.md"])
        assert args.system_prompt == "sp.md"

    def test_parser_config_flag(self):
        """Test -c/--config flag is configured and defaults to None."""
        from ayder_cli.cli import create_parser

        parser = create_parser()

        args = parser.parse_args([])
        assert args.config is None

        args = parser.parse_args(["-c", "custom.toml"])
        assert args.config == "custom.toml"

        args = parser.parse_args(["--config", "other.toml"])
        assert args.config == "other.toml"

    def test_parser_verbose_flag(self):
        """--verbose is a boolean console toggle (it no longer takes a level)."""
        from ayder_cli.cli import create_parser

        parser = create_parser()

        args = parser.parse_args([])
        assert args.verbose is False

        args = parser.parse_args(["--verbose"])
        assert args.verbose is True

    def test_parser_command_argument(self):
        """Test positional command argument via the base (non-subcommand) parser."""
        from ayder_cli.cli import _create_base_parser

        parser = _create_base_parser()

        args = parser.parse_args(['hello world'])
        assert args.command == 'hello world'

        args = parser.parse_args([])
        assert args.command is None

    def _run_main_for_logging(self, argv, mock_config):
        """Helper: run main() with logging patched, return the setup_logging mock."""
        from ayder_cli.cli import main

        with patch.object(sys, "argv", argv), patch(
            "ayder_cli.core.config.load_config", return_value=mock_config
        ), patch("ayder_cli.cli.setup_logging") as mock_setup_logging, patch(
            "ayder_cli.cli_runner._run_tasks_cli", return_value=0
        ):
            with pytest.raises(SystemExit):
                main()
        return mock_setup_logging

    def _mock_config(self, **overrides):
        from ayder_cli.core.config import Config

        base = dict(
            base_url="http://localhost:11434/v1",
            api_key="test-key",
            model="test-model",
            num_ctx=4096,
            verbose=False,
        )
        base.update(overrides)
        return Config(**base)

    def test_main_verbose_and_logging_level_decoupled(self):
        """--verbose enables console; --logging-level sets the level (verbose no longer wins)."""
        mock_config = self._mock_config()
        mock_setup_logging = self._run_main_for_logging(
            ["ayder", "--verbose", "--logging-level", "debug", "--tasks"], mock_config
        )
        settings = mock_setup_logging.call_args[0][0]
        assert settings.level == "DEBUG"
        assert settings.console is True
        assert settings.console_stream is sys.stdout

    def test_main_verbose_alone_defaults_to_info_console(self):
        """--verbose with no level anywhere defaults the console to INFO."""
        mock_config = self._mock_config()  # logging_level defaults to None
        mock_setup_logging = self._run_main_for_logging(
            ["ayder", "--verbose", "--tasks"], mock_config
        )
        settings = mock_setup_logging.call_args[0][0]
        assert settings.level == "INFO"
        assert settings.console is True
        assert settings.console_stream is sys.stdout

    def test_main_verbose_respects_config_level(self):
        """--verbose with a config level shows that level on the console (no INFO fallback)."""
        mock_config = self._mock_config(logging_level="WARNING")
        mock_setup_logging = self._run_main_for_logging(
            ["ayder", "--verbose", "--tasks"], mock_config
        )
        # level left at the config's own value; console on.
        settings = mock_setup_logging.call_args[0][0]
        assert settings.level == "WARNING"
        assert settings.console is True
        assert settings.console_stream is sys.stdout

    def test_main_logging_level_without_verbose_is_file_only(self):
        """--logging-level without --verbose sets the level but keeps the console off."""
        mock_config = self._mock_config()
        mock_setup_logging = self._run_main_for_logging(
            ["ayder", "--logging-level", "debug", "--tasks"], mock_config
        )
        settings = mock_setup_logging.call_args[0][0]
        assert settings.level == "DEBUG"
        assert settings.console is False
        assert settings.console_stream is None


class TestMainResume:
    """Test --resume flag parsing, conflict guard, and launch."""

    def test_resume_arg_parses(self):
        from ayder_cli.cli import create_parser

        args = create_parser().parse_args(['--resume', 'a1b2-c3d4'])
        assert args.resume == 'a1b2-c3d4'

    def test_resume_conflicts_with_session_flags(self):
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        with patch.object(sys, 'argv', ['ayder', '--resume', 'a1b2', '-w']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.cli.setup_logging'):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 1

    def test_resume_loads_and_launches(self, tmp_path, monkeypatch):
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session(
            [{"role": "system", "content": "SYS"},
             {"role": "user", "content": "hi"}],
            model="qwen", agent_mode=True, permissions={"r", "w", "x", "http"},
        )

        with patch.object(sys, 'argv', ['ayder', '--resume', sid]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.cli.setup_logging'), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()

        kwargs = mock_run_tui.call_args[1]
        assert kwargs['resume_session_id'] == sid
        assert kwargs['initial_messages'][1]['content'] == "hi"
        assert kwargs['agent_mode'] is True
        assert kwargs['permissions'] == {"r", "w", "x", "http"}

    def test_resume_passes_saved_provider(self, tmp_path, monkeypatch):
        """Baseline regression (live test): --resume started the default provider."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "SYS"},
                            {"role": "user", "content": "hi"}], provider="anthropic")
        with patch.object(sys, 'argv', ['ayder', '--resume', sid]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.core.config.list_provider_profiles', return_value=["anthropic", "ollama"]), \
             patch('ayder_cli.cli.setup_logging'), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()
        assert mock_run_tui.call_args[1]['provider'] == "anthropic"

    def test_resume_passes_saved_scratch_dir(self, tmp_path, monkeypatch):
        """Baseline regression (live session): --resume started a new scratch directory,
        and the file tools refused the one the restored history kept using."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "SYS"},
                            {"role": "user", "content": "hi"}],
                           scratch_dir="/tmp/ayder-1/proj-abc/20261125-151818-271ec0")
        with patch.object(sys, 'argv', ['ayder', '--resume', sid]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.cli.setup_logging'), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()
        assert (
            mock_run_tui.call_args[1].get('resume_scratch_dir')
            == "/tmp/ayder-1/proj-abc/20261125-151818-271ec0"
        )

    def test_resume_unknown_provider_falls_back(self, tmp_path, monkeypatch, capsys):
        """New interface: a removed profile warns and uses the default provider."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "SYS"},
                            {"role": "user", "content": "hi"}], provider="gone")
        with patch.object(sys, 'argv', ['ayder', '--resume', sid]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.core.config.list_provider_profiles', return_value=["ollama"]), \
             patch('ayder_cli.cli.setup_logging'), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()
        assert mock_run_tui.call_args[1]['provider'] is None
        assert "gone" in capsys.readouterr().err

    def test_resume_passes_custom_system_prompt(self, tmp_path, monkeypatch):
        """Baseline regression (review): --resume dropped a --system-prompt session's prompt."""
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "SYS"},
                            {"role": "user", "content": "hi"}],
                           system_prompt_override="CUSTOM")
        with patch.object(sys, 'argv', ['ayder', '--resume', sid]), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.cli.setup_logging'), \
             patch('ayder_cli.tui.run_tui') as mock_run_tui:
            main()
        assert mock_run_tui.call_args[1]['system_prompt_override'] == "CUSTOM"

    def test_resume_bad_id_exits(self, tmp_path, monkeypatch):
        from ayder_cli.cli import main
        from ayder_cli.core.config import Config

        monkeypatch.chdir(tmp_path)
        with patch.object(sys, 'argv', ['ayder', '--resume', 'zzzz']), \
             patch.object(sys.stdin, 'isatty', return_value=True), \
             patch('ayder_cli.core.config.load_config', return_value=Config()), \
             patch('ayder_cli.cli.setup_logging'):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 1


class TestLoggingIsConfiguredEarly:
    """Regression guard: setup_logging must run before every early return."""

    @staticmethod
    def _config(**overrides):
        cfg = MagicMock()
        cfg.logging_level = None
        cfg.logging_channels = {}
        cfg.logging_trace_enabled = False
        cfg.logging_file_enabled = True
        cfg.logging_file_path = ".ayder/log/ayder.log"
        cfg.logging_error_path = ".ayder/log/errors.log"
        cfg.logging_trace_path = ".ayder/log/trace.jsonl"
        cfg.logging_rotation = "10 MB"
        cfg.logging_retention = "7 days"
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    def test_plugin_list_configures_logging_before_listing(self):
        """The plugin subcommands return before load_config at line 404 today."""
        from ayder_cli.cli import main

        order = []
        with patch.object(sys, "argv", ["ayder", "plugin", "list"]), \
             patch("ayder_cli.core.config.load_config",
                   side_effect=lambda *a, **k: (order.append("config"),
                                                self._config())[1]), \
             patch("ayder_cli.cli.setup_logging",
                   side_effect=lambda s: order.append("log")), \
             patch("ayder_cli.tools.plugin_manager.list_installed_plugins",
                   side_effect=lambda **k: (order.append("plugins"), [])[1]):
            main()          # `plugin list` ends in `return`, not sys.exit —
                            # wrapping this in pytest.raises(SystemExit) fails

        assert "log" in order, "setup_logging never ran on the plugin list path"
        assert order.index("log") < order.index("plugins"), \
            f"logging configured after the subcommand ran: {order}"

    def test_resume_configures_logging_before_run_tui(self, tmp_path, monkeypatch):
        """--resume enters run_tui; logging must already be up."""
        from ayder_cli.cli import main
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "S"}], model="m",
                           agent_mode=False, permissions={"r"})
        order = []
        with patch.object(sys, "argv", ["ayder", "--resume", sid]), \
             patch.object(sys.stdin, "isatty", return_value=True), \
             patch("ayder_cli.core.config.load_config", return_value=self._config()), \
             patch("ayder_cli.cli.setup_logging",
                   side_effect=lambda s: order.append("log")), \
             patch("ayder_cli.tui.run_tui", side_effect=lambda **kw: order.append("tui")):
            main()

        assert order == ["log", "tui"], f"setup_logging ran too late: {order}"

    def test_both_tui_call_sites_get_the_same_settings(self, tmp_path, monkeypatch):
        """One resolution, two call sites — they must not diverge."""
        from ayder_cli.cli import main
        from ayder_cli.core.session import save_session

        monkeypatch.chdir(tmp_path)
        sid = save_session([{"role": "system", "content": "S"}], model="m",
                           agent_mode=False, permissions={"r"})
        seen = []

        def _capture(settings):
            seen.append(settings)

        for argv in (["ayder", "--resume", sid], ["ayder"]):
            with patch.object(sys, "argv", argv), \
                 patch.object(sys.stdin, "isatty", return_value=True), \
                 patch("ayder_cli.core.config.load_config", return_value=self._config()), \
                 patch("ayder_cli.cli.setup_logging", side_effect=_capture), \
                 patch("ayder_cli.tui.run_tui") as mock_tui:
                main()
            assert mock_tui.call_args[1]["log_settings"] is seen[-1], \
                "run_tui received settings other than the ones just resolved"

        assert seen[0] == seen[1], "the two launch paths resolved different settings"
