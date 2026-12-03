"""The test suite never writes to the repository's log files (2.5.11 spec S7).

Fifteen tests run the real ``cli.main()``, which installs the error sink at the configured path:
``.ayder/log/errors.log``, relative to the working directory, which is the repository. The sink
outlived those tests, and later ones logged warnings into the repository's own error log. Under
pytest, ``tests/conftest.py`` now redirects every sink path inside the repository to a session
temporary directory.

Kind: baseline regression. Environment: local (no network). Layer: logging, through the real
``setup_logging`` with its default settings.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from loguru import logger

from ayder_cli import logging_config
from ayder_cli.log import get_logger
from ayder_cli.logging_config import LoggingSettings, setup_logging

REPO = Path(__file__).resolve().parents[2]


def test_a_default_error_sink_does_not_write_to_the_repository(monkeypatch, request):
    monkeypatch.chdir(REPO)
    marker = f"log-sink-probe-{uuid.uuid4()}"
    repo_log = REPO / ".ayder" / "log" / "errors.log"
    root_handlers = logging.root.handlers[:]
    try:
        setup_logging(LoggingSettings())
        get_logger("tool").warning(marker)
        logger.complete()
    finally:
        logger.remove()
        logging_config._sink_spec = None
        logging_config._configured = False
        logging_config._current_level = "NONE"
        logging.root.handlers[:] = root_handlers

    assert not repo_log.exists() or marker not in repo_log.read_text(errors="replace")
    redirected = request.getfixturevalue("repo_log_redirect") / ".ayder" / "log" / "errors.log"
    assert marker in redirected.read_text()
