"""Project agent commands and positional argument handling."""

import sys
from unittest.mock import patch

import pytest

from ayder_cli import cli
from ayder_cli.core import config
from ayder_cli.providers import provider_orchestrator
from tests.agents.test_catalog import CONFIG
from tests.cli_harness import make_cli_env, process_hook_isolation
from tests.tui.test_agent_visibility import CASES, check_pair, owner_pair, setup_case
from tests.conversations import history
from tests.loops.turn_fakes import ScriptedProvider, chunk


def turn(env, monkeypatch, provider, *args, child=None, profiles=None):
    with (
        process_hook_isolation(),
        monkeypatch.context() as mp,
        patch.object(cli, "setup_logging"),
        patch.object(cli, "set_log_dir"),
        patch.object(
            provider_orchestrator,
            "create",
            return_value=provider,
            side_effect=[provider, child] if child else None,
        ) as factory,
    ):
        mp.chdir(env.work)
        mp.setenv("HOME", str(env.home))
        mp.setattr(config, "CONFIG_PATH", env.cfg)
        mp.setattr(config, "CONFIG_DIR", env.cfg.parent)
        mp.setattr(sys, "argv", ["ayder", "-c", str(env.cfg), *args])
        with pytest.raises(SystemExit) as exc:
            cli.main()
    if profiles is not None:
        profiles.extend(call.args[0].provider for call in factory.call_args_list)
    return exc.value.code


def runtimes(monkeypatch):
    """The runtimes a turn makes for the session, in order."""
    from ayder_cli import cli_runner

    made = []
    factory = cli_runner.create_runtime

    def capture(**kwargs):
        made.append(factory(**kwargs))
        return made[-1]

    monkeypatch.setattr(cli_runner, "create_runtime", capture)
    return made


def test_turn_restores_process_hooks(tmp_path, monkeypatch, default_sigint_handler):
    """Inspect state before fixture teardown so worker order cannot hide a leak."""
    import signal

    from ayder_cli import diagnostics

    def state():
        return {
            "excepthook": sys.excepthook,
            "SIGINT": signal.getsignal(signal.SIGINT),
            "SIGTERM": signal.getsignal(signal.SIGTERM),
            "hooks_installed": diagnostics._hooks_installed,
            "signals_installed": diagnostics._signals_installed,
        }

    before = state()
    provider = ScriptedProvider([chunk("ok")])
    assert turn(make_cli_env(tmp_path), monkeypatch, provider, "hello") == 0
    assert state() == before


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


def test_removed_agent_flag(tmp_path, monkeypatch, capsys):
    env = make_cli_env(tmp_path)
    provider = ScriptedProvider([chunk("ok")])
    assert turn(env, monkeypatch, provider, "--agent", "ping") == 2
    assert "--agent" in capsys.readouterr().err and not provider.calls
    proc = env.run("--agent", "agent", "list")
    assert proc.returncode == 2 and "--agent" in proc.stderr
    assert "--agent" not in env.run("--help").stdout
    assert env.run("agent", "-h").returncode == 0


@pytest.mark.parametrize("case", CASES)
def test_one_shot_agent_visibility(tmp_path, monkeypatch, case):
    env = setup_case(tmp_path, monkeypatch, case)
    made = runtimes(monkeypatch)
    provider = ScriptedProvider([chunk("ok")])
    flags = []
    if case == "custom":
        (env.work / "custom.txt").write_text("CUSTOM_872")
        flags = ["--system-prompt", "custom.txt"]
    assert turn(env, monkeypatch, provider, *flags, "hello") == 0
    prompt, schemas = provider.requests[0][0]["content"], provider.schemas[0]
    check_pair(prompt, schemas, True)
    [rt] = made
    assert owner_pair(rt, rt.tool_registry, rt.tool_tags) == (prompt, schemas)
    if case == "custom":
        assert prompt.startswith("CUSTOM_872")


def test_one_shot_empty_registry_offers_pair(tmp_path, monkeypatch):
    env = setup_case(tmp_path, monkeypatch, "empty")
    provider = ScriptedProvider([chunk("ok")])
    made = runtimes(monkeypatch)
    assert turn(env, monkeypatch, provider, "hello") == 0
    assert {"agent", "create_agent"} <= set(made[0].tool_registry.get_registered_tools())
    check_pair(provider.requests[0][0]["content"], provider.schemas[0], True)


