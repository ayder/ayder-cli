"""Fresh catalog snapshots in a real project and a separate home."""

import pytest

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.core import config
from ayder_cli.core.context import ProjectContext
from tests.agents.test_definition import INVALID

CONFIG = """config_version = "2.0"
[app]
provider = "local"
[llm.local]
driver = "openai"
model = "L"
api_key = "dummy"
[llm.remote]
driver = "openai"
model = "R"
api_key = "dummy"
"""


def setup_project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    path = home / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return ProjectContext(str(root), scratch)


def matrix(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "good.md").write_text("plain")
    (folder / "pinned.md").write_text('---\nprovider="remote"\n---\nprompt')
    for filename, text, _ in INVALID:
        (folder / filename).write_text(text)
    (folder / "missing.md").write_text('---\nprovider="ghost"\n---')
    (folder / "decode.md").write_bytes(b"\xff")
    target = folder.parent / "sibling"
    target.write_text("SENTINEL")
    (folder / "escape.md").symlink_to(target)
    return {
        **{name[:-3]: cause for name, _, cause in INVALID},
        "missing": "ghost",
        "escape": "outside",
        "decode": "UTF-8",
    }


def test_direct_files_are_read_afresh(tmp_path, monkeypatch):
    ctx = setup_project(tmp_path, monkeypatch)
    folder = ctx.harness_dir("agents")
    other = tmp_path / "home/.ayder/agents"
    other.mkdir(parents=True)
    (other / "global.md").touch()
    catalog = AgentCatalog(ctx)

    def bodies():
        snap = catalog.scan()
        assert not snap.problem
        return {k: v.system_prompt for k, v in snap.definitions.items()}

    assert bodies() == {"global": ""} and not folder.exists()
    (folder / "nested").mkdir(parents=True)
    (folder / "nested/n.md").touch()
    (folder / "x.txt").touch()
    (folder / "d.md").mkdir()
    r = folder / "r.md"
    r.write_text("A")
    assert bodies() == {"global": "", "r": "A"}
    (other / "global.md").write_text("new")
    r.write_text("B")
    (folder / "z.md").touch()
    assert bodies() == {"global": "new", "r": "B", "z": ""}
    (other / "global.md").unlink()
    r.unlink()
    assert bodies() == {"z": ""}


def test_problem_matrix(tmp_path, monkeypatch):
    ctx = setup_project(tmp_path, monkeypatch)
    folder = ctx.harness_dir("agents")
    causes = matrix(folder)
    catalog = AgentCatalog(ctx)
    snap = catalog.scan()
    assert set(snap.definitions) == {"good", "pinned"}
    assert snap.problems.keys() == causes.keys()
    for name, cause in causes.items():
        message = snap.problems[name]
        assert f"{name}.md" in message and cause in message.removeprefix(f"{name}.md")
        assert "SECRET" not in message and "SENTINEL" not in message
    (folder / "open.md").write_text("fixed")
    assert "open" in catalog.scan().definitions


def test_catalog_link_boundaries(tmp_path, monkeypatch):
    ctx = setup_project(tmp_path, monkeypatch)
    roles = ctx.root / "roles"
    roles.mkdir()
    folder = ctx.harness_dir("agents")
    folder.parent.mkdir()
    folder.symlink_to(roles)
    (roles / "r.md").touch()
    (roles / "alias.md").symlink_to(roles / "r.md")
    catalog = AgentCatalog(ctx)
    snap = catalog.scan()
    assert snap.present and set(snap.definitions) == {"r", "alias"}
    for name, base in [
        ("sibling", ctx.root),
        ("scratch", ctx.scratch_dir),
        ("external", tmp_path),
    ]:
        target = base / "file"
        target.write_text("SENTINEL")
        (roles / f"{name}.md").symlink_to(target)
    assert set(catalog.scan().problems) == {"sibling", "scratch", "external"}


@pytest.mark.parametrize("parent", [True, False])
@pytest.mark.parametrize("scratch", [True, False])
def test_folder_escape(tmp_path, monkeypatch, parent, scratch):
    ctx = setup_project(tmp_path, monkeypatch)
    target = ctx.scratch_dir if scratch else tmp_path / "outside"
    folder = target / "agents" if parent else target
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sentinel.md").touch()
    link = ctx.harness_dir() if parent else ctx.harness_dir("agents")
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(target)
    snap = AgentCatalog(ctx).scan()
    assert snap.problem and link.name in snap.problem
    assert not snap.present and not snap.rows() and "sentinel" not in snap.problem


