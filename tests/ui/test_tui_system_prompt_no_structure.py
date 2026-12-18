"""The TUI's system prompt builds carry no project tree.

Kind: new interface. Startup (create_runtime) and the model-switch
rebuild (update_system_prompt_model) used to call get_project_structure and
append a "### PROJECT STRUCTURE:" block, which models read as a cue to list
the project's files on any greeting.
"""

from unittest.mock import MagicMock, patch

from ayder_cli.core.config import Config


def _app():
    from ayder_cli.tui.app import AyderApp

    app = AyderApp.__new__(AyderApp)
    app.registry = MagicMock()
    app.registry.execute.return_value = "tree"
    app.registry.get_system_prompts.return_value = "[TOOLS]"
    app.config = Config()
    app._system_prompt_override = None
    with patch("ayder_cli.application.runtime_factory.create_default_registry", return_value=app.registry), \
         patch("ayder_cli.application.runtime_factory.provider_orchestrator.create"):
        from ayder_cli.application.runtime_factory import create_runtime

        app.registry.excluded_tools = set()
        rt = create_runtime(config=app.config)
    app._environment_prompt = rt.environment_prompt
    app.messages = [{"role": "system", "content": rt.system_prompt}]
    app.chat_loop = MagicMock()
    app.chat_loop.config.tool_tags = frozenset({"core"})
    app.context_manager = MagicMock()
    return app


def test_startup_prompt_has_no_project_structure():
    app = _app()
    content = app.messages[0]["content"]
    assert content.endswith("[TOOLS]")
    assert "PROJECT STRUCTURE" not in content
    app.registry.execute.assert_not_called()


def test_startup_and_rebuild_keep_the_environment_section():
    """Baseline regression: both builds carry the session's frozen environment section."""
    app = _app()
    assert app._environment_prompt and app._environment_prompt in app.messages[0]["content"]
    app.update_system_prompt_model()
    assert app._environment_prompt and app._environment_prompt in app.messages[0]["content"]


def test_model_switch_rebuild_has_no_project_structure():
    app = _app()
    app.messages = [{"role": "system", "content": "old"}]
    app.update_system_prompt_model()
    assert app.messages[0]["content"].endswith("[TOOLS]")
    assert "PROJECT STRUCTURE" not in app.messages[0]["content"]
    app.registry.execute.assert_not_called()
