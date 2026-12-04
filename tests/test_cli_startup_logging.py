"""Startup logs nothing to stderr before logging is configured, and the records it
does log (tool discovery) reach the configured sinks.

Discovery runs once per interpreter, at the first import of
ayder_cli.tools.definition, so the startup tests run main() in a fresh
interpreter. HOME, the working directory, the config and the log files all live
under tmp_path: the real ~/.ayder and the repo's .ayder/log are never touched.
No network (environment: local-faked).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.cli_harness import run_ayder as _run_ayder

LOGURU_LINE = re.compile(r"\| (TRACE|DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL) +\|")


@pytest.mark.parametrize("argv", [["--version"], ["--help"], ["plugin", "list"]],
                         ids=["version", "help", "plugin-list"])
def test_startup_writes_no_log_records_to_stderr(tmp_path, argv):
    """Baseline regression: tool discovery logged through Loguru's stderr default
    before setup_logging() ran (14 lines before the banner, live)."""
    proc, _, _ = _run_ayder(tmp_path, *argv)
    assert proc.returncode == 0, proc.stderr
    leaked = [line for line in proc.stderr.splitlines() if LOGURU_LINE.search(line)]
    assert leaked == [], leaked


def test_discovery_records_reach_the_configured_log_file(tmp_path):
    """Baseline regression: the discovery records never reached ayder.log."""
    proc, log_text, _ = _run_ayder(tmp_path, "plugin", "list")
    assert proc.returncode == 0, proc.stderr
    assert "Auto-discovered" in log_text, log_text   # INFO
    assert "Discovered " in log_text, log_text       # DEBUG, one per definitions module


def test_config_flag_leaves_skills_in_home(tmp_path):
    """Preservation: with -c, skills stay in ~/.ayder (README, "Skills"), not
    beside the given config file."""
    proc, _, home = _run_ayder(tmp_path, "plugin", "list")
    assert proc.returncode == 0, proc.stderr
    user_dir, builtin_home = json.loads(proc.stdout.splitlines()[-1])
    assert Path(user_dir).resolve() == (home / ".ayder" / "skills").resolve()
    assert Path(builtin_home).resolve() == (home / ".ayder" / "builtin").resolve()
