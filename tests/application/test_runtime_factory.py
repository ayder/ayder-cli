"""Tests for runtime factory — shared runtime composition path.

These tests validate that CLI and TUI receive factory-built dependencies
and that composition parity is maintained between both interfaces.
"""

from unittest.mock import ANY, Mock, patch

from tests.cli_harness import session_factory
from tests.conversations import history
from dataclasses import fields
from pathlib import Path

from unittest.mock import MagicMock

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.application.runtime_factory import (
    RuntimeComponents, create_agent_runtime, create_runtime, session_prompt,
)
from ayder_cli.core.config import Config
from ayder_cli.providers import AIProvider
from ayder_cli.process_manager import ProcessManager
from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.registry import ToolRegistry
from ayder_cli.tui.app import AyderApp


class TestRuntimeFactoryAssembly:
    """Test factory assembles all required components."""

    def test_runtime_factory_assembles_all_components(self):
        """Factory returns all required components.

        Validates the factory creates a complete RuntimeComponents object
        with all dependencies properly initialized.
        """
        components = create_runtime()

        # Verify all expected fields exist
        expected_fields = {
            'config',
            'llm_provider',
            'process_manager',
            'project_ctx',
            'tool_registry',
            'system_prompt',
            'conversation',
        }
        actual_fields = {f.name for f in fields(RuntimeComponents)}
        assert expected_fields.issubset(actual_fields), f"Missing fields: {expected_fields - actual_fields}"
        assert history(components) == [{"role": "system", "content": components.system_prompt}]

    def test_factory_components_not_none(self):
        """All assembled components are non-None."""
        components = create_runtime()

        # Verify no component is None
        for field_name in ['config', 'llm_provider', 'process_manager', 'project_ctx',
                           'tool_registry', 'system_prompt']:
            value = getattr(components, field_name)
            assert value is not None, f"Component '{field_name}' should not be None"

    def test_factory_accepts_config_override(self):
        """Factory accepts injected config instead of loading default."""
        mock_config = Config(
            base_url="http://custom:8080/v1",
            api_key="custom-key",
            model="custom-model",
            max_context_tokens=8192,
            verbose=True,
        )

        components = create_runtime(config=mock_config)

        assert components.config == mock_config
        assert components.config.model == "custom-model"
        assert components.conversation.snapshot.target == ("openai", "custom-model")

    def test_factory_accepts_project_root(self):
        """Factory accepts custom project root."""
        components = create_runtime(project_root="/custom/path")

        # Compare as Path objects (implementation uses Path)
        assert components.project_ctx.root == Path("/custom/path")

    def test_factory_accepts_model_name(self):
        """Factory accepts model name override."""
        components = create_runtime(model_name="qwen3-coder:latest")

        assert components.config.model == "qwen3-coder:latest"


class TestFactorySystemPromptOverride:
    """Test the --system-prompt override path in create_runtime."""

    def test_system_prompt_override_replaces_base_keeps_tools(self):
        """Override replaces the prompts.py base; tool prompts remain, no project tree."""
        with patch('ayder_cli.application.runtime_factory.create_default_registry') as mock_create, \
             patch('ayder_cli.application.runtime_factory.get_system_prompt') as mock_get_prompt:
            mock_registry = Mock()
            mock_registry.execute.return_value = "src/\n  main.py"
            mock_registry.get_registered_tools.return_value = []
            mock_registry.get_system_prompts.return_value = "[TOOLS]"
            mock_registry.get_schemas.return_value = []
            mock_create.return_value = mock_registry

            components = create_runtime(system_prompt_override="CUSTOM_BASE")

            # prompts.py base prompt is NOT consulted when an override is given
            mock_get_prompt.assert_not_called()
            # override is the base; tool prompts are appended, the project tree is not
            assert components.system_prompt.startswith("CUSTOM_BASE")
            assert "[TOOLS]" in components.system_prompt
            assert "PROJECT STRUCTURE" not in components.system_prompt

    def test_no_override_uses_prompts_py_base(self):
        """Without an override, the base prompt comes from prompts.py.get_system_prompt."""
        with patch('ayder_cli.application.runtime_factory.get_system_prompt',
                   return_value="DEFAULT_BASE") as mock_get_prompt:
            components = create_runtime()

        mock_get_prompt.assert_called_once()
        assert components.system_prompt.startswith("DEFAULT_BASE")


