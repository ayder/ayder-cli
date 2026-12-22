"""Shared pytest fixtures.

`loguru_caplog` replaces pytest's `caplog` for code that logs through the
Loguru facade. Loguru records never reach pytest's stdlib capture — the handler
chain runs the other way — so `caplog.text` is silently empty for any module
bound with `ayder_cli.log.get_logger`.
"""
from __future__ import annotations

import contextlib
import functools
import pathlib
import signal
import sys
import threading

import pytest
from loguru import logger

# Bind home-based defaults at collection, before _isolated_agent_home changes HOME.
from ayder_cli.core import config  # noqa: F401
from ayder_cli.core import skills
from ayder_cli.tools import plugin_manager

# The `-S` severity tests import the §C14 resolver from scripts/. Insert it here
# rather than in each test file: conftest is loaded before collection and this
# path is derived from the file, so it does not depend on pytest's cwd.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))


class LoguruCapture:
    """Captured Loguru records, with the native record dict preserved."""

    def __init__(self, records: list[dict] | None = None) -> None:
        self.records: list[dict] = records if records is not None else []

    @property
    def text(self) -> str:
        return "\n".join(r["message"] for r in self.records)

    @property
    def messages(self) -> list[str]:
        return [r["message"] for r in self.records]

    @property
    def levels(self) -> list[str]:
        return [r["level"].name for r in self.records]

    @property
    def channels(self) -> set[str]:
        return {r["extra"].get("channel") for r in self.records}

    def at_level(self, level: str) -> "LoguruCapture":
        """Records at `level` or above. Explicit, and never touches propagation."""
        floor = logger.level(level.upper()).no
        return LoguruCapture([r for r in self.records if r["level"].no >= floor])

    def only(self, level: str) -> "LoguruCapture":
        want = level.upper()
        return LoguruCapture([r for r in self.records if r["level"].name == want])

    def from_channel(self, channel: str) -> "LoguruCapture":
        return LoguruCapture(
            [r for r in self.records if r["extra"].get("channel") == channel]
        )

    def __len__(self) -> int:
        return len(self.records)

    def __bool__(self) -> bool:
        return bool(self.records)


@contextlib.contextmanager
def loguru_capture():
    """Install a capture sink; always remove it, including on an exception.

    Factored out of the fixture so the exceptional-exit path can be exercised
    directly, without depending on test ordering or module globals.
    """
    cap = LoguruCapture()
    sink_id = logger.add(
        lambda m: cap.records.append(m.record),
        level=0,
        format="{message}",
        catch=False,
        diagnose=False,
        backtrace=False,
    )
    try:
        yield cap
    finally:
        logger.remove(sink_id)


@pytest.fixture
def loguru_caplog():
    """Capture every Loguru record emitted during the test. Not autouse."""
    with loguru_capture() as cap:
        yield cap


@pytest.fixture
def capture_loguru():
    """The raw context manager, for controls that drive it directly.

    Handed over as a fixture rather than imported: `tests/` is a package, so
    pytest does not put it on `sys.path` and `from conftest import ...` raises
    ModuleNotFoundError from any subdirectory.
    """
    return loguru_capture


_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session", autouse=True)
def repo_log_redirect(tmp_path_factory):
    """No test writes a log file inside the repository (2.5.11 spec S7).

    Tests that run the real ``cli.main()`` or construct the real ``AyderApp`` install sinks at the
    configured paths, relative to the working directory, and those sinks outlive the test.
    ``cli.main()`` also sets the log directory (``stderr.log``, MCP server logs). Every sink path
    ``setup_logging`` builds passes through ``_ensure_parent``, and the directory is set through
    ``set_log_dir``; a path inside the repository is moved under this session's temporary
    directory, keeping its relative path. Yields that directory.
    """
    from ayder_cli import cli, logging_config

    root = tmp_path_factory.mktemp("repo-logs")
    original = logging_config._ensure_parent

    def redirected(path: str) -> str:
        target = pathlib.Path(path).expanduser().resolve()
        if target.is_relative_to(_REPO_ROOT):
            return original(str(root / target.relative_to(_REPO_ROOT)))
        return original(path)

    original_set_log_dir = logging_config.set_log_dir

    def set_log_dir(file_path: str) -> None:
        original_set_log_dir(file_path)
        directory = logging_config.get_log_dir()
        if directory.is_relative_to(_REPO_ROOT):
            logging_config._log_dir = root / directory.relative_to(_REPO_ROOT)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(logging_config, "_ensure_parent", redirected)
        mp.setattr(logging_config, "set_log_dir", set_log_dir)
        mp.setattr(cli, "set_log_dir", set_log_dir)  # cli.main() calls the name it imported
        yield root


