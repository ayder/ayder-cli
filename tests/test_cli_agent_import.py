"""The importer reads raw config and confines writes to the selected root."""

from dataclasses import replace

import pytest

from ayder_cli.agents.definition import AgentDefinition, split_header
from tests.agents.test_catalog import CONFIG
from tests.cli_harness import make_cli_env
from tests.tools.plugin_fixtures import write_plugin


def setup(tmp_path, tables="", base=CONFIG):
    env = make_cli_env(tmp_path)
    cfg = env.home / ".ayder/config.toml"
    cfg.parent.mkdir()
    cfg.write_text("# keep this comment\n" + base + tables)
    return env, env.work / ".ayder/agents"


def run(env, *args, code=0, options=()):
    return checked_import(env, "--project", *args, code=code, options=options)


def checked_import(env, *args, code=0, options=()):
    paths = [env.home / ".ayder/config.toml", env.cfg]
    before = [p.read_bytes() for p in paths]
    p = env.run(*options, "agent", "import", *args)
    assert before == [p.read_bytes() for p in paths]
    assert p.returncode == code, p.stdout + p.stderr
    return p.stdout + p.stderr


def read(folder, name):
    path = folder / f"{name}.md"
    text = path.read_text()
    assert "tools" not in split_header(text)[0]
    return AgentDefinition.parse(path.name, text)


@pytest.mark.parametrize("key", ["base_url", "api_key", "driver"])
def test_import_mixed_fleet(tmp_path, key):
    env, folder = setup(
        tmp_path,
        f"""
[agents.a]
provider="remote"
model="M"
system_prompt="---\\nA"
temperature=0.2
max_output_tokens=256
thinking=false
[agents.b]
skills=["review"]
num_ctx=65536
max_context_tokens=8192
max_iterations=7
reasoning_effort="default"
[agents.c]
system_prompt="C"
[agents.d]
{key}="SECRET"
""",
    )
    out = run(env, code=1)
    assert "d" in out and key in out and "SECRET" not in out
    assert sorted(p.name for p in folder.iterdir()) == ["a.md", "b.md", "c.md"]
    a, b, c = [read(folder, k) for k in "abc"]
    assert a.provider == "remote" and a.system_prompt == "---\nA"
    assert a.overrides() == dict(
        model="M",
        temperature=0.2,
        max_output_tokens=256,
        think=False,
        reasoning_effort=None,
    )
    assert b.skills == ["review"] and b.max_iterations == 7
    assert b.overrides() == dict(max_context_tokens=8192, reasoning_effort=None)
    assert c == AgentDefinition(name="c", system_prompt="C")


def test_import_selected_names_and_config(tmp_path):
    env, folder = setup(tmp_path, "[agents.home_agent]\n")
    env.cfg.write_text(CONFIG + '[agents.a]\nname="wrong"\n[agents.b]\n[agents.c]\n')
    assert "a.md" in run(env, "a", options=("-c", "../config.toml"))
    assert read(folder, "a").name == "a" and len(list(folder.iterdir())) == 1
    assert "b.md" in run(env, "b", "c", options=("--config=../config.toml",))
    assert "ghost" in run(env, "ghost", code=1)
    assert sorted(p.stem for p in folder.iterdir()) == list("abc")


@pytest.mark.parametrize("base", [CONFIG, CONFIG + "[agents]\n", ""])
def test_import_empty_and_unversioned(tmp_path, base):
    env, folder = setup(tmp_path, base=base)
    assert "nothing to import" in run(env).lower()
    assert not folder.exists()
    assert sorted(p.name for p in (env.home / ".ayder").iterdir()) == ["config.toml"]


def test_import_skip_then_force(tmp_path):
    env, folder = setup(tmp_path, '[agents.a]\nsystem_prompt="new"')
    folder.mkdir(parents=True)
    path = folder / "a.md"
    path.write_text("OLD")
    assert "skip" in run(env, "a").lower() and path.read_text() == "OLD"
    run(env, "a", "--force")
    assert read(folder, "a").system_prompt == "new"


@pytest.mark.parametrize("tables", ["", "[agents]"])
def test_import_missing_name_without_table(tmp_path, tables):
    env, folder = setup(tmp_path, tables)
    assert "x" in run(env, "x", code=1) and not folder.exists()


@pytest.mark.parametrize("flags", [(), ("--force",)])
def test_import_invalid_stem(tmp_path, flags):
    env, folder = setup(tmp_path, '[agents."bad.name"]\n[agents."../out"]\n[agents.a]')
    out = run(env, *flags, code=1)
    assert "bad.name" in out and "../out" in out
    assert (
        list(folder.iterdir()) == [folder / "a.md"]
        and not (folder.parent / "out.md").exists()
    )