@pytest.mark.parametrize("flags", [("--implement", "1"), ("--implement-all",)])
def test_task_offers_agent_without_files(tmp_path, monkeypatch, flags):
    from ayder_cli.prompts import (
        STANDARD_SYSTEM_PROMPT,
        TASK_EXECUTION_ALL_PROMPT_TEMPLATE,
        TASK_EXECUTION_PROMPT_TEMPLATE,
    )

    env = setup_case(tmp_path, monkeypatch, "empty")
    task = ".ayder/tasks/TASK-001-test.md"
    (env.work / task).parent.mkdir(parents=True)
    (env.work / task).write_text("# Test\n")
    provider = ScriptedProvider([chunk("ok")])
    assert turn(env, monkeypatch, provider, *flags) == 0
    system, user = provider.requests[0][:2]
    check_pair(system["content"], provider.schemas[0], True)
    assert system["content"].startswith(STANDARD_SYSTEM_PROMPT)
    expected = (
        TASK_EXECUTION_ALL_PROMPT_TEMPLATE
        if len(flags) == 1
        else TASK_EXECUTION_PROMPT_TEMPLATE.format(task_path=task)
    )
    assert user["content"] == expected


def test_one_shot_provider_block_lasts_through_retry(tmp_path, monkeypatch):
    from tests.agents.test_integration import CALL_A, WAIT_A, calls, role

    env = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    main = ScriptedProvider(
        [calls(CALL_A)], [calls(WAIT_A)], [calls(CALL_A)], [chunk("ack")]
    )
    child = ScriptedProvider([RuntimeError("auth 401")])
    assert turn(env, monkeypatch, main, "-r", "inspect", child=child) == 0
    assert child.calls == 1
    assert "auth 401" in main.requests[-1][-1]["content"]


@pytest.mark.parametrize(
    "args", [("inspect",), ("--implement", "1"), ("--implement-all",)]
)
@pytest.mark.parametrize("full", [False, True])
def test_one_shot_agent_permissions(tmp_path, monkeypatch, args, full):
    from ayder_cli.prompts import agent_permission_block
    from tests.agents.test_integration import (
        CALL_A,
        WAIT_A,
        DENIAL,
        calls,
        role,
        tool_results,
        write,
    )

    env = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    task = env.work / ".ayder/tasks/TASK-001-test.md"
    task.parent.mkdir(parents=True)
    task.write_text("# Test\n")
    main = ScriptedProvider([calls(CALL_A)], [calls(WAIT_A)], [chunk("ack")])
    child = ScriptedProvider([calls(write("child"))], [chunk("review complete")])
    options = ["-r", "-w", "-x", "--http"] if full else ["-r"]
    assert turn(env, monkeypatch, main, *options, *args, child=child) == 0
    restricted = agent_permission_block(["readOnly", "noExecute", "noHttp"])
    assert restricted and (restricted in child.requests[0][0]["content"]) is not full
    assert (tool_results(child) == [DENIAL]) is not full
    path = env.work / "child"
    if full:
        assert path.read_text() == "mark"
    else:
        assert not path.exists()


def test_one_shot_main_still_approves(tmp_path, monkeypatch):
    from tests.agents.test_integration import calls, write

    env = setup_case(tmp_path, monkeypatch, "default")
    main = ScriptedProvider([calls(write("main"))], [chunk("ack")])
    assert turn(env, monkeypatch, main, "-r", "inspect") == 0
    assert (env.work / "main").read_text() == "mark"


def test_agent_list_toml_position(tmp_path):
    from tests.agents.test_catalog import agent_files
    from tests.agents.test_definition import BAD_TOML

    env = make_cli_env(tmp_path)
    agent_files(env.work, bad=BAD_TOML)
    proc = env.run("-c", str(env.cfg), "agent", "list")
    assert proc.returncode == 0
    assert "bad.md" in proc.stdout and "line 4" in proc.stdout
    assert "Invalid value" in proc.stdout and "PRIVATE" not in proc.stdout


def test_create_then_call_one_batch(tmp_path, monkeypatch, install_global_plugins):
    from ayder_cli.agents.tool import CREATE_AGENT_TOOL_DEFINITION
    from tests.agents.test_integration import (
        CALL_A,
        CREATION,
        WAIT_A,
        calls,
        offered,
        tool_results,
    )

    install_global_plugins()
    env = setup_case(tmp_path, monkeypatch, "default")
    fields = CREATION | dict(provider="remote", model="M-unknown", tools=["*"])
    main = ScriptedProvider(
        [calls(("create_agent", fields), CALL_A)], [calls(WAIT_A)], [chunk("ack")]
    )
    child = ScriptedProvider([chunk("review complete")])
    profiles = []
    assert (
        turn(env, monkeypatch, main, "-r", "inspect", child=child, profiles=profiles)
        == 0
    )
    assert len(child.requests) == 1
    assert profiles == ["local", "remote"] and child.models == ["M-unknown"]
    created, dispatched = tool_results(main)
    assert created and "run #1" in dispatched
    schema = next(
        s["function"]["parameters"]
        for s in main.schemas[0]
        if s["function"]["name"] == "create_agent"
    )
    assert set(schema["required"]) == set(CREATION)
    assert set(schema["properties"]) == set(CREATION) | {
        "provider",
        "model",
        "tools",
        "deny_tools",
        "context",
        "save",
        "replace",
        "task",
    }
    messages = child.requests[0]
    assert "ROLE_A" in messages[0]["content"]
    assert [m["content"] for m in messages if m["role"] == "user"] == ["inspect"]
    assert "create_agent" not in offered(child)
    assert CREATE_AGENT_TOOL_DEFINITION.system_prompt not in messages[0]["content"]


