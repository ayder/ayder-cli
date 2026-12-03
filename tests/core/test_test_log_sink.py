"""The test suite never writes to the repository's log files (2.5.11 spec S7).

Fifteen tests run the real ``cli.main()``, and real-AyderApp tests construct the app, which sets
logging up when it is not configured yet. Both install the sinks at the configured paths
(``.ayder/log/...``, relative to the working directory, which is the repository), and the sinks
outlive the test; later tests logged warnings into the repository's own ``errors.log``.
``cli.main()`` also points the log directory (``stderr.log``, the MCP server logs) at the
repository, and the MCP tests wrote there in some orders. Under pytest, ``tests/conftest.py`` now
moves every sink path and the log directory under a session temporary directory when they fall
inside the repository.

Kind: baseline regression. Environment: local (no network). Layer: logging, through the real
``setup_logging`` with its default settings and the ``set_log_dir`` that ``cli.main()`` calls.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from loguru import logger

from ayder_cli import cli, logging_config
from ayder_cli.log import emit_event, get_logger
from ayder_cli.logging_config import LoggingSettings, get_log_dir, setup_logging

REPO = Path(__file__).resolve().parents[2]
SINK_FILES = ("errors.log", "ayder.log", "trace.jsonl")


def _text(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def test_default_sinks_do_not_write_to_the_repository(monkeypatch, request):
    monkeypatch.chdir(REPO)
    marker = f"log-sink-probe-{uuid.uuid4()}"
    root_handlers = logging.root.handlers[:]
    try:
        setup_logging(LoggingSettings(level="DEBUG", trace_enabled=True))
        get_logger("tool").warning(marker)
        emit_event("tool", marker)
        logger.complete()
    finally:
        logger.remove()
        logging_config._sink_spec = None
        logging_config._configured = False
        logging_config._current_level = "NONE"
        logging.root.handlers[:] = root_handlers

    in_repo = {name: marker in _text(REPO / ".ayder" / "log" / name) for name in SINK_FILES}
    assert in_repo == dict.fromkeys(SINK_FILES, False)
    redirected = request.getfixturevalue("repo_log_redirect") / ".ayder" / "log"
    assert {name: marker in _text(redirected / name) for name in SINK_FILES} == dict.fromkeys(
        SINK_FILES, True
    )


def test_the_log_directory_cli_main_sets_is_not_in_the_repository(monkeypatch):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(logging_config, "_log_dir", logging_config._log_dir)
    cli.set_log_dir(".ayder/log/ayder.log")  # the call cli.main() makes with the default path
    assert not get_log_dir().resolve().is_relative_to(REPO), get_log_dir()