def test_import_skip_precedes_forbidden_keys(tmp_path):
    env, folder = setup(tmp_path, '[agents.d]\nbase_url="https://private.invalid"')
    folder.mkdir(parents=True)
    path = folder / "d.md"
    path.write_text("OLD")
    out = run(env, "d")
    assert (
        "skip" in out.lower()
        and "private.invalid" not in out
        and path.read_text() == "OLD"
    )
    out = run(env, "d", "--force", code=1)
    assert (
        "base_url" in out and "private.invalid" not in out and path.read_text() == "OLD"
    )


def test_import_unknown_provider_warns(tmp_path):
    env, folder = setup(tmp_path, '[agents.a]\nprovider="ghost"')
    assert "warn" in run(env, "a").lower()
    assert read(folder, "a").provider == "ghost"
    assert "ghost" in env.run("agent", "list").stdout


@pytest.mark.parametrize("link", [".ayder", ".ayder/agents", "roles"])
def test_import_confined(tmp_path, link):
    env, folder = setup(tmp_path, "[agents.a]")
    if link == "roles":
        roles = env.work / "roles"
        roles.mkdir()
        folder.parent.mkdir()
        folder.symlink_to(roles)
        run(env, "a")
        assert (roles / "a.md").is_file()
        return
    outside = tmp_path / "outside"
    outside.mkdir()
    src = env.work / link
    src.parent.mkdir(exist_ok=True)
    src.symlink_to(outside)
    for flags in [(), ("--force",)]:
        assert link in run(env, "a", *flags, code=1)
        assert not list(outside.iterdir())


@pytest.mark.parametrize("kind", ["sibling", "external", "missing"])
def test_import_replaces_link_entry(tmp_path, kind):
    env, folder = setup(tmp_path, "[agents.a]")
    folder.mkdir(parents=True)
    target = (env.work if kind == "sibling" else tmp_path) / "target"
    if kind != "missing":
        target.write_text("SENTINEL")
    path = folder / "a.md"
    path.symlink_to(target)
    assert "skip" in run(env, "a").lower() and path.is_symlink()
    run(env, "a", "--force")
    assert not path.is_symlink() and read(folder, "a").name == "a"
    assert (
        not target.exists() if kind == "missing" else target.read_text() == "SENTINEL"
    )


@pytest.mark.parametrize("command", ["list", "import"])
def test_agent_commands_skip_discovery(tmp_path, command):
    env, folder = setup(tmp_path, "[agents.a]")
    folder.mkdir(parents=True)
    (folder / "visible.md").touch()
    plugin = write_plugin(env.global_plugins, "demo")
    marker = tmp_path / "marker"
    with (plugin / "demo_defs.py").open("a") as f:
        f.write(f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n")
    if command == "list":
        assert "visible" in env.run("agent", "list").stdout
    else:
        run(env, "a")
        assert (folder / "a.md").exists()
    assert not marker.exists()
    assert env.run("plugin", "list").returncode == 0
    assert marker.exists()


@pytest.mark.parametrize("link", [".ayder", ".ayder/agents"])
def test_import_reports_unsafe_folder_once(tmp_path, link):
    env, _ = setup(tmp_path, '[agents.a]\n[agents.b]\n[agents."bad.name"]')
    outside = tmp_path / "outside"
    outside.mkdir()
    path = env.work / link
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(outside)

    out = run(env, "a", "b", "missing", "bad.name", code=1)
    assert out.count(f"{link}: outside project") == 1
    assert "missing: no such agent" in out and "bad.name: invalid agent name" in out
    assert not list(outside.iterdir())


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_iterations", '"PRIVATE"'),
        ("model", '["PRIVATE"]'),
        ("deny_tools", '["report_outcome"]'),
    ],
)
def test_import_invalid_value_names_field_without_value(tmp_path, field, value):
    env, folder = setup(tmp_path, f"[agents.broken]\n{field}={value}\n[agents.valid]")
    out = run(env, code=1)
    assert "broken" in out and field in out
    assert "PRIVATE" not in out and "report_outcome" not in out
    assert list(folder.iterdir()) == [folder / "valid.md"]


