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


def test_plugin_install_help(env):
    """Baseline regression: `plugin install -h` showed ayder's own help."""
    proc = env.run(f"--config={env.cfg}", "plugin", "install", "-h")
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
    assert "plugin_verb" not in proc.stderr, proc.stderr  # review n3: no internal name


def test_quoted_prompt_after_options_runs_the_prompt(env, installed):
    """Preservation: `-c <file> -w "fix the bug"` takes the one-shot path (the
    dead LLM port gives a connection error) and lists nothing."""
    proc = env.run("-c", str(env.cfg), "-w", "fix the bug")
    assert proc.returncode == 1
    assert "Connection error" in proc.stderr, proc.stderr
    assert not _lists_demo(proc.stdout), proc.stdout


@pytest.mark.parametrize("argv, code, says", [
    (["install-plugin", "{newer}", "--force"], 2, "unrecognized arguments"),
    (["update-plugin", "demo"], 2, "unrecognized arguments"),
    (["uninstall-plugin", "demo"], 2, "unrecognized arguments"),
    (["list-plugins"], 1, "Connection error"),  # a prompt, for a port where nobody listens
], ids=["install-plugin", "update-plugin", "uninstall-plugin", "list-plugins"])
def test_the_commands_from_before_ayder_plugin_do_nothing(env, tmp_path, argv, code, says):
    """Baseline regression: the four commands that `ayder plugin` replaced still
    managed plugins. Now they are words like any other, and no plugin changes."""
    newer = write_plugin(tmp_path / "newer", "demo", version="2.0.0")
    installed = write_plugin(env.global_plugins, "demo")
    record_install(env.global_plugins, "demo", version="1.0.0", source=str(newer))
    proc = env.run("-c", str(env.cfg), *(word.format(newer=newer) for word in argv))
    assert not _lists_demo(proc.stdout), proc.stdout
    assert 'version = "1.0.0"' in (installed / "plugin.toml").read_text()
    assert (proc.returncode, says in proc.stderr) == (code, True), proc.stderr


def test_help_points_to_plugin_help(env):
    """Baseline regression (D4): `ayder -h` never mentioned plugin management."""
    proc = env.run(f"--config={env.cfg}", "-h")
    assert proc.returncode == 0, proc.stderr
    assert "ayder plugin -h" in proc.stdout, proc.stdout


# --- Step 6: code review fixes (n1) ------------------------------------------

def test_words_after_the_command_are_the_commands_own(env, source, installed):
    """Baseline regression (review n1): detection read `--f` after the command
    as ayder's own `--file` and exited 2; it is install's `--force`, as on 8a7d899."""
    proc = env.run(f"--config={env.cfg}", "plugin", "install", str(source), "--f")
    assert proc.returncode == 0, proc.stderr
    assert "Plugin 'demo' v1.0.0 installed." in proc.stdout


def test_a_top_level_option_after_the_verb_is_not_ayders(env, installed):
    """Baseline regression (review n1): `plugin list --version` printed ayder's
    version; after the verb, the option belongs to `list`, which has none."""
    proc = env.run(f"--config={env.cfg}", "plugin", "list", "--version")
    assert proc.returncode == 2, proc.stdout
    assert "--version" in proc.stderr, proc.stderr


# -- ayder plugin disable / enable (2.5.13 plugin-disable plan, step 2) --------


def test_list_marks_a_disabled_plugin(env, installed, source):
    """Baseline regression: a disabled plugin listed like any other."""
    write_plugin(env.global_plugins, "other")
    record_install(env.global_plugins, "other", version="1.0.0", source=str(source))
    record_install(env.global_plugins, "demo", version="1.0.0", source=str(source), disabled=True)
    proc = env.run("plugin", "list")
    assert proc.returncode == 0, proc.stderr
    demo = next(line for line in proc.stdout.splitlines() if " demo " in line)
    other = next(line for line in proc.stdout.splitlines() if " other " in line)
    assert demo.endswith(" (disabled)")
    assert not other.endswith("(disabled)")


def test_disable_then_enable(env, installed):
    """New interface: the verbs, their messages, and what list shows."""
    proc = env.run("plugin", "disable", "demo")
    assert proc.returncode == 0, proc.stderr
    assert "Plugin 'demo' disabled. It is not loaded from the next start of ayder." in proc.stdout
    assert "(disabled)" in env.run("plugin", "list").stdout

    again = env.run("plugin", "disable", "demo")
    assert "Plugin 'demo' is already disabled." in again.stdout

    proc = env.run("plugin", "enable", "demo")
    assert proc.returncode == 0, proc.stderr
    assert "Plugin 'demo' enabled. It is loaded from the next start of ayder." in proc.stdout
    assert "(disabled)" not in env.run("plugin", "list").stdout
    assert "Plugin 'demo' is already enabled." in env.run("plugin", "enable", "demo").stdout


def test_disabling_an_unknown_plugin_fails(env):
    """New interface."""
    proc = env.run("plugin", "disable", "nope")
    assert proc.returncode == 1
    assert "Error: Plugin 'nope' not found" in proc.stderr


def test_plugin_help_lists_disable_and_enable(env):
    """New interface."""
    proc = env.run("plugin", "-h")
    assert proc.returncode == 0, proc.stderr
    assert "disable" in proc.stdout and "enable" in proc.stdout