def test_one_shot_create_save(tmp_path, monkeypatch):
    import json

    from ayder_cli.agents.definition import AgentDefinition
    from tests.agents.test_integration import CREATION, calls, tool_results

    env = setup_case(tmp_path, monkeypatch, "default")
    main = ScriptedProvider(
        [calls(("create_agent", CREATION | {"save": True}))],
        [calls(("agent", {"action": "list"}))],
        [chunk("ack")],
    )
    assert turn(env, monkeypatch, main, "-r", "inspect") == 0
    path = env.work / ".ayder/agents/a.md"
    assert path.is_file()
    assert AgentDefinition.parse(path.name, path.read_text()) == AgentDefinition(
        **CREATION
    )
    rows = json.loads(tool_results(main, 2)[-1])["agents"]
    assert any(r["name"] == "a" and r["source"] == "project" for r in rows)


def resume_cli(sid):
    with (
        process_hook_isolation(),
        patch.object(sys, "argv", ["ayder", "--resume", sid]),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch.object(cli, "setup_logging"),
        patch.object(cli, "set_log_dir"),
    ):
        cli.main()


def test_resume_passes_agent_state(tmp_path, monkeypatch):
    from tests.core.test_session import AGENT_RECORD, DEFINITION, session_file

    env = setup_case(tmp_path, monkeypatch, "tag")
    path = session_file(env.work, agent_contexts=[AGENT_RECORD], session_agents=[DEFINITION])
    with patch("ayder_cli.tui.run_tui") as launch:
        resume_cli(path.stem)
    opts = launch.call_args.kwargs
    assert opts.get("agent_contexts") and opts.get("session_agents")
    assert history(opts["agent_contexts"][0]) == AGENT_RECORD["messages"]
    assert opts["session_agents"][0].name == "a"


def test_resume_rejects_bad_agent_section(tmp_path, monkeypatch, capsys):
    from tests.core.test_session import AGENT_RECORD, session_file

    env = setup_case(tmp_path, monkeypatch, "tag")
    path = session_file(env.work, agent_contexts=[AGENT_RECORD, AGENT_RECORD])
    original = path.read_bytes()
    with patch("ayder_cli.tui.run_tui") as launch, pytest.raises(SystemExit) as exc:
        resume_cli(path.stem)
    assert exc.value.code == 1 and "agent_contexts" in capsys.readouterr().err
    assert path.read_bytes() == original
    launch.assert_not_called()


def test_one_shot_kept_call_writes_no_session(tmp_path, monkeypatch, install_global_plugins):
    from tests.agents.test_integration import (
        CALL_A, KEPT, WAIT_A, calls, context_id, role, tool_results,
    )

    install_global_plugins()
    env = setup_case(tmp_path, monkeypatch, "tag")
    role(env.work / ".ayder/agents", KEPT)
    main = ScriptedProvider([calls(CALL_A)], [calls(WAIT_A)], [chunk("ack")])
    child = ScriptedProvider([chunk("done")])
    assert turn(env, monkeypatch, main, "-r", "inspect", child=child) == 0
    key = context_id(tool_results(main)[0])
    assert key in tool_results(main, 2)[-1]
    assert not list((env.work / ".ayder/sessions").glob("*.json"))



def test_resume_duplicate_context_branch(tmp_path, monkeypatch, capsys):
    from tests.core.test_session import AGENT_RECORD, session_file

    env = setup_case(tmp_path, monkeypatch, "tag")
    other = dict(AGENT_RECORD, id="2345-bcde")
    path = session_file(env.work, agent_contexts=[AGENT_RECORD, other])
    original = path.read_bytes()
    with patch("ayder_cli.tui.run_tui") as launch, pytest.raises(SystemExit) as exc:
        resume_cli(path.stem)
    error = capsys.readouterr().err
    assert exc.value.code == 1
    assert all(part in error for part in ("agent_contexts", "1234-abcd", "2345-bcde", "agent/x"))
    assert path.read_bytes() == original
    launch.assert_not_called()


