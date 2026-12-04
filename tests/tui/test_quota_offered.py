"""/help and Tab completion offer /quota only on evren (2.5.13 command-output plan, step 4).

/quota answers only while the active profile's base URL is the evren gateway;
under any other profile /help and completion offered it anyway. Typing it
there still answers "available for the evren profile only".

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider;
the profile is a Config the app loads, as from config.toml.
"""

from __future__ import annotations

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui import commands
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.providers.test_evren_limits import EVREN

PROFILES = {
    "local": Config(provider="local", driver="openai", base_url="https://llm.test/v1",
                    api_key="k", model="m", tool_tags=["core"]),
    "evren": Config(provider="evren", driver="openai", base_url=EVREN,
                    api_key="k", model="m", tool_tags=["core"]),
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _app(monkeypatch, tmp_path, profile: str) -> AyderApp:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider", PROFILES.__getitem__)
    monkeypatch.setattr(commands, "load_config_for_provider", PROFILES.__getitem__)
    monkeypatch.setattr(commands, "list_provider_profiles", lambda: sorted(PROFILES))
    app = AyderApp(model="m", provider=profile)
    app.chat_loop.llm = ScriptedProvider([chunk(content="unused")])
    return app


async def _type(app, pilot, text: str) -> str:
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = text
    await pilot.press("enter")
    for _ in range(200):
        await pilot.pause()
        if not app.is_turn_running and app._requests.empty():
            break
    for _ in range(5):
        await pilot.pause()
    rows = [strip.text.strip() for strip in app.screen._compositor.render_strips()]
    start = max(i for i, row in enumerate(rows) if row == f"> {text}") + 1
    end = next(i for i in range(start, len(rows)) if rows[i].startswith("━"))
    return "\n".join(row for row in rows[start:end] if row)


def _completion(app, text: str) -> str | None:
    box = app.query_one("#chat-input", _SubmitTextArea)
    box._reset_tab_cycle()
    return box._next_tab_completion(text)


@pytest.mark.anyio
async def test_another_profile_is_not_offered_quota(monkeypatch, tmp_path):
    """Baseline regression: /help and completion offered /quota everywhere."""
    app = _app(monkeypatch, tmp_path, "local")
    async with app.run_test(size=(120, 60)) as pilot:
        shown = await _type(app, pilot, "/help")
        assert "/quota" not in shown
        assert _completion(app, "/qu") is None


@pytest.mark.anyio
async def test_the_evren_profile_is_offered_quota(monkeypatch, tmp_path):
    """Preservation: on evren both offer it."""
    app = _app(monkeypatch, tmp_path, "evren")
    async with app.run_test(size=(120, 60)) as pilot:
        shown = await _type(app, pilot, "/help")
        assert "/quota" in shown
        assert _completion(app, "/qu") == "/quota"


@pytest.mark.anyio
async def test_switching_to_evren_offers_quota(monkeypatch, tmp_path):
    """New interface: /provider updates what completion offers, both ways."""
    app = _app(monkeypatch, tmp_path, "local")
    async with app.run_test(size=(120, 60)) as pilot:
        await _type(app, pilot, "/provider evren")
        assert _completion(app, "/qu") == "/quota"
        await _type(app, pilot, "/provider local")
        assert _completion(app, "/qu") is None


@pytest.mark.anyio
async def test_typing_quota_on_another_profile_still_says_why(monkeypatch, tmp_path):
    """Preservation: the command itself still answers."""
    app = _app(monkeypatch, tmp_path, "local")
    async with app.run_test(size=(120, 60)) as pilot:
        shown = await _type(app, pilot, "/quota")
    assert "/quota is available for the evren profile only." in shown
