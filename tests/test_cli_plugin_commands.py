"""`ayder plugin install|uninstall|update|list`, found after options (2.5.12 G11.3).

Each row runs ``main()`` in a fresh interpreter (``tests/cli_harness.py``) with
HOME, the working directory and the config under tmp_path, and observes stdout,
stderr, the exit code and the plugin folders on disk. Plugins to install are
local folders. No network (environment: local-faked).
"""
from __future__ import annotations

import re

import pytest

from tests.cli_harness import CliEnv, make_cli_env
from tests.tools.plugin_fixtures import record_install, write_plugin


@pytest.fixture
def env(tmp_path) -> CliEnv:
    return make_cli_env(tmp_path)


@pytest.fixture
def source(tmp_path):
    """A local plugin folder ``demo`` v1.0.0 to install from."""
    return write_plugin(tmp_path / "src", "demo")


@pytest.fixture
def installed(env, source):
    """``demo`` already installed globally from ``source``, as an install leaves it."""
    write_plugin(env.global_plugins, "demo")
    record_install(env.global_plugins, "demo", version="1.0.0", source=str(source))
    return env.global_plugins / "demo"


def _lists_demo(stdout: str) -> bool:
    return re.search(r"^\s+demo\s+v1\.0\.0\s+\(global: ", stdout, re.MULTILINE) is not None


def test_plugin_install_after_config_option(env, source):
    """Baseline regression: `-c <file> plugin install` exited 2 ("unrecognized arguments")."""
    proc = env.run("-c", str(env.cfg), "plugin", "install", str(source))
    assert proc.returncode == 0, proc.stderr
    assert "Plugin 'demo' v1.0.0 installed." in proc.stdout
    assert (env.global_plugins / "demo" / "plugin.toml").is_file()


@pytest.mark.parametrize(
    "options",
    [[], ["--name", "me"], ["--logging-level", "DEBUG"]],
    ids=["config", "config+name", "config+logging-level"],
)
def test_plugin_list_after_options(env, installed, options):
    """Baseline regression: `plugin list` after an option that takes a value
    exited 2 ("unrecognized arguments")."""
    proc = env.run("-c", str(env.cfg), *options, "plugin", "list")
    assert proc.returncode == 0, proc.stderr
    assert _lists_demo(proc.stdout), proc.stdout


def test_plugin_update_after_config_option(env, installed):
    """Baseline regression: `-c <file> plugin update demo` exited 2."""
    proc = env.run("-c", str(env.cfg), "plugin", "update", "demo")
    assert proc.returncode == 0, proc.stderr
    assert "Updated: demo" in proc.stdout


def test_plugin_uninstall_after_config_option(env, installed):
    """Baseline regression: `-c <file> plugin uninstall demo` exited 2."""
    proc = env.run("-c", str(env.cfg), "plugin", "uninstall", "demo")
    assert proc.returncode == 0, proc.stderr
    assert "Plugin 'demo' uninstalled." in proc.stdout
    assert not installed.exists()


def test_old_list_command_after_config_option(env, installed):
    """Baseline regression: `-c <file> list-plugins` sent "list-plugins" to the
    model as a prompt (exit 1, connection error)."""
    proc = env.run("-c", str(env.cfg), "list-plugins")
    assert proc.returncode == 0, proc.stderr
    assert _lists_demo(proc.stdout), proc.stdout


def test_plugin_install_help(env):
    """Baseline regression: `plugin install -h` showed ayder's own help."""
    proc = env.run("plugin", "install", "-h")
    assert proc.returncode == 0, proc.stderr
    assert "--project" in proc.stdout
    assert "--force" in proc.stdout


def test_plugin_without_verb_is_a_usage_error(env):
    """Baseline regression (D7): `ayder plugin` sent "plugin" to the model
    (exit 1, connection error). The verb is required."""
    proc = env.run("-c", str(env.cfg), "plugin")
    assert proc.returncode == 2, proc.stderr
    for verb in ("install", "uninstall", "update", "list"):
        assert verb in proc.stderr, proc.stderr


def test_old_list_command_after_config_equals(env, installed):
    """Preservation: `--config=<file> list-plugins` lists, as before."""
    proc = env.run(f"--config={env.cfg}", "list-plugins")
    assert proc.returncode == 0, proc.stderr
    assert _lists_demo(proc.stdout), proc.stdout


def test_quoted_prompt_after_options_runs_the_prompt(env, installed):
    """Preservation: `-c <file> -w "fix the bug"` takes the one-shot path (the
    dead LLM port gives a connection error) and lists nothing."""
    proc = env.run("-c", str(env.cfg), "-w", "fix the bug")
    assert proc.returncode == 1
    assert "Connection error" in proc.stderr, proc.stderr
    assert not _lists_demo(proc.stdout), proc.stdout
