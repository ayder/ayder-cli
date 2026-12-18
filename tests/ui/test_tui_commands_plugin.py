"""Tests for /plugin command tag discovery.

The /plugin picker must surface installed plugins even when they currently
contribute no live tools (e.g. the mcp-tool plugin when its MCP server is
configured but unreachable). Such a plugin still publishes a status badge via
plugin_status, so its capability tag must appear in the toggle list.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ayder_cli.tools.definition import ToolDefinition
from ayder_cli.tui.commands import _available_plugin_tags, handle_plugin


def _td(name: str, tags: tuple[str, ...]) -> ToolDefinition:
    return ToolDefinition(name=name, description="", parameters={}, tags=tags)


def test_includes_tag_from_live_tools():
    defs = (_td("get_recent_news", ("mcp",)),)
    assert "mcp" in _available_plugin_tags(defs, {})


def test_includes_inactive_plugin_via_status_badge():
    # No mcp-tagged tool loaded (server unreachable), but the plugin registered
    # a status badge — its capability tag must still appear so it's visible.
    defs = (_td("read_file", ("core",)),)
    tags = _available_plugin_tags(defs, {"mcp": ("MCP", "red")})
    assert "mcp" in tags


def test_excludes_core_and_metadata():
    defs = (_td("read_file", ("core", "metadata")),)
    assert _available_plugin_tags(defs, {}) == []


def test_sorted_and_deduplicated():
    defs = (_td("a", ("demo", "http", "background", "agents", "env")), _td("b", ("mcp",)), _td("c", ("mcp",)))
    tags = _available_plugin_tags(defs, {"mcp": ("MCP", "green")})
    assert tags == ["demo", "mcp"]


def _make_app(tool_tags):
    status_bar = MagicMock()
    # request_turn defers work into a prepare() callback; run it synchronously.
    app = SimpleNamespace(
        chat_loop=SimpleNamespace(
            config=SimpleNamespace(tool_tags=None if tool_tags is None else frozenset(tool_tags))
        ),
        request_turn=MagicMock(
            side_effect=lambda prepare=None, **kw: prepare() if prepare else None
        ),
        query_one=MagicMock(return_value=status_bar),
        registry=SimpleNamespace(project_plugins=[], skill_scope=None),
        update_system_prompt_model=MagicMock(),
        messages=[{"role": "system", "content": "s"}],
    )
    return app, status_bar


def test_toggle_disable_refreshes_status_badges():
    app, status_bar = _make_app({"core", "metadata", "mcp"})
    with patch("ayder_cli.tools.plugin_status.get_all", return_value={"mcp": ("MCP", "green")}):
        handle_plugin(app, "mcp", MagicMock())
    # mcp was enabled -> toggling removes it...
    assert "mcp" not in app.chat_loop.config.tool_tags
    # ...and the status bar is re-rendered so the badge greys out.
    status_bar.refresh_plugin_badges.assert_called()


def test_toggle_enable_refreshes_status_badges():
    app, status_bar = _make_app({"core", "metadata"})
    with patch("ayder_cli.tools.plugin_status.get_all", return_value={"mcp": ("MCP", "green")}):
        handle_plugin(app, "mcp", MagicMock())
    assert "mcp" in app.chat_loop.config.tool_tags
    status_bar.refresh_plugin_badges.assert_called()


def test_toggle_with_every_tag_enabled_disables_only_the_named_plugin(install_global_plugins):
    """tool_tags None (no filter) means every plugin is on; /plugin demo turns off demo alone."""
    install_global_plugins(
        dict(name="demo", tags=("demo",)), dict(name="other", tags=("other",))
    )
    app, _ = _make_app(None)

    with patch("ayder_cli.tools.plugin_status.get_all", return_value={}):
        handle_plugin(app, "demo", MagicMock())

    assert {"demo", "other"} & app.chat_loop.config.tool_tags == {"other"}
    app.update_system_prompt_model.assert_called_once_with()
