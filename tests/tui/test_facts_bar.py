"""The status bar shows the prompt the server counted (Context 1, step 15).

The used figure is the last reply's prompt, the total the model's window or the user's cap, the
smaller. Without a count, and after a switch or a resume, it is an estimate by the last count there
was, marked ``~``. Before the first count and after ``/clear`` there is a dash.

The real ``AyderApp`` runs over a real temporary profile; the label is read from the painted
screen. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import re
from functools import partial
from unittest.mock import patch

import pytest

from ayder_cli.context.facts import Usage
from ayder_cli.core import config as config_module
from ayder_cli.core.session import load_session, save_session
from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.orchestrator import DriverCapability
from ayder_cli.tui.app import AyderApp
from tests.conversations import history
from tests.loops.turn_fakes import chunk
from tests.tui.test_facts_lifecycle import _PROFILE, Models, _idle, _until
from tests.tui.test_facts_lifecycle import _type as _enter

WIDE = (140, 40)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """Writes the config, with a cap; ``provider`` is the profile the app starts with."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)

    def write(provider: str) -> None:
        (tmp_path / "config.toml").write_text(
            _PROFILE.replace('provider = "local"', f'provider = "{provider}"')
            .replace("driver =", "max_context_tokens = 65536\ndriver =")
        )

    return write


def _bar(app) -> str:
    """The bar's context figure as painted."""
    rows = [strip.text for strip in app.screen._compositor.render_strips()]
    row = next(row for row in reversed(rows) if "| ctx: " in row)
    return re.split(r" \| |  ", row.split("| ctx: ")[1])[0].strip()


async def _send(app, pilot, text: str) -> str:
    """Send a prompt or a command, let it finish, and read the bar."""
    await _enter(pilot, text)
    await pilot.pause()
    await _idle(app, pilot)
    await pilot.pause()
    return _bar(app)


def _reply(prompt: int | None, *, mapping: bool = True):
    """A reply whose server counted ``prompt`` tokens, in both the new and the old form."""
    reply = chunk("ok")
    if mapping and prompt is not None:
        reply.usage = {"prompt_tokens": prompt, "completion_tokens": 5, "total_tokens": prompt + 5}
    reply.facts = Usage(prompt, 5, None, None, None)
    return [reply]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["local", "other"])
async def test_measured_zero_and_no_count(profile, monkeypatch, start):
    """Baseline regression: a dash hides the window before the first reply, and the estimate where
    the server gave no count."""
    profile(start)
    script = (_reply(14975), _reply(0), _reply(None))
    away = {"local": "other", "other": "local"}[start]
    models = Models(monkeypatch, **{start: script, away: (_reply(None),)})
    async with models.mounted(WIDE) as (app, pilot):
        shown = [_bar(app)]
        for text in ("one", "two", "three", f"/provider {away}", "four"):
            await models.answer_all(65536)  # once there is a count, a request waits for it
            shown.append(await _send(app, pilot, text))

    assert shown == ["—/66K", "15K/66K (23%)", "0/66K (0%)", *["~15K/66K (23%)"] * 3]


@pytest.mark.asyncio
async def test_total_is_the_effective_window(profile, monkeypatch):
    """Baseline regression: the total is the user's cap, also over a model that has less."""
    profile("other")
    models = Models(monkeypatch, other=(_reply(24576),))
    async with models.mounted(WIDE) as (app, pilot):
        await models.answer(0, 32768)

        assert await _send(app, pilot, "hi") == "25K/33K (75%)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change, shown",
    [("/provider other", "~15K/66K (23%)"), ("/model m2", "~15K/66K (23%)"),
     ("/clear", "—/66K"), ("again", "2K/66K (3%)")],
    ids=["provider", "model", "clear", "newer-reply"],
)
async def test_old_paint_cannot_restore_usage(profile, monkeypatch, change, shown):
    """Baseline regression: a paint delivered late brings back the figure of an earlier reply."""
    profile("local")
    models = Models(monkeypatch, local=(_reply(14975), _reply(2000)))
    async with models.mounted(WIDE) as (app, pilot):
        parked, paint = [], app._callbacks.on_token_usage

        def park(total_tokens: int) -> None:
            with patch.object(app, "call_later", lambda call, *args: parked.append(partial(call, *args))):
                paint(total_tokens)

        app._callbacks.on_token_usage = park
        assert await _send(app, pilot, "hi") == "—/66K"
        assert len(parked) == 1
        app._callbacks.on_token_usage = paint
        await models.answer_all(65536)
        assert await _send(app, pilot, change) == shown

        app.call_later(parked[0])
        await pilot.pause()
        await pilot.pause()

        assert _bar(app) == shown


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["true", "false"], ids=["wrapped", "bare"])
async def test_legacy_plugin_shows_no_count(profile, tmp_path, monkeypatch, retry):
    """Baseline regression: a driver that reports no counts has an estimate in the bar."""
    profile("other")
    with (tmp_path / "config.toml").open("a") as file:
        file.write(f"[retry]\nenabled = {retry}\n")
    monkeypatch.setitem(
        provider_orchestrator._capabilities, "openai",
        DriverCapability("tests.providers.test_facts_contract.RegisteredProvider"),
    )
    app = AyderApp()
    async with app.run_test(size=WIDE) as pilot:
        await pilot.pause()
        assert await _send(app, pilot, "hi") == "—/66K"
        assert history(app)[-1]["content"] == "hello"


@pytest.mark.asyncio
async def test_resume_starts_unmeasured(profile, tmp_path, monkeypatch):
    """Baseline regression: a dash, though the session knows what its last reply came to. It is an
    estimate now, also once the limits are known."""
    profile("local")
    models = Models(monkeypatch, local=(_reply(14975),))
    async with models.mounted(WIDE) as (app, pilot):
        await _send(app, pilot, "hi")
        saved = save_session(app.conversation, root=tmp_path, model="m", provider="local")
    session = load_session(saved, tmp_path)

    before = len(models.asked)
    async with models.mounted(
        WIDE, model="m", resume_conversation=session.conversation, resume_session_id=saved
    ) as (resumed, pilot):
        await pilot.pause()
        assert (_bar(resumed), len(history(resumed))) == ("~15K/66K (23%)", 3)
        for position in range(before, len(models.asked)):
            await models.answer(position, 32768)
        await _until(pilot, lambda: not resumed.chat_loop.facts.snapshot.pending)
        await pilot.pause()
        assert _bar(resumed) == "~15K/33K (46%)"