def test_profile_rows_follow_selected_config(tmp_path, monkeypatch):
    ctx = setup_project(tmp_path, monkeypatch)
    folder = ctx.harness_dir("agents")
    folder.mkdir(parents=True)
    for name, header in [
        ("a", ""),
        ("b", 'provider="remote"'),
        ("c", 'provider="remote"\nmodel="M"'),
        ("missing", 'provider="ghost"'),
    ]:
        (folder / f"{name}.md").write_text(f"---\n{header}\n---\nPRIVATE")
    catalog = AgentCatalog(ctx)
    snap = catalog.scan()
    rows = snap.rows()
    assert [r["name"] for r in rows] == ["a", "b", "c", "missing"]
    assert [(r["provider"], r["model"]) for r in rows[:3]] == [
        ("local", "L"),
        ("remote", "R"),
        ("remote", "M"),
    ]
    assert all(
        r["source"] == "project" and r["description"] == "(no description)"
        for r in rows
    )
    assert "ghost" in rows[-1]["problem"] and "PRIVATE" not in str(rows)
    config.CONFIG_PATH.write_text(CONFIG + '\n[llm.ghost]\nmodel="G"\n')
    assert "missing" in catalog.scan().definitions


def agent_files(root, **files):
    ctx = ProjectContext(str(root))
    folder = ctx.harness_dir("agents")
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (folder / f"{name}.md").write_text(text)
    return AgentCatalog(ctx)


@pytest.mark.parametrize("parent", [True, False])
def test_home_matrix_and_boundaries(tmp_path, monkeypatch, parent):
    catalog = AgentCatalog(setup_project(tmp_path, monkeypatch))
    folder = tmp_path / "home/.ayder/agents"
    causes = matrix(folder)
    snap = catalog.scan()
    assert set(snap.definitions) == {"good", "pinned"}
    assert snap.problems.keys() == causes.keys()
    assert all(row["source"] == "user" for row in snap.rows())
    for name, cause in causes.items():
        assert cause in snap.problems[name]
    assert "SECRET" not in str(snap.rows()) and "SENTINEL" not in str(snap.rows())
    (folder / "open.md").write_text("fixed")
    assert "open" in catalog.scan().definitions
    link = folder.parent if parent else folder
    link.rename(tmp_path / "old")
    link.symlink_to(tmp_path / "old")
    snap = catalog.scan()
    assert not snap.present and snap.problem and snap.problem.count("~/.ayder") == 1


def test_shared_escaping_folder_reports_one_problem(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ayder").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / ".ayder/agents").symlink_to(outside)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)
    snapshot = AgentCatalog(ProjectContext()).scan()
    assert set(snapshot.folder_errors) == {"project"}
    assert snapshot.problem and snapshot.problem.count(".ayder/agents") == 1


def test_example_fleet(install_global_plugins):
    import tomllib
    from pathlib import Path

    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.tools.definition import TOOL_DEFINITIONS

    install_global_plugins()
    docs = Path(__file__).resolve().parents[2] / "docs"
    files = sorted((docs / "agents").glob("*.md"))
    readers = {
        "pm_spec", "pm_review", "architect", "architect_review",
        "code_reviewer", "acceptance_gate",
    }
    assert {path.stem for path in files} == readers | {
        "senior_coder", "junior_coder", "qa_engineer",
    }
    example = tomllib.loads((docs / "config.toml.example").read_text())
    assert "agents" not in example
    builtins = {tool.name for tool in TOOL_DEFINITIONS}
    for path in files:
        role = AgentDefinition.parse(path.name, path.read_text())
        assert role.provider in example["llm"]
        assert role.provider == (
            "ollama_local" if role.name == "junior_coder" else "ollama_cloud"
        )
        assert role.model and role.system_prompt.strip()
        assert set(role.tools or []) | set(role.deny_tools or []) <= builtins
        if role.name in readers:
            assert role.tools == ["read_file", "file_explorer", "search_codebase"]
        else:
            assert role.tools is None
        assert role.deny_tools == (["task"] if role.name == "qa_engineer" else None)