class TestFactoryTUIIntegration:
    """Test TUI uses factory-built dependencies."""

    def test_tui_uses_factory_components(self, tmp_path):
        """TUI app uses factory-built dependencies.

        Validates that AyderApp initializes using create_runtime() for core deps.
        """
        # TUI now uses create_runtime factory - patch the factory call
        with patch('ayder_cli.tui.app.create_runtime') as mock_create_runtime:
            mock_components = Mock()
            mock_components.config = Mock()
            mock_components.config.base_url = None  # a real config holds a str or None
            mock_components.config.model = "test-model"
            mock_components.config.max_iterations = 50
            mock_components.config.max_background_processes = 5
            mock_components.config.max_output_tokens = 4096
            mock_components.config.stop_sequences = []
            mock_components.config.tool_tags = ["core", "metadata"]
            mock_components.config.driver = "openai"
            mock_components.project_ctx = ProjectContext(str(tmp_path))
            mock_components.config.agent_timeout = 600
            mock_components.config.max_concurrent_agents = 5
            mock_components.config.logging_level = None
            mock_components.config.logging_channels = {}
            mock_components.config.logging_trace_enabled = False
            mock_components.config.logging_file_enabled = True
            mock_components.config.logging_file_path = ".ayder/log/ayder.log"
            mock_components.config.logging_error_path = ".ayder/log/errors.log"
            mock_components.config.logging_trace_path = ".ayder/log/trace.jsonl"
            mock_components.config.logging_rotation = "10 MB"
            mock_components.config.logging_retention = "7 days"
            mock_components.llm_provider = Mock()
            mock_components.tool_registry = Mock()
            mock_components.tool_registry.execute.return_value = "src/\n  main.py"
            mock_components.tool_registry.get_system_prompts.return_value = ""
            mock_components.tool_registry.project_plugins = []
            mock_components.environment_prompt = ""
            mock_components.system_prompt = "test system prompt"
            mock_create_runtime.side_effect = session_factory(mock_components)

            # Create app - should use factory
            app = AyderApp()

            # Verify factory was called
            mock_create_runtime.assert_called_once()

            # Verify core dependencies initialized from factory
            assert app.config is not None
            assert app.llm is not None
            assert app.registry is not None
            assert app.chat_loop is not None
            assert app.conversation is app.chat_loop.conversation is mock_components.conversation

    def test_tui_passes_explicit_model_to_runtime_factory(self, tmp_path):
        """AyderApp(model=...) must override config model, used by --resume."""
        with patch('ayder_cli.tui.app.create_runtime') as mock_create_runtime:
            mock_components = Mock()
            mock_components.config = Mock()
            mock_components.config.base_url = None  # a real config holds a str or None
            mock_components.config.model = "saved-model"
            mock_components.config.provider = "openai"
            mock_components.config.max_output_tokens = 4096
            mock_components.config.stop_sequences = []
            mock_components.config.tool_tags = ["core", "metadata"]
            mock_components.config.driver = "openai"
            mock_components.project_ctx = ProjectContext(str(tmp_path))
            mock_components.config.agent_timeout = 600
            mock_components.config.max_concurrent_agents = 5
            mock_components.config.logging_level = None
            mock_components.config.logging_channels = {}
            mock_components.config.logging_trace_enabled = False
            mock_components.config.logging_file_enabled = True
            mock_components.config.logging_file_path = ".ayder/log/ayder.log"
            mock_components.config.logging_error_path = ".ayder/log/errors.log"
            mock_components.config.logging_trace_path = ".ayder/log/trace.jsonl"
            mock_components.config.logging_rotation = "10 MB"
            mock_components.config.logging_retention = "7 days"
            mock_components.llm_provider = Mock()
            mock_components.tool_registry = Mock()
            mock_components.tool_registry.execute.return_value = "src/\n  main.py"
            mock_components.tool_registry.get_system_prompts.return_value = ""
            mock_components.tool_registry.project_plugins = []
            mock_components.environment_prompt = ""
            mock_components.system_prompt = "saved-model system prompt"
            mock_create_runtime.side_effect = session_factory(mock_components)

            app = AyderApp(model="saved-model", initial_messages=[
                {"role": "system", "content": "saved system"},
            ])

            mock_create_runtime.assert_called_once_with(
                config=None,
                model_name="saved-model",
                system_prompt_override=None,
                resume_messages=[{"role": "system", "content": "saved system"}],
                resume_scratch_dir=None,
                prepare_session=ANY,
            )
            assert app.model == "saved-model"

    def test_tui_system_prompt_override(self, tmp_path):
        """AyderApp(system_prompt_override=...) uses it as the base, skipping prompts.py."""
        with patch('ayder_cli.tui.app.create_runtime') as mock_create_runtime, \
             patch('ayder_cli.prompts.get_system_prompt') as mock_get_prompt:
            mock_components = Mock()
            mock_components.config = Mock()
            mock_components.config.base_url = None  # a real config holds a str or None
            mock_components.config.model = "test-model"
            mock_components.config.max_iterations = 50
            mock_components.config.max_background_processes = 5
            mock_components.config.max_output_tokens = 4096
            mock_components.config.stop_sequences = []
            mock_components.config.tool_tags = ["core", "metadata"]
            mock_components.config.driver = "openai"
            mock_components.project_ctx = ProjectContext(str(tmp_path))
            mock_components.config.agent_timeout = 600
            mock_components.config.max_concurrent_agents = 5
            mock_components.config.logging_level = None
            mock_components.config.logging_channels = {}
            mock_components.config.logging_trace_enabled = False
            mock_components.config.logging_file_enabled = True
            mock_components.config.logging_file_path = ".ayder/log/ayder.log"
            mock_components.config.logging_error_path = ".ayder/log/errors.log"
            mock_components.config.logging_trace_path = ".ayder/log/trace.jsonl"
            mock_components.config.logging_rotation = "10 MB"
            mock_components.config.logging_retention = "7 days"
            mock_components.llm_provider = Mock()
            mock_components.tool_registry = Mock()
            mock_components.tool_registry.project_plugins = []
            mock_components.tool_registry.execute.return_value = "src/\n  main.py"
            mock_components.tool_registry.get_system_prompts.return_value = "[TOOLS]"
            def create_with_override(**kwargs):
                rt = session_factory(mock_components)(**kwargs)
                rt.system_prompt = session_prompt(
                    rt.config, kwargs["system_prompt_override"], rt.environment_prompt,
                    rt.tool_registry, rt.tool_tags,
                )
                rt.conversation.set_system(rt.system_prompt)
                return rt

            mock_components.environment_prompt = ""
            mock_create_runtime.side_effect = create_with_override

            app = AyderApp(system_prompt_override="TUI_CUSTOM")

            # prompts.py base prompt is not consulted
            mock_get_prompt.assert_not_called()
            sys_msg = history(app)[0]
            assert sys_msg["role"] == "system"
            assert sys_msg["content"].startswith("TUI_CUSTOM")
            assert "[TOOLS]" in sys_msg["content"]


