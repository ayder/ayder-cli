"""Plugin tags are settled before the first system prompt (GitHub #20, U7, U8).

Installed global plugins' tags were enabled after the first prompt was built,
so their tool prompts (and, later, skills) were missing from it; project
plugins' tags were neither enabled nor offered by /plugin.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.commands import handle_plugin
from tests.conversations import history
from tests.tools.plugin_fixtures import write_plugin

CORE_ONLY = ["core", "metadata"]


def _app(monkeypatch, project):
    monkeypatch.chdir(project)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=CORE_ONLY))
    return AyderApp(model="test", provider="test")


def test_the_first_prompt_has_installed_plugins_tool_prompts(
    install_global_plugins, monkeypatch, tmp_path
):
    install_global_plugins(dict(name="demo", tags=("demo",), system_prompt="\nDEMO TOOL PROMPT\n"))

    app = _app(monkeypatch, tmp_path)

    assert "DEMO TOOL PROMPT" in history(app)[0]["content"]


def test_project_plugin_tags_are_enabled_and_offered(
    install_global_plugins, monkeypatch, tmp_path, restore_tool_tables
):
    install_global_plugins()
    write_plugin(tmp_path / ".ayder" / "plugins", "pdemo", tags=("demo",))

    app = _app(monkeypatch, tmp_path)

    assert "demo" in app.chat_loop.config.tool_tags
    chat_view = MagicMock()
    handle_plugin(app, "no-such-plugin", chat_view)
    (message,), _ = chat_view.add_system_message.call_args
    assert "demo" in message.split("Available: ", 1)[1].split(", ")
