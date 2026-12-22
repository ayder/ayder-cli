"""Verify registry dependency injection by callable signature."""

from unittest.mock import MagicMock

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.registry import ToolRegistry
from tests.conversations import conversation


def _tool_with_conversation(project_ctx, read_conversation, foo: str):
    return f"messages={len(read_conversation().messages())} foo={foo}"


def _tool_with_app(project_ctx, app, foo: str):
    return f"app={app.tag} foo={foo}"


def test_registry_injects_the_running_conversation(tmp_path):
    registry = ToolRegistry(ProjectContext(tmp_path))
    registry.register("ctxtool", _tool_with_conversation)
    owner = conversation([{"role": "user", "content": "one"}])
    registry.read_conversation = lambda: owner.snapshot

    first = registry.execute("ctxtool", {"foo": "bar"})
    owner.note("two")

    assert (str(first), str(registry.execute("ctxtool", {"foo": "bar"}))) == (
        "messages=1 foo=bar", "messages=2 foo=bar"
    )


def test_registry_injects_app(tmp_path):
    project_ctx = ProjectContext(tmp_path)
    fake_app = MagicMock(tag="APP")
    registry = ToolRegistry(project_ctx, app=fake_app)
    registry.register("apptool", _tool_with_app)

    result = registry.execute("apptool", {"foo": "bar"})

    assert "app=APP" in str(result)


def test_registry_skips_injection_when_param_absent(tmp_path):
    def simple_tool(project_ctx, foo: str):
        return f"foo={foo}"

    project_ctx = ProjectContext(tmp_path)
    registry = ToolRegistry(project_ctx)
    registry.register("simpletool", simple_tool)

    result = registry.execute("simpletool", {"foo": "bar"})

    assert "foo=bar" in str(result)