class TestFactoryCompositionParity:
    """Test CLI and TUI get equivalent core dependencies."""

    def test_cli_tui_factory_parity(self):
        """CLI and TUI get equivalent core dependencies.

        Validates that both interfaces receive the same types of dependencies
        from the factory, ensuring consistent behavior.
        """
        components = create_runtime()

        # Type checks for all components
        assert isinstance(components.config, Config)
        assert isinstance(components.llm_provider, AIProvider)
        assert isinstance(components.process_manager, ProcessManager)
        assert isinstance(components.project_ctx, ProjectContext)
        assert isinstance(components.tool_registry, ToolRegistry)
        assert isinstance(components.system_prompt, str)

    def test_factory_consistent_system_prompt(self):
        """Factory produces consistent system prompt for CLI and TUI."""
        components = create_runtime()

        # System prompt should contain expected sections
        assert len(components.system_prompt) > 100  # Substantial prompt
        assert "model" in components.system_prompt.lower() or "ayder" in components.system_prompt.lower()

    def test_factory_prompt_has_no_project_structure(self):
        """The system prompt carries no project tree; the model lists files with its tools."""
        components = create_runtime()

        assert "PROJECT STRUCTURE" not in components.system_prompt


class TestFactoryEdgeCases:
    """Test factory edge cases and error handling."""

    def test_factory_default_values(self):
        """Factory uses sensible defaults when optional args omitted."""
        # Call with no arguments
        components = create_runtime()

        # Should use current directory as project root (resolved to absolute path)
        assert components.project_ctx.root is not None
        assert isinstance(components.project_ctx.root, (str, Path))

        # All components should be initialized
        assert components.config is not None
        assert components.llm_provider is not None