@pytest.mark.parametrize(
    "contents,problem",
    [
        ("[agents.bad", "Cannot read"),
        ('agents = "bad"', "Expected an agents table"),
        (CONFIG, "missing: no such agent"),
    ],
)
def test_import_diagnostics_honor_alternate_config(tmp_path, contents, problem):
    env, folder = setup(tmp_path, "[agents.missing]")
    alt = tmp_path / "other.toml"
    alt.write_text(contents)
    before = alt.read_bytes()
    proc = env.run("-c", str(alt), "agent", "import", "missing")
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert problem in out and "config.toml" not in out
    assert "other.toml" in out or "the config" in out
    assert alt.read_bytes() == before and not folder.exists()


@pytest.mark.parametrize("name", ["list", "cancel", "stop", "destroy"])
def test_reserved_command_import(tmp_path, name):
    env, folder = setup(tmp_path, f'\n[agents.{name}]\nsystem_prompt="ROLE_A"\n')
    output = run(env, name, "--force", code=1)
    assert name in output and "name" in output
    assert "reserved" in output.lower() and "/agent" in output
    assert not (folder / f"{name}.md").exists()


def test_default_import_shared_across_projects(tmp_path):
    env, project = setup(tmp_path, "[agents.other]")
    home = env.home / ".ayder/agents"
    env.cfg.write_text(CONFIG + '[agents.a]\nsystem_prompt="shared"\n[agents.b]')
    options = ("-c", str(env.cfg))
    out = checked_import(env, "a", options=options)
    assert str(home) in out and not project.exists()
    assert list(home.iterdir()) == [home / "a.md"]
    assert read(home, "a").system_prompt == "shared"
    second = replace(env, work=tmp_path / "second")
    second.work.mkdir()
    listing = second.run("agent", "list")
    assert listing.returncode == 0 and " | user" in listing.stdout
    project.mkdir(parents=True)
    local = project / "a.md"
    local.write_bytes(b"local")
    env.cfg.write_text(CONFIG + '[agents.a]\nsystem_prompt="updated"')
    skipped = checked_import(env, "a", options=options)
    assert str(home) in skipped and "skip" in skipped.lower()
    assert read(home, "a").system_prompt == "shared"
    assert str(home) in checked_import(env, "a", "--force", options=options)
    assert read(home, "a").system_prompt == "updated"
    assert local.read_bytes() == b"local"


def test_project_import_ignores_home_collision(tmp_path):
    env, project = setup(tmp_path, '[agents.a]\nsystem_prompt="new"')
    shared = env.home / ".ayder/agents/a.md"
    shared.parent.mkdir()
    shared.write_bytes(b"shared")
    assert str(project) in run(env, "a")
    assert read(project, "a").system_prompt == "new"
    local = project / "a.md"
    local.write_bytes(b"old")
    assert str(project) in run(env, "a") and local.read_bytes() == b"old"
    assert str(project) in run(env, "a", "--force")
    assert read(project, "a").system_prompt == "new"
    assert shared.read_bytes() == b"shared"


def test_import_shared_destination(tmp_path):
    env, _ = setup(tmp_path, "[agents.a]")
    env = replace(env, work=env.home)
    folder = env.home / ".ayder/agents"
    assert str(folder) in checked_import(env, "a")
    out = run(env, "a")
    assert str(folder) in out and "skip" in out.lower()
    assert list(folder.iterdir()) == [folder / "a.md"]
    listing = env.run("agent", "list")
    assert listing.returncode == 0 and " | project" in listing.stdout


def test_home_import_boundaries(tmp_path):
    env, project = setup(tmp_path, "[agents.a]\n[agents.b]")
    home = env.home / ".ayder/agents"
    outside = tmp_path / "outside"
    outside.mkdir()
    home.symlink_to(outside)
    for flags in ((), ("--force",)):
        out = checked_import(env, *flags, code=1)
        assert out.count(".ayder/agents: outside home") == 1
        assert not list(outside.iterdir()) and not project.exists()
    home.unlink()
    roles = env.home / "roles"
    roles.mkdir()
    home.symlink_to(roles)
    checked_import(env, "a")
    assert read(roles, "a").name == "a"
    target = outside / "target"
    target.write_bytes(b"sentinel")
    link = roles / "b.md"
    link.symlink_to(target)
    assert "skip" in checked_import(env, "b").lower() and link.is_symlink()
    checked_import(env, "b", "--force")
    assert not link.is_symlink() and read(roles, "b").name == "b"
    assert target.read_bytes() == b"sentinel"


def test_import_write_failure_names_destination(tmp_path):
    env, _ = setup(tmp_path, "[agents.a]")
    folder = env.home / ".ayder/agents"
    folder.write_bytes(b"not a directory")
    out = checked_import(env, "a", code=1)
    assert str(folder / "a.md") in out
    assert folder.read_bytes() == b"not a directory"
