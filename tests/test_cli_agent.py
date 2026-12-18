"""Project agent commands and positional argument handling."""

import sys
from unittest.mock import patch

import pytest

from ayder_cli import cli
from ayder_cli.core import config
from ayder_cli.providers import provider_orchestrator
from tests.agents.test_catalog import CONFIG
from tests.cli_harness import make_cli_env
from tests.loops.turn_fakes import ScriptedProvider, chunk


def turn(env, monkeypatch, provider, *args):
    monkeypatch.chdir(env.work)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setattr(config, "CONFIG_PATH", env.cfg)
    monkeypatch.setattr(config, "CONFIG_DIR", env.cfg.parent)
    monkeypatch.setattr(sys, "argv", ["ayder", "-c", str(env.cfg), *args])
    with (
        patch.object(provider_orchestrator, "create", return_value=provider),
        pytest.raises(SystemExit) as exc,
    ):
        cli.main()
    return exc.value.code


def test_help_points_to_agent_help(tmp_path):
    proc = make_cli_env(tmp_path).run("-h")
    assert proc.returncode == 0
    assert "ayder agent -h" in proc.stdout and "ayder plugin -h" in proc.stdout


def test_agent_requires_verb(tmp_path, monkeypatch, capsys):
    provider = ScriptedProvider([chunk("ok")])
    assert turn(make_cli_env(tmp_path), monkeypatch, provider, "agent") == 2
    assert "usage:" in capsys.readouterr().err and provider.calls == 0


def test_agent_word_is_an_option_value_or_prompt(tmp_path, monkeypatch):
    env = make_cli_env(tmp_path)
    provider = ScriptedProvider([chunk("ok")])
    assert turn(env, monkeypatch, provider, "--name", "agent", "agent list") == 0
    assert provider.calls == 1
    assert [m["content"] for m in provider.requests[0] if m["role"] == "user"] == [
        "agent list"
    ]
    (env.work / "agent").write_bytes(env.cfg.read_bytes())
    proc = env.run("-c", "agent", "plugin", "list")
    assert proc.returncode == 0 and "No plugins installed" in proc.stdout


def test_agent_list(tmp_path):
    env = make_cli_env(tmp_path)
    (env.home / ".ayder").mkdir()
    (env.home / ".ayder/config.toml").write_bytes(env.cfg.read_bytes())
    (tmp_path / "alt.toml").write_text(CONFIG)
    folder = env.work / ".ayder/agents"
    folder.mkdir(parents=True)
    (folder / "r.md").write_text(
        '---\ndescription="Review"\nprovider="remote"\n---\nPRIVATE'
    )
    (folder / "plain.md").write_text("SECRET")
    (folder / "broken.md").write_text('---\nprovider="ghost"\n---')
    proc = env.run("-c", "../alt.toml", "agent", "list")
    assert proc.returncode == 0, proc.stderr
    assert "r | Review | remote | R" in proc.stdout
    assert "plain | (no description) | local | L" in proc.stdout
    assert "broken.md" in proc.stdout and "ghost" in proc.stdout
    assert "PRIVATE" not in proc.stdout and "SECRET" not in proc.stdout
    assert "Discovered" not in proc.stderr + env.log_text


@pytest.mark.parametrize("folder", [".ayder", ".ayder/agents"])
def test_agent_list_folder_problem(tmp_path, folder):
    env = make_cli_env(tmp_path)
    link = env.work / folder
    link.parent.mkdir(exist_ok=True)
    target = tmp_path / "outside"
    entries = target / "agents" if folder == ".ayder" else target
    entries.mkdir(parents=True)
    (entries / "sentinel.md").write_text("PRIVATE")
    link.symlink_to(target)
    proc = env.run("-c", str(env.cfg), "agent", "list")
    assert proc.returncode == 0
    output = proc.stdout + proc.stderr
    assert output.count(folder + ": outside project") == 1
    assert (
        "sentinel" not in output and "PRIVATE" not in output and "import" not in output
    )


def test_agent_flag_empty_hint(tmp_path, monkeypatch, capsys):
    env = make_cli_env(tmp_path)
    with env.cfg.open("a") as f:
        f.write("\n[agents.reviewer]\n")
    provider = ScriptedProvider([chunk("pong")])
    assert turn(env, monkeypatch, provider, "--agent", "ping") == 0
    assert "ayder agent import" in capsys.readouterr().err
    folder = env.work / ".ayder/agents"
    folder.mkdir(parents=True)
    (folder / "bad.md").write_text("---\n")
    assert turn(env, monkeypatch, provider, "--agent", "ping") == 0
    assert "ayder agent import" not in capsys.readouterr().err
    assert "bad.md" in env.run("-c", str(env.cfg), "agent", "list").stdout