class TestCreateAgentRuntime:
    """Tests for agent-specific runtime assembly.

    These are integration tests: they exercise create_agent_runtime with
    real (non-mocked) AgentDefinition, Config, and ProjectContext objects.
    """

    def test_creates_runtime_with_agent_config(self):
        """create_agent_runtime returns RuntimeComponents for an agent."""
        agent_cfg = AgentDefinition(name="test-agent", system_prompt="You are a test.")
        parent_cfg = Config()
        project_ctx = ProjectContext(".")
        pm = MagicMock()

        mock_registry = MagicMock()
        mock_registry.get_system_prompts.return_value = ""

        with patch("ayder_cli.application.runtime_factory.provider_orchestrator") as mock_orch, \
             patch("ayder_cli.application.runtime_factory.create_default_registry", return_value=mock_registry):
            mock_provider = MagicMock()
            mock_orch.create.return_value = mock_provider

            rt = create_agent_runtime(
                agent_config=agent_cfg,
                parent_config=parent_cfg,
                project_ctx=project_ctx,
                process_manager=pm,
                permissions={"r", "w", "x"},
            )

        assert rt.config is not None
        # Provider is wrapped with RetryingProvider by default — unwrap for identity check.
        from ayder_cli.providers.retry import RetryingProvider
        inner = rt.llm_provider._inner if isinstance(rt.llm_provider, RetryingProvider) else rt.llm_provider
        assert inner == mock_provider
        assert rt.process_manager == pm
        assert rt.project_ctx == project_ctx
        assert rt.system_prompt.count(agent_cfg.system_prompt) == 1

    def test_agent_provider_override(self):
        """When agent specifies provider, load_config_for_provider is used."""
        agent_cfg = AgentDefinition(
            name="test", provider="anthropic", system_prompt="test"
        )
        parent_cfg = Config()
        project_ctx = ProjectContext(".")
        pm = MagicMock()

        mock_registry = MagicMock()
        mock_registry.get_system_prompts.return_value = ""

        with patch("ayder_cli.application.runtime_factory.provider_orchestrator") as mock_orch, \
             patch("ayder_cli.application.runtime_factory.load_config_for_provider") as mock_load, \
             patch("ayder_cli.application.runtime_factory.create_default_registry", return_value=mock_registry):
            mock_load.return_value = Config()
            mock_orch.create.return_value = MagicMock()

            create_agent_runtime(
                agent_config=agent_cfg,
                parent_config=parent_cfg,
                project_ctx=project_ctx,
                process_manager=pm,
                permissions={"r"},
            )

        mock_load.assert_called_once_with("anthropic")

    def test_agent_model_override(self):
        """When agent specifies model, it overrides the resolved config's model."""
        agent_cfg = AgentDefinition(
            name="test", model="custom-model", system_prompt="test"
        )
        parent_cfg = Config()
        project_ctx = ProjectContext(".")
        pm = MagicMock()

        mock_registry = MagicMock()
        mock_registry.get_system_prompts.return_value = ""

        with patch("ayder_cli.application.runtime_factory.provider_orchestrator") as mock_orch, \
             patch("ayder_cli.application.runtime_factory.create_default_registry", return_value=mock_registry):
            mock_orch.create.return_value = MagicMock()

            rt = create_agent_runtime(
                agent_config=agent_cfg,
                parent_config=parent_cfg,
                project_ctx=project_ctx,
                process_manager=pm,
                permissions={"r"},
            )

        assert rt.config.model == "custom-model"


