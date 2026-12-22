"""Isolate CLI tests in a subprocess or around an in-process turn.

Tool discovery runs once per interpreter, and ``main()`` reads ``sys.argv``,
the home folder and the working directory, so CLI tests run it in a
subprocess. HOME, the working directory, the config and the log files all live
under the given folder: the real ~/.ayder and the repo's .ayder/log are never
touched.

The config points the LLM at a dead local port with retries off, so a run that
strays onto the one-shot path fails in under a second with a connection error
instead of reaching a model. No network (environment: local-faked).
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ayder_cli.context.conversation import Conversation

MAIN = (
    "import sys; sys.argv = ['ayder', *sys.argv[1:]]\n"
    "from ayder_cli.cli import main\n"
    "main()\n"
    "import json, ayder_cli.core.skills as s\n"
    "print(json.dumps([str(s.USER_SKILLS_DIR), str(s.BUILTIN_HOME)]))\n"
)


@dataclass(frozen=True)
class CliEnv:
    """The temp home, working directory, log folder and config of one test."""

    home: Path
    work: Path
    logs: Path
    cfg: Path

    @property
    def global_plugins(self) -> Path:
        return self.home / ".ayder" / "plugins"

    @property
    def log_text(self) -> str:
        main_log = self.logs / "ayder.log"
        return main_log.read_text() if main_log.exists() else ""

    def run(self, *argv: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        """Run ``ayder *argv`` (no config option added) and return the process."""
        return subprocess.run(
            [sys.executable, "-c", MAIN, *argv],
            cwd=self.work, env={**os.environ, "HOME": str(self.home)},
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout,
        )


def make_cli_env(tmp_path: Path) -> CliEnv:
    """Create the temp folders and a config logging at DEBUG under ``tmp_path``."""
    home, work, logs = tmp_path / "home", tmp_path / "work", tmp_path / "log"
    home.mkdir()
    work.mkdir()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'config_version = "2.0"\n\n[app]\nprovider = "openai"\n\n[logging]\n'
        f'level = "DEBUG"\nfile_path = "{logs / "ayder.log"}"\n'
        f'error_path = "{logs / "errors.log"}"\n\n'
        # No retries: a stray one-shot run would otherwise back off for ~100 s.
        "[retry]\nenabled = false\n\n"
        # A dead local port: a run that strays onto the LLM path fails fast
        # instead of reaching a real model (e.g. a local Ollama on 11434).
        '[llm.openai]\ndriver = "openai"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'api_key = "none"\nmodel = "none"\n',
        encoding="utf-8",
    )
    return CliEnv(home=home, work=work, logs=logs, cfg=cfg)


def run_ayder(tmp_path: Path, *argv: str):
    """Run ``ayder --config=<tmp config> *argv`` once; return (process, ayder.log text, home)."""
    env = make_cli_env(tmp_path)
    proc = env.run(f"--config={env.cfg}", *argv)
    return proc, env.log_text, env.home


@contextlib.contextmanager
def process_hook_isolation() -> Iterator[None]:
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


def session_factory(rt):
    """Give runtime doubles the same session registration step as the factory, and its owner."""
    def create(*, prepare_session, **kwargs):
        tags = frozenset(rt.config.tool_tags) if rt.config.tool_tags else None
        rt.tool_tags = prepare_session(
            rt.config, rt.project_ctx, rt.process_manager, rt.tool_registry, tags
        )
        rt.conversation = Conversation(rt.system_prompt)
        return rt

    return create