def test_one_shot_keeps_workspace_prompt_and_refusal(tmp_path, monkeypatch):
    from ayder_cli.prompts import ENVIRONMENT_PROMPT, ONE_SHOT_READING_RULE
    from tests.agents.test_integration import CALL_A, WAIT_A, calls, role, tool_results

    env = setup_case(tmp_path, monkeypatch, "default")
    role(env.work / ".ayder/agents")
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    read = ("read_file", {"file_path": str(outside)})
    main = ScriptedProvider(
        [calls(read)], [calls(CALL_A)], [calls(WAIT_A)], [chunk("done")]
    )
    child = ScriptedProvider([calls(read)], [chunk("review complete")])
    assert turn(env, monkeypatch, main, "inspect", child=child) == 0
    assert ONE_SHOT_READING_RULE.strip()
    for provider in (main, child):
        prompt = provider.requests[0][0]["content"]
        refusal = tool_results(provider)[0]
        assert ENVIRONMENT_PROMPT.split("{")[0] in prompt
        assert ONE_SHOT_READING_RULE in prompt
        assert "Security Error" in refusal and str(outside) in refusal
        assert "/addir" not in prompt and "/addir" not in refusal


@pytest.mark.parametrize("bad", [None, 7, "/tmp", {}, [False], ["/tmp", "relative"]])
def test_bad_added_directories_refuse_resume(tmp_path, monkeypatch, capsys, bad):
    from tests.core.test_session import session_file

    env = setup_case(tmp_path, monkeypatch, "tag")
    path = session_file(env.work, added_directories=bad)
    before = path.read_bytes()
    with patch("ayder_cli.tui.run_tui") as launch:
        status = 0
        try:
            resume_cli(path.stem)
        except SystemExit as exc:
            status = exc.code
    assert status == 1 and "added_directories" in capsys.readouterr().err
    assert path.read_bytes() == before
    launch.assert_not_called()


def test_list_sources(tmp_path):
    from tests.agents.test_catalog import agent_files

    env = make_cli_env(tmp_path)
    env.cfg.write_text(CONFIG)
    agent_files(env.home, shared="HIDDEN", reviewer="PRIVATE", broken="---\n")
    agent_files(env.work, shared="PROJECT")

    def listing():
        proc = env.run("-c", str(env.cfg), "agent", "list")
        assert proc.returncode == 0
        assert "HIDDEN" not in proc.stdout and "PRIVATE" not in proc.stdout
        return proc.stdout.splitlines()

    lines = listing()
    for name, source in [("shared", "project"), ("reviewer", "user"), ("broken.md", "user")]:
        matches = [line for line in lines if line.startswith(name)]
        assert len(matches) == 1 and matches[0].endswith(source)
    home = env.home / ".ayder/agents"
    home.rename(home.with_name("old"))
    home.touch()
    lines = listing()
    assert sum("~/.ayder/agents" in line for line in lines) == 1
    assert any(line.startswith("shared") and line.endswith("project") for line in lines)


def test_empty_project_create_and_call(tmp_path, monkeypatch, install_global_plugins):
    from tests.agents.test_integration import (
        CALL_A, CREATION, WAIT_A, calls, offered, tool_results,
    )
    from tests.tools.test_skill_catalog_and_filter import _packaged

    install_global_plugins()
    _packaged()
    env = setup_case(tmp_path, monkeypatch, "empty")
    made = runtimes(monkeypatch)
    env.cfg.write_text(env.cfg.read_text().replace('["core","metadata"]', '["metadata"]'))
    main = ScriptedProvider(
        [calls(("create_agent", CREATION), CALL_A)], [calls(WAIT_A)], [chunk("ack")]
    )
    child = ScriptedProvider([chunk("review complete")])
    status = turn(env, monkeypatch, main, "inspect", child=child)
    prompt, schemas = main.requests[0][0]["content"], main.schemas[0]
    check_pair(prompt, schemas, True)
    [rt] = made
    assert owner_pair(rt, rt.tool_registry, rt.tool_tags) == (prompt, schemas)
    assert not {"bash", "read_file", "skill"} & offered(main)
    assert "### Skills" not in main.requests[0][0]["content"]
    assert status == 0
    created, dispatched = tool_results(main)
    assert created and "run #1" in dispatched
    assert "review complete" in tool_results(main, 2)[-1]
    check_pair(child.requests[0][0]["content"], child.schemas[0], False)