@pytest.fixture(autouse=True)
def provider_guard(monkeypatch):
    """No test reaches a provider over the network, whatever profile it runs under.

    See ``tests.offline_guard``. A test that means to be refused names this fixture and takes
    the refusal.
    """
    from tests.offline_guard import install

    guard = install(monkeypatch)
    yield guard
    guard.check()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allows_internal_turn_failure: the test expects a chat turn to end "
        "failed/internal (the R2 fixture would otherwise fail it)",
    )


@pytest.fixture(autouse=True)
def _turn_integrity(request, monkeypatch):
    """R2: every chat turn publishes an outcome, and none ends ``failed``/``internal``.

    Wraps ``ChatLoop.run`` and records the outcome of every turn the test
    enters, reused loops included. A turn that ends ``failed``/``internal``
    means the loop's own code broke, so it fails the test unless the test
    carries ``@pytest.mark.allows_internal_turn_failure``. A turn that ends
    with no outcome fails it too: the outer ``finally`` publishes one.
    """
    from ayder_cli.loops.chat_loop import ChatLoop

    original = ChatLoop.run
    outcomes: list = []

    @functools.wraps(original)
    async def run(self, *args, **kwargs):
        try:
            return await original(self, *args, **kwargs)
        finally:
            outcomes.append(self.outcome)

    monkeypatch.setattr(ChatLoop, "run", run)
    yield
    problems = []
    if any(outcome is None for outcome in outcomes):
        problems.append("a chat turn ended with no outcome")
    internal = [o for o in outcomes if o is not None and o.status == "failed" and o.stage == "internal"]
    if internal and request.node.get_closest_marker("allows_internal_turn_failure") is None:
        problems.append(f"a chat turn ended failed/internal: {internal[0].message}")
    if problems:
        pytest.fail("; ".join(problems), pytrace=False)


@pytest.fixture
def probe_tool():
    """Register temporary tools through the tables the loop and its policy read.

    ``probe_tool(name, parallel_safe=True, max_result_chars=None)`` registers a read-only tool with
    no required arguments and returns its name; every tool it registered is removed afterwards.
    """
    from ayder_cli.tools.definition import (
        TOOL_DEFINITIONS_BY_NAME,
        ToolDefinition,
        register_dynamic_definition,
    )
    from ayder_cli.tools.schemas import TOOL_PERMISSIONS

    added: list[str] = []

    def make(name, *, parallel_safe=True, max_result_chars=None):
        register_dynamic_definition(
            ToolDefinition(
                name=name,
                description="test tool",
                func_ref="tests.conftest:_unused_tool",
                parameters={"type": "object", "properties": {}, "required": []},
                permission="r",
                parallel_safe=parallel_safe,
                max_result_chars=max_result_chars,
            )
        )
        TOOL_PERMISSIONS[name] = "r"
        added.append(name)
        return name

    yield make
    for name in added:
        TOOL_DEFINITIONS_BY_NAME.pop(name, None)
        TOOL_PERMISSIONS.pop(name, None)


def _unused_tool(**kwargs):  # pragma: no cover - func_ref target, never imported
    return "unused"


@pytest.fixture(autouse=True)
def _no_real_plugins_or_update_fetch(tmp_path_factory, monkeypatch):
    """No test reads the real ~/.ayder/plugins or fetches a plugin's source.

    Tests that install plugins point GLOBAL_PLUGINS_DIR elsewhere themselves.
    """
    from ayder_cli.tools import plugin_updates

    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", tmp_path_factory.mktemp("no-plugins"))

    def _offline(url):
        raise OSError(f"tests do not fetch {url}")

    monkeypatch.setattr(plugin_updates, "fetch_text", _offline)


@pytest.fixture(autouse=True)
def _no_recorded_global_plugins(monkeypatch):
    """Plugins installed on the developer's machine never reach a test.

    Import-time discovery records them; each test starts with an empty record.
    """
    monkeypatch.setattr(plugin_manager, "_global_record", [])