def test_agent_prompt_uses_final_message_contract_not_summary_block():
    from unittest.mock import MagicMock, patch
    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.application import runtime_factory
    agent_cfg = AgentDefinition(name="reporter", system_prompt="Produce a document.")
    parent = MagicMock(
        provider="ollama", tool_tags=None, retry=MagicMock(enabled=False),
        request_timeout_seconds=0,  # a MagicMock value would be truthy and wrap the provider
        max_concurrent_requests=0,  # likewise
        base_url=None,  # not an evren host, so no request pool
    )
    fake_reg = MagicMock()
    fake_reg.get_system_prompts.return_value = "\n[tools]\n"
    fake_reg.get_schemas.return_value = []
    with patch.object(runtime_factory.provider_orchestrator, "create", return_value=MagicMock()), \
         patch.object(runtime_factory, "create_default_registry", return_value=fake_reg):
        rt = runtime_factory.create_agent_runtime(
            agent_config=agent_cfg, parent_config=parent, project_ctx=MagicMock(),
            process_manager=MagicMock(), permissions=set())
    assert rt.system_prompt.count(agent_cfg.system_prompt) == 1
    assert rt.system_prompt.count("[tools]") == 1
    assert history(rt) == [{"role": "system", "content": rt.system_prompt}]


class TestMaybeWrapWithRetryTimeout:
    """``request_timeout_seconds`` reaches the retry layer."""

    def _wrap(self, **config):
        from ayder_cli.application.runtime_factory import _maybe_wrap_with_retry
        from ayder_cli.core.config import RetryConfigSection

        retry = RetryConfigSection(enabled=config.pop("retry_enabled", True))
        provider = MagicMock()
        return provider, _maybe_wrap_with_retry(provider, Config(retry=retry, **config))

    def test_the_profiles_timeout_is_passed_to_the_wrapper(self):
        from ayder_cli.providers.retry import RetryingProvider

        provider, wrapped = self._wrap(request_timeout_seconds=5)

        assert isinstance(wrapped, RetryingProvider)
        assert wrapped._inner is provider
        assert wrapped._request_timeout == 5

    def test_a_timeout_wraps_even_with_retry_disabled(self):
        """The timeout guards the stream; retry itself stays off (one attempt)."""
        from ayder_cli.providers.retry import RetryingProvider

        provider, wrapped = self._wrap(retry_enabled=False, request_timeout_seconds=5)

        assert isinstance(wrapped, RetryingProvider)
        assert wrapped._inner is provider
        assert wrapped._retry.enabled is False
        assert wrapped._request_timeout == 5

    def test_retry_off_and_no_timeout_leaves_the_provider_unwrapped(self):
        provider, wrapped = self._wrap(retry_enabled=False, request_timeout_seconds=0)

        assert wrapped is provider
