"""Resume restore + replay for AyderApp."""

from unittest.mock import MagicMock

import pytest

from ayder_cli.tui.app import AyderApp
from tests.conversations import conversation, history


def _restored():
    return [
        {"role": "system", "content": "RESTORED SYS"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]


def test_init_restores_history_and_rebuilds_system():
    app = AyderApp(
        model="test",
        resume_conversation=conversation(_restored()),
        resume_session_id="a1b2-c3d4",
    )
    assert app._resuming is True
    assert app.resume_session_id == "a1b2-c3d4"
    assert history(app)[1:] == _restored()[1:]
    assert history(app)[0]["role"] == "system"
    assert history(app)[0]["content"] != "RESTORED SYS"


def test_resume_rebuilds_environment():
    """Baseline regression (audit P0-4): the saved prompt names a dead scratch dir."""
    old = [
        {
            "role": "system",
            "content": "SYS\n\n## Environment\nScratch directory: /tmp/ayder-x/old\n",
        },
        *_restored()[1:],
    ]
    app = AyderApp(model="test", resume_conversation=conversation(old), resume_session_id="a1b2-c3d4")
    system = history(app)[0]["content"]
    assert app._environment_prompt and app._environment_prompt in system
    assert "/tmp/ayder-x/old" not in system
    assert history(app)[1:] == _restored()[1:]


@pytest.mark.asyncio
async def test_model_switch_keeps_capability_prompts(
    tmp_path, monkeypatch, install_global_plugins
):
    from unittest.mock import patch

    from ayder_cli.providers import provider_orchestrator
    from tests.loops.turn_fakes import ScriptedProvider, chunk
    from tests.tui.test_agent_visibility import app_pair, check_pair, setup_case
    from tests.tui.test_plugin_toggle_skills import DEMO, _command

    install_global_plugins(DEMO)
    setup_case(tmp_path, monkeypatch, "tag")
    provider = ScriptedProvider([chunk("ok")])
    with patch.object(provider_orchestrator, "create", return_value=provider):
        app = AyderApp(resume_conversation=conversation(_restored()), resume_session_id="a1b2-c3d4")
        app.chat_loop.llm = provider
        async with app.run_test() as pilot:
            for command in ("", "/model updated", "/plugin demo"):
                if command:
                    await _command(app, pilot, command)
                assert history(app)[1:] == _restored()[1:]
                check_pair(*app_pair(app), True)
            assert app.model == "updated"
            assert "demo" not in app.chat_loop.config.tool_tags


def test_init_without_resume_builds_system_prompt():
    app = AyderApp(model="test")
    assert app._resuming is False
    assert app.resume_session_id is None
    assert history(app) and history(app)[0]["role"] == "system"


def test_replay_history_dispatches_to_chat_view():
    app = AyderApp(
        model="test", resume_conversation=conversation(_restored()), resume_session_id="a1b2-c3d4"
    )
    chat_view = MagicMock()
    app._replay_history(chat_view)
    chat_view.add_user_message.assert_called_once_with("hi")
    chat_view.add_assistant_message.assert_called_once_with("hello")


class _FakeApp:
    """Stand-in for AyderApp so run_tui can be tested without Textual."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.settled_contexts = []
        self.settled_agents = []
        self.conversation = kwargs.get("resume_conversation") or conversation([
            {"role": "system", "content": "s"},
            {"role": "user", "content": "hi"},
        ])
        self.resume_session_id = kwargs.get("resume_session_id")
        self.model = kwargs.get("model", "test")
        self.safe_mode = kwargs.get("safe_mode", False)
        self.permissions = kwargs.get("permissions") or {"r"}
        self.return_code = 0

    def run(self, **kwargs):
        return None


def test_run_tui_saves_session_on_exit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ayder_cli.tui.AyderApp", _FakeApp)
    from ayder_cli.tui import run_tui

    run_tui(permissions={"r", "w"}, model="m")

    files = list((tmp_path / ".ayder" / "sessions").glob("*.json"))
    assert len(files) == 1


def test_run_tui_reuses_resume_session_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ayder_cli.tui.AyderApp", _FakeApp)
    from ayder_cli.tui import run_tui

    run_tui(
        resume_conversation=conversation([
            {"role": "system", "content": "s"},
            {"role": "user", "content": "hi"},
        ]),
        resume_session_id="a1b2-c3d4",
    )
    assert (tmp_path / ".ayder" / "sessions" / "a1b2-c3d4.json").exists()


def test_run_tui_saves_custom_system_prompt(tmp_path, monkeypatch):
    """Baseline regression (review): the override was never saved."""
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ayder_cli.tui.AyderApp", _FakeApp)
    from ayder_cli.tui import run_tui

    run_tui(system_prompt_override="CUSTOM", resume_session_id="a1b2-c3d4")
    data = json.loads((tmp_path / ".ayder" / "sessions" / "a1b2-c3d4.json").read_text())
    assert data["system_prompt_override"] == "CUSTOM"


def test_resumed_custom_prompt_survives_rebuild():
    """Preservation: a resumed app given the override keeps it in messages[0]."""
    app = AyderApp(
        model="test",
        resume_conversation=conversation(_restored()),
        resume_session_id="a1b2-c3d4",
        system_prompt_override="CUSTOM PERSONA",
    )
    assert history(app)[0]["content"].startswith("CUSTOM PERSONA")


def test_run_tui_saves_active_provider(tmp_path, monkeypatch):
    """Baseline regression (live test): the provider was never saved."""
    import json
    from types import SimpleNamespace

    class _App(_FakeApp):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.config = SimpleNamespace(provider="anthropic")  # e.g. after /provider

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("ayder_cli.tui.AyderApp", _App)
    from ayder_cli.tui import run_tui

    run_tui(resume_session_id="a1b2-c3d4")
    data = json.loads((tmp_path / ".ayder" / "sessions" / "a1b2-c3d4.json").read_text())
    assert data["provider"] == "anthropic"


def test_app_loads_the_given_provider(monkeypatch):
    """New interface: AyderApp(provider=...) builds its runtime from that profile."""
    from ayder_cli.core.config import Config
    from ayder_cli.tui import app as app_module

    seen = []

    def fake_load(provider):
        seen.append(provider)
        return Config()

    monkeypatch.setattr(app_module, "load_config_for_provider", fake_load)
    AyderApp(model="test", provider="anthropic")
    assert seen == ["anthropic"]
