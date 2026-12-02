"""The ``plugin:`` prefix belongs to plugin skills (GitHub #20, P7).

A user or project skill folder named ``plugin:…`` is listed with a problem and
never read, so it cannot pose as a plugin's skill. tests/conftest.py points
USER_SKILLS_DIR at an empty temporary directory for every test.
"""

from __future__ import annotations

from pathlib import Path

from ayder_cli.core import skills as sk
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.core.skills import SkillScope
from ayder_cli.tools.builtins.skill import skill

RESERVED = "the plugin: prefix is reserved for plugin skills"


def _write(root: Path, name: str) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\ndescription: POSING\n---\nPOSING BODY", encoding="utf-8"
    )
    (skill_dir / "ref.md").write_text("POSING RESOURCE", encoding="utf-8")


def _call(project: Path, action: str, **kwargs):
    scope = SkillScope(project_root=project)
    return skill(ProjectContext(str(project)), action, skill_scope=scope, **kwargs)


def test_user_and_project_skills_may_not_use_the_plugin_prefix(tmp_path):
    project = tmp_path / "proj"
    _write(project / ".ayder" / "skills", "plugin:x")
    _write(sk.USER_SKILLS_DIR, "plugin:y")

    listed = _call(project, "list")
    assert f"- plugin:x (project) [cannot load: {RESERVED}]" in listed
    assert f"- plugin:y (user) [cannot load: {RESERVED}]" in listed

    for name in ("plugin:x", "plugin:y"):
        loaded = _call(project, "load", name=name)
        assert isinstance(loaded, ToolError)
        assert RESERVED in loaded
        read = _call(project, "read", name=name, path="ref.md")
        assert isinstance(read, ToolError)
        assert "POSING RESOURCE" not in read
