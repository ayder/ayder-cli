"""The config wizard's pickers answer once (2.5.12 G1.1, D4).

The provider-type list and the model picker answer from message handlers (an option selected, the
filter submitted). Two answer keys queued together (a double-tapped Enter while the app is busy)
reached them before the pop. Opened above the wizard or the profile form, the second dismiss
popped the screen underneath: the wizard vanished without its close callback, or the profile form
went with the unsaved profile in it. Opened alone, it raised ScreenStackError.

Kind: baseline regression, except the ``model-picker-enter-esc`` row: a preservation pin of "Esc beats
a queued Enter", which the picker alone already gave before the fix. Environment: local (no network). Layer: tui, under ``App.run_test()``
with the ayder theme, the real wizard screens reached as ``/config`` reaches them, a temp config
file, and the model list scripted at ``provider_orchestrator.create``. Every assertion is made
after the UI queue has drained.
"""

from __future__ import annotations

import pytest
from textual import events
from textual.app import App
from textual.widgets import Button, Input

from ayder_cli.core import config as config_module
from ayder_cli.core.config_editor import PRESETS
from ayder_cli.providers import provider_orchestrator
from ayder_cli.themes.ayder import AYDER_CSS
from ayder_cli.tui import config_wizard as wiz
from ayder_cli.tui.config_wizard import (
    ConfigWizardScreen,
    ModelPickerScreen,
    ProfileFormScreen,
    ProviderTypeScreen,
)

CONFIG = """\
config_version = "2.0"

[app]
provider = "local"

[llm.local]
driver = "ollama"
base_url = "http://localhost:11434"
model = "qwen3:latest"
num_ctx = 65536
"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / ".ayder" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_DIR", path.parent)
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    return path


class _Provider:
    async def list_models(self):
        return ["llama3", "qwen3:32b"]


@pytest.fixture
def models(monkeypatch):
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg, interaction_sink=None: _Provider())


class _Host(App):
    """Pushes one screen on mount and records what it dismisses with."""

    CSS = AYDER_CSS

    def __init__(self, make_screen) -> None:
        super().__init__()
        self._make_screen = make_screen
        self.results: list = []

    def on_mount(self) -> None:
        self.push_screen(self._make_screen(), self.results.append)


def _stack(app: App) -> list[str]:
    return [type(screen).__name__ for screen in app.screen_stack[1:]]


async def _settle(app: App, pilot) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    await pilot.pause()


async def _keys(app: App, pilot, *keys: str) -> None:
    """Post ``keys`` together, as a paste or a double tap delivers them, then let the app settle."""
    for key in keys:
        app.post_message(events.Key(key, key if len(key) == 1 else None))
    await _settle(app, pilot)


def _wizard() -> ConfigWizardScreen:
    return ConfigWizardScreen(session_provider=lambda: "local", on_switch=lambda name: None)


def _ollama_form() -> ProfileFormScreen:
    preset = PRESETS["ollama"]
    return ProfileFormScreen(
        name="ollama", values=wiz.preset_values(preset), title=f"Add profile - {preset.label}"
    )


# Enter answers through a message the option list posts (OptionSelected), Esc through a binding
# that runs when the key is handled, so of Enter and Esc queued together, Esc answers.
@pytest.mark.parametrize(
    "keys, stack",
    [
        pytest.param(("enter", "enter"), ["ConfigWizardScreen", "ProfileFormScreen"], id="enter-enter"),
        pytest.param(("enter", "escape"), ["ConfigWizardScreen"], id="enter-esc"),
    ],
)
async def test_provider_type_above_the_wizard_answers_once(config_path, keys, stack):
    app = _Host(_wizard)
    async with app.run_test(size=(110, 60)) as pilot:
        await _settle(app, pilot)
        await pilot.press("a")
        await _settle(app, pilot)
        assert _stack(app) == ["ConfigWizardScreen", "ProviderTypeScreen"]
        await _keys(app, pilot, *keys)
        assert _stack(app) == stack
        assert app.results == []  # the wizard was not closed


async def test_model_picker_above_the_form_answers_once(config_path, models):
    app = _Host(_ollama_form)
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        form = app.screen
        form.query_one("#fetch", Button).press()
        await _settle(app, pilot)
        assert isinstance(app.screen, ModelPickerScreen)
        await _keys(app, pilot, "enter", "enter")
        assert app.screen is form
        assert form.query_one("#model", Input).value == "llama3"
        assert app.results == []  # the form was not closed


@pytest.mark.parametrize(
    "make, keys, answer",
    [
        pytest.param(ProviderTypeScreen, ("enter", "enter"), "anthropic", id="provider-type-enter-enter"),
        pytest.param(ProviderTypeScreen, ("enter", "escape"), None, id="provider-type-enter-esc"),
        pytest.param(
            lambda: ModelPickerScreen(["m1", "m2"]), ("enter", "enter"), "m1", id="model-picker-enter-enter"
        ),
        pytest.param(
            lambda: ModelPickerScreen(["m1", "m2"]), ("enter", "escape"), None, id="model-picker-enter-esc"
        ),
    ],
)
async def test_picker_alone_answers_once(make, keys, answer):
    app = _Host(make)
    async with app.run_test(size=(110, 60)) as pilot:
        await _settle(app, pilot)
        await _keys(app, pilot, *keys)
        assert app.results == [answer]
