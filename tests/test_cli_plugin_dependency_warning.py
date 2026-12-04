"""The one-shot CLI names missing plugin dependencies on stderr (2.5.12 G11.2).

Every one-shot mode (a prompt, --file, --stdin, --implement, --implement-all)
runs ``cli_runner._run_loop`` once. A real runtime from ``create_runtime`` is
used, with fixture plugins installed as global plugins and a scripted provider,
so no network is used (environment: local-faked).
"""
from __future__ import annotations

from unittest.mock import patch

from ayder_cli.application.runtime_factory import create_runtime
from ayder_cli.cli_runner import _run_loop
from ayder_cli.core.config import Config
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.tools.plugin_fixtures import record_install

ABSENT = "ayder-test-absent-dist"
SOURCE = "https://github.com/ayder/ayder-plugins/lazy"


def _run(tmp_path) -> int:
    rt = create_runtime(config=Config(tool_tags=["core", "lazy"]), project_root=str(tmp_path))
    rt.llm_provider = ScriptedProvider([chunk(content="done")])
    with patch("ayder_cli.cli_runner.create_runtime", return_value=rt):
        return _run_loop("hi", permissions={"r"})


def test_a_missing_dependency_is_named_on_stderr(install_global_plugins, tmp_path, capsys):
    """Baseline regression: the one-shot CLI said nothing, and a plugin tool
    then failed mid-turn."""
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={ABSENT: ">=1"}))
    record_install(tmp_path / "global-plugins", "lazy", version="1.0.0",
                   source=SOURCE, source_type="github")

    assert _run(tmp_path) == 0

    out, err = capsys.readouterr()
    assert err.count("Plugin dependencies missing from ayder's environment") == 1, err
    assert "- lazy: ayder-test-absent-dist>=1 (not installed)" in err
    assert f"Fix: `ayder plugin install {SOURCE} --force`" in err
    assert "done" in out
    assert "Plugin dependencies" not in out and ABSENT not in out, out


def test_satisfied_dependencies_print_nothing(install_global_plugins, tmp_path, capsys):
    """Preservation: with every dependency present, stderr gets no plugin line."""
    install_global_plugins(dict(name="lazy", tags=("lazy",), dependencies={"pytest": ">=1"}))

    assert _run(tmp_path) == 0

    out, err = capsys.readouterr()
    assert "Plugin dependencies" not in err, err
    assert "done" in out