@pytest.fixture
def restore_tool_tables():
    """Undo what registering plugin tools adds to the global name tables."""
    from ayder_cli.tools.definition import TOOL_DEFINITIONS_BY_NAME
    from ayder_cli.tools.schemas import TOOL_PERMISSIONS

    saved = dict(TOOL_DEFINITIONS_BY_NAME), dict(TOOL_PERMISSIONS)
    yield
    for table, before in zip((TOOL_DEFINITIONS_BY_NAME, TOOL_PERMISSIONS), saved):
        table.clear()
        table.update(before)


@pytest.fixture
def install_global_plugins(tmp_path, monkeypatch, restore_tool_tables):
    """Install fixture plugins as global plugins, as ayder finds them at import.

    ``install_global_plugins(*specs)``: each spec is a dict of
    ``tests.tools.plugin_fixtures.write_plugin`` arguments plus ``name``. The
    plugins are written to a temporary GLOBAL_PLUGINS_DIR and loaded by the
    real discover_global_plugins(); what import time fixed is patched to the
    result. Returns the global plugin record.
    """
    from ayder_cli.tools import definition, registry
    from tests.tools.plugin_fixtures import write_plugin

    root = tmp_path / "global-plugins"
    root.mkdir()
    monkeypatch.setattr(plugin_manager, "GLOBAL_PLUGINS_DIR", root)

    def install(*specs):
        for spec in specs:
            spec = dict(spec)
            write_plugin(root, spec.pop("name"), **spec)
        defs, handlers = plugin_manager.discover_global_plugins()
        all_defs = definition._BUILTIN_DEFINITIONS + defs
        monkeypatch.setattr(definition, "TOOL_DEFINITIONS", all_defs)
        monkeypatch.setattr(definition, "_GLOBAL_PLUGIN_DEFS", defs)
        monkeypatch.setattr(definition, "_PLUGIN_HANDLERS", handlers)
        monkeypatch.setattr(registry, "TOOL_DEFINITIONS", all_defs)
        for td in defs:
            monkeypatch.setitem(definition.TOOL_DEFINITIONS_BY_NAME, td.name, td)
        return plugin_manager.global_plugins()

    return install


@pytest.fixture
def default_sigint_handler():
    """Python's default SIGINT handler, with everything a signal test could leave behind restored.

    ``asyncio.run`` installs its own handler over the default one, which cancels the main task on
    the first SIGINT. Restores ``sys.excepthook``, the SIGINT and SIGTERM handlers and the
    diagnostics flags afterwards.
    """
    from ayder_cli import diagnostics

    if threading.current_thread() is not threading.main_thread():
        pytest.skip("a signal can only be handled in the main thread")
    saved_hook = sys.excepthook
    saved_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    saved_flags = (diagnostics._hooks_installed, diagnostics._signals_installed)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        sys.excepthook = saved_hook
        for sig, handler in saved_handlers.items():
            signal.signal(sig, handler)
        diagnostics._hooks_installed, diagnostics._signals_installed = saved_flags


@pytest.fixture
def diagnostics_sigint_handler(default_sigint_handler):
    """SIGINT as the CLI runs with it: diagnostics' handler chained over Python's default."""
    from ayder_cli import diagnostics

    diagnostics._hooks_installed = False
    diagnostics._signals_installed = False
    diagnostics.install_exception_hooks()
    yield


@pytest.fixture(autouse=True)
def _isolated_scratch_base(tmp_path_factory, monkeypatch):
    """Keep every test's session scratch directories out of the real /tmp."""
    from ayder_cli.core import context

    base = tmp_path_factory.mktemp("scratch") / "ayder-test"
    monkeypatch.setattr(context, "SCRATCH_BASE", base)


@pytest.fixture(autouse=True)
def _isolated_skill_layers(tmp_path_factory, monkeypatch):
    """Keep every test away from ~/.ayder and from the packaged skills.

    The layer roots are module globals read at call time, so pointing them
    at empty temporary directories isolates discovery for the whole test.
    """
    base = tmp_path_factory.mktemp("skill-layers")
    monkeypatch.setattr(skills, "PACKAGED_SKILLS_DIR", base / "packaged")
    monkeypatch.setattr(skills, "USER_SKILLS_DIR", base / "user")
    monkeypatch.setattr(skills, "BUILTIN_HOME", base / "builtin")
    monkeypatch.setattr(skills, "_builtin_root", None)


@pytest.fixture(autouse=True)
def _isolated_agent_home(tmp_path_factory, monkeypatch):
    """Agent discovery must never inherit the developer's home directory."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("agent-home")))
