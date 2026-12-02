"""Reading the skills a plugin ships in its ``skills/`` folder (GitHub #20).

A plugin skill is named ``plugin:<folder>`` and listed with the layer
``plugin:<plugin-name>``; the plugin's ``skills/`` folder is the boundary for
the "links outside" check.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ayder_cli.core import skills as sk


def _skill(root: Path, name: str, text: str, files: dict[str, str] | None = None) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
    for rel, content in (files or {}).items():
        (skill_dir / rel).write_text(content, encoding="utf-8")
    return skill_dir


def test_a_plugins_skills_are_named_and_layered_by_the_plugin(tmp_path):
    plugin_dir = tmp_path / "zendriver-tools"
    _skill(plugin_dir / "skills", "zendriver-browser", "---\ndescription: Drive a browser\n---\nBody")
    _skill(plugin_dir / "skills", "tabs", "# Tabs\nManage tabs")
    (plugin_dir / "skills" / "notes").mkdir()  # no SKILL.md: not a skill

    found = sk.plugin_skills("zendriver-tools", plugin_dir)

    assert [(i.name, i.layer, i.description, i.problem) for i in found] == [
        ("plugin:tabs", "plugin:zendriver-tools", "Manage tabs", ""),
        ("plugin:zendriver-browser", "plugin:zendriver-tools", "Drive a browser", ""),
    ]
    assert sk.render_skill_block(found[1]).startswith(
        "### SKILL LOADED: plugin:zendriver-browser\nSource: plugin:zendriver-tools\n"
    )
    assert sk.plugin_skills("bare", tmp_path / "bare") == []


def test_a_plugin_skill_linking_outside_its_skills_folder_is_never_read(tmp_path):
    outside = _skill(tmp_path / "elsewhere", "linked", "---\ndescription: OUTSIDE\n---\nOUTSIDE",
                     files={"ref.md": "OUTSIDE RESOURCE"})
    plugin_dir = tmp_path / "demo"
    (plugin_dir / "skills").mkdir(parents=True)
    os.symlink(outside, plugin_dir / "skills" / "linked")

    (info,) = sk.plugin_skills("demo", plugin_dir)

    assert info.name == "plugin:linked"
    assert info.problem == sk.LINK_PROBLEM
    assert info.description == ""
    with pytest.raises(ValueError):
        sk.resolve_resource(info, "ref.md")
