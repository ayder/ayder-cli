"""The runtime's SkillScope reaches the skill tool and tracks the history.

Kind: new interface (the parent has no SkillScope and no injection).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from ayder_cli.core.config import Config
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.result import ToolError
from ayder_cli.core.skills import SkillScope, loaded_text
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig
from ayder_cli.tools.registry import create_default_registry

from tests.conversations import conversation


def _skill(tmp_path, name="alpha"):
    skill_dir = tmp_path / ".ayder" / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("Body", encoding="utf-8")


def test_registry_injects_its_scope(tmp_path):
    _skill(tmp_path)
    registry = create_default_registry(ProjectContext(str(tmp_path)))
    registry.skill_scope = SkillScope(project_root=Path(tmp_path), enabled=frozenset())
    result = registry.execute("skill", {"action": "load", "name": "alpha"})
    # Only the injected scope disables it; the refusal names that reason.
    assert isinstance(result, ToolError)
    assert result.startswith("Unknown or disabled skill: 'alpha'."), result


def test_the_loops_conversation_is_what_the_tools_read(tmp_path):
    _skill(tmp_path)
    registry = create_default_registry(ProjectContext(str(tmp_path)))
    registry.skill_scope = SkillScope(project_root=Path(tmp_path))
    owner = conversation([{"role": "system", "content": "s"}])
    ChatLoop(
        llm=MagicMock(),
        registry=registry,
        conversation=owner,
        config=ChatLoopConfig(),
        callbacks=MagicMock(),
    )
    block = registry.execute("skill", {"action": "load", "name": "alpha"})
    assert registry.skill_scope.active() == []

    owner.append({"role": "user", "content": str(block)}, load=loaded_text(str(block)))

    assert [skill.name for skill in registry.skill_scope.active()] == ["alpha"]
    assert registry.execute("skill", {"action": "list"}) == "Available skills:\n- alpha (project): Body [active]"
    assert json.loads(registry.execute("context", {"action": "stats"}))["message_count"] == 1


def test_runtime_gives_the_registry_a_scope(tmp_path, monkeypatch):
    from ayder_cli.application import runtime_factory

    monkeypatch.setattr(runtime_factory.provider_orchestrator, "create", lambda cfg: MagicMock())
    rt = runtime_factory.create_runtime(config=Config(), project_root=str(tmp_path))
    scope = rt.tool_registry.skill_scope
    assert isinstance(scope, SkillScope)
    assert scope.project_root == Path(rt.project_ctx.root)
