"""The status bar shows the prompt the server counted (Context 1, step 15).

The used figure is the last reply's prompt, or the running manager's estimate, marked ``~``, where
the server gave no count. The total is that manager's whole budget. Before the first reply, and
after a switch, ``/clear`` or a resume, there is a dash.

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
from ayder_cli.tui.widgets import StatusBar
from tests.loops.turn_fakes import chunk
from tests.tui.test_facts_lifecycle import _PROFILE, Models, _idle, _until
from tests.tui.test_facts_lifecycle import _type as _enter

WIDE = (140, 40)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """Writes the config; ``provider`` is the profile the app starts with."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)

    def write(provider: str, num_ctx: int = 65536) -> None:
        (tmp_path / "config.toml").write_text(
            _PROFILE.replace('provider = "local"', f'provider = "{provider}"\nnum_ctx = {num_ctx}')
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


def _estimate(app) -> str:
    """What the running manager estimates for the messages sent last, as the bar writes it."""
    manager = app.context_manager
    counted = getattr(manager, "_estimated_prompt_tokens", None)
    return StatusBar._fmt_tokens(
        manager.get_stats().total_tokens if counted is None else counted
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["local", "other"], ids=["ollama-manager", "default-manager"])
async def test_measured_zero_and_estimate(profile, monkeypatch, start):
    """Baseline regression: the default manager's estimate stands for every count, and the Ollama
    manager puts its estimate for a zero and an older count for a missing one.

    The manager stays when the profile changes, so the last reply here is one of another server,
    without a count, over the manager that the first one filled."""
    profile(start)
    script = (_reply(14975), _reply(0), _reply(None))
    away = {"local": "other", "other": "local"}[start]
    models = Models(monkeypatch, **{start: script, away: (_reply(None),)})
    async with models.mounted(WIDE) as (app, pilot):
        assert _bar(app) == "—"
        assert (await _send(app, pilot, "one")).startswith("15K/66K ")
        assert (await _send(app, pilot, "two")).startswith("0/66K ")
        assert (await _send(app, pilot, "three")).startswith(f"~{_estimate(app)}/66K ")

        assert await _send(app, pilot, f"/provider {away}") == "—"
        assert (await _send(app, pilot, "four")).startswith(f"~{_estimate(app)}/66K ")


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["local", "other"], ids=["ollama-manager", "default-manager"])
async def test_total_is_the_manager_ceiling(profile, monkeypatch, start):
    """Baseline regression: past the budget the total grew with the used figure, so the bar said
    100 %. The model's served window is another figure and has no part in it."""
    profile(start, num_ctx=2000)
    models = Models(monkeypatch, **{start: (_reply(3000),)})
    async with models.mounted(WIDE) as (app, pilot):
        await models.answer(0, 32768)

        assert await _send(app, pilot, "hi") == "3K/2K (150%)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change, shown",
    [("/provider other", "—"), ("/model m2", "—"), ("/clear", "—"), ("again", "2K/66K (3%)")],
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
        assert await _send(app, pilot, "hi") == "—"
        assert len(parked) == 1
        app._callbacks.on_token_usage = paint
        assert await _send(app, pilot, change) == shown

        app.call_later(parked[0])
        await pilot.pause()
        await pilot.pause()

        assert _bar(app) == shown


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["true", "false"], ids=["wrapped", "bare"])
async def test_legacy_plugin_uses_estimate(profile, tmp_path, monkeypatch, retry):
    """Baseline regression: the estimate for a driver that reports no counts looks like a count."""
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
        assert (await _send(app, pilot, "hi")).startswith(f"~{_estimate(app)}/66K ")
        assert app.messages[-1]["content"] == "hello"


@pytest.mark.asyncio
async def test_resume_starts_unmeasured(profile, tmp_path, monkeypatch):
    """Preservation: a restored history is no measurement, and neither is the limits' answer."""
    profile("local")
    models = Models(monkeypatch, local=(_reply(14975),))
    async with models.mounted(WIDE) as (app, pilot):
        await _send(app, pilot, "hi")
        saved = save_session(app.messages, root=tmp_path, model="m", provider="local")
    session = load_session(saved, tmp_path)

    resumed = AyderApp(model="m", initial_messages=session.messages, resume_session_id=saved)
    before = len(models.asked)
    async with resumed.run_test(size=WIDE) as pilot:
        await pilot.pause()
        assert (_bar(resumed), len(resumed.messages)) == ("—", len(session.messages))
        for position in range(before, len(models.asked)):
            await models.answer(position, 4096)
        await _until(pilot, lambda: not resumed.chat_loop.facts.snapshot.pending)
        await pilot.pause()
        assert _bar(resumed) == "—"
