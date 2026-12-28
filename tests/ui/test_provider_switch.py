from types import SimpleNamespace

import pytest

from ayder_cli.core import config as config_module
from ayder_cli.providers import ProviderUnavailableError
from ayder_cli.tui import commands
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.screens import CLISelectScreen
from tests.tui.pilot_wait import until
from tests.tui.test_facts_lifecycle import _type


def test_switch_to_unavailable_provider_keeps_current_state(monkeypatch):
    sentinel_llm = object()
    old_config = SimpleNamespace(model="old-model")
    app = SimpleNamespace(
        config=old_config,
        llm=sentinel_llm,
        chat_loop=SimpleNamespace(llm=sentinel_llm, config=SimpleNamespace(model="old-model")),
    )
    messages = []
    chat_view = SimpleNamespace(add_system_message=messages.append)

    monkeypatch.setattr(commands, "load_config_for_provider", lambda p: SimpleNamespace(model="new"), raising=False)

    def boom(_cfg):
        raise ProviderUnavailableError(
            "anthropic", "anthropic",
            {"openai": True, "ollama": True, "deepseek": True,
             "anthropic": False, "google": False, "glm": False},
        )
    monkeypatch.setattr(commands.provider_orchestrator, "create", boom, raising=False)

    commands._apply_provider_switch(app, "anthropic", chat_view)

    assert app.config is old_config          # not mutated
    assert app.llm is sentinel_llm           # not swapped
    assert messages and "pip install ayder-cli[anthropic]" in messages[0]


_PROFILES = """config_version = "2.0"
[app]
provider = "now"
[llm.now]
driver = "openai"
model = "m"
api_key = "k"
[llm.old]
driver = "openai"
base_url = "api.example.com/v1"
model = "m"
api_key = "k"
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("picked", [True, False], ids=["picker", "by-name"])
async def test_a_profile_that_cannot_load_is_reported_and_the_current_one_stays(
    tmp_path, monkeypatch, picked
):
    """Baseline regression: from the picker, the error of the profile's own settings ends the app."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(_PROFILES)
    said = []
    app = AyderApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(
            commands.ChatView, "add_system_message", lambda self, text, *a, **k: said.append(text)
        )
        if picked:
            await _type(pilot, "/provider")
            await until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
            await pilot.press("down", "enter")
        else:
            await _type(pilot, "/provider old")
        await until(pilot, lambda: said)
        assert app.config.provider == "now"

    [message] = said
    assert message.startswith("Cannot switch to old: base_url: ")
    assert "must start with http" in message
    assert "pydantic" not in message and "\n" not in message
