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

from tests.cli_harness import make_cli_env, run_ayder as _run_ayder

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


@pytest.mark.parametrize("text", [
    'config_version = "2.0"\n[app]\nprovider = "p"\n[llm.p]\napi_key = "CANARY"\nmodel = \n',
    'config_version = "2.0"\n[app]\nprovider = ""\n[llm.p]\napi_key = "CANARY"\n',
    # An error of the whole model, which Pydantic shows with all of its input.
    'config_version = "2.0"\n[app]\nprovider = "ollama"\n[llm.ollama]\nreasoning_effort = "max"\n'
    '[llm.p]\napi_key = "CANARY"\n',
], ids=["not-toml", "not-valid", "not-valid-together"])
def test_a_config_that_cannot_load_does_not_show_its_keys(tmp_path, text):
    """Baseline regression: Loguru's stderr default, in place until setup_logging(), prints the
    values of the variables beside a traceback, and Pydantic the input of the model."""
    env = make_cli_env(tmp_path)
    env.cfg.write_text(text)

    proc = env.run(f"--config={env.cfg}", "--tasks")

    assert "Failed to" in proc.stderr
    written = [f.read_text() for f in [*env.work.rglob("*.log"), *env.logs.rglob("*")] if f.is_file()]
    assert not [out for out in (proc.stdout, proc.stderr, *written) if "CANARY" in out]


@pytest.mark.parametrize("argv", [["hello"], ["--implement", "1"], ["--implement-all"]],
                         ids=["prompt", "implement", "implement-all"])
def test_a_removed_driver_ends_a_run_with_its_replacement(tmp_path, argv):
    """Baseline regression: a run goes to the native driver."""
    env = make_cli_env(tmp_path)
    env.cfg.write_text(env.cfg.read_text().replace('driver = "openai"', 'driver = "qwen"'))
    tasks = env.work / ".ayder" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "TASK-001-test.md").write_text("# Test\n")

    proc = env.run(f"--config={env.cfg}", *argv)

    assert proc.returncode == 1
    assert proc.stderr.startswith("Error: the 'qwen' driver was removed in 2.6.2.")
