"""What the bar and /context say of the context (Context 2, step 16, A9, A25, A30, A38, A39).

The bar has the prompt of the last reply as the server counted it. After a compaction, a switch or
a resume it is an estimate, marked ``~``, until the next reply. /context says where the window and
the room for a reply come from, and what the last summary cost.

The bar is read from the painted screen. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from ayder_cli.context.facts import UNKNOWN_LIMITS
from ayder_cli.core import config as config_module
from tests.agents.test_integration import calls
from tests.loops.turn_fakes import LimitedProvider, ScriptedProvider, Stall, chunk
from tests.tui.test_agent_contexts import entered, project
from tests.tui.test_context_command import _stats
from tests.tui.test_context_resume import LARGE, READ, Sessions, _talked
from tests.tui.test_facts_bar import WIDE, _bar, _reply, _send
from tests.tui.test_facts_lifecycle import _PROFILE, Models
from tests.tui.test_manual_context import SUPPLIED, _lines, _type
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    path.write_text(_PROFILE)
    return path


async def _painted(app, pilot) -> str:
    await pilot.pause()
    await pilot.pause()
    return _bar(app)


async def _context(app, pilot) -> list[str]:
    """The lines that /context adds to the chat, without Markdown's escapes."""
    before = len(_lines(app).splitlines())
    await _command(app, pilot, "/context")
    return _lines(app).replace("\\", "").splitlines()[before:]


def _k(tokens: int) -> str:
    return f"{tokens / 1000:.0f}K"


@pytest.mark.asyncio
async def test_display_follows_owner(config, monkeypatch):
    """Baseline regression (A30, A38): one unknown figure hides the other, a window that arrives
    after the reply is not shown, and neither is an estimate after a switch."""
    models = Models(monkeypatch, local=(_reply(14975),), other=(_reply(2000),))
    async with models.mounted(WIDE) as (app, pilot):
        shown = [_bar(app), await _send(app, pilot, "hi")]
        await models.answer(1, 32768)  # the lookup after an Ollama server's first reply
        shown += [await _painted(app, pilot), await _send(app, pilot, "/provider other")]
        await models.answer(2, 100_000)
        shown += [await _painted(app, pilot), await _send(app, pilot, "again")]
        shown += [await _send(app, pilot, "/clear")]

    assert shown == [
        "—/—", "15K/—", "15K/33K (46%)", "~15K/—", "~15K/100K (15%)", "2K/100K (2%)", "—/100K",
    ]


@pytest.mark.asyncio
async def test_the_caps_are_named(config, monkeypatch):
    """Baseline regression (A39): /context knows nothing of the user's caps."""
    config.write_text(_PROFILE.replace(
        "driver =", "max_context_tokens = 65536\nmax_output_tokens = 2048\ndriver ="
    ))
    models = Models(monkeypatch)
    async with models.mounted(WIDE) as (app, pilot):
        assert await _painted(app, pilot) == "—/66K"
        said = await _context(app, pilot)
        assert "- Window: 65,536 (max_context_tokens)" in said
        assert "- Room for a reply: 2,048 (max_output_tokens)" in said
        assert "- Number: 0" in said

        await models.answer(0, 32768)
        assert await _painted(app, pilot) == "—/33K"
        assert "- Window: 32,768 (loaded by the server)" in await _context(app, pilot)


def test_refusal_and_resume(tmp_path, monkeypatch):
    """Baseline regression (A25, A38, A39): the window that a refusal names is not shown as such,
    and the bar goes on with the count from before the compaction. A resumed session starts with
    an estimate."""
    sessions, held = Sessions(tmp_path, monkeypatch), Stall()
    server = LimitedProvider(
        [chunk("Hello.")], [held, chunk("Fine.")], limits=UNKNOWN_LIMITS, holds=16_384
    )
    shown: dict[str, object] = {}

    async def talk(app, pilot):
        _talked(app, 4, 10_000)
        await _submit(app, pilot, "Hi")
        shown["reply"] = _bar(app)
        await _type(app, pilot, "And this: " + "y" * 14_000)
        await entered(held)
        shown["compacted"] = await _painted(app, pilot)
        held.release.set()
        await _settle(app, pilot)
        shown["next"], shown["said"] = await _painted(app, pilot), await _context(app, pilot)

    sessions.run(server, talk)
    first, last = server.sizes[0], server.sizes[-1]
    assert server.kinds[1] == "refused request" and server.kinds[-1] == "request"
    assert shown["reply"] == f"{_k(first)}/—"
    assert shown["compacted"] == f"~{_k(last)}/16K ({last / 16_384 * 100:.0f}%)"
    assert shown["next"] == f"{_k(last)}/16K ({last / 16_384 * 100:.0f}%)"
    for line in (
        "- Window: 16,384 (named by the server in a refusal)",
        "- Room for a reply: 500 (longest reply since the last compaction)",
        "- Number: 1",
    ):
        assert line in shown["said"], shown["said"]

    again = LimitedProvider([chunk("Good.")], limits=None)

    async def resume(app, pilot):
        shown["resumed"] = await _painted(app, pilot)
        again.serve(200_000)
        await pilot.pause()
        shown["known"] = await _painted(app, pilot)
        await _submit(app, pilot, "Go on.")
        shown["counted"] = await _painted(app, pilot)

    sessions.run(again, resume)
    size = again.sizes[-1]
    assert [shown[key] for key in ("resumed", "known", "counted")] == [
        f"~{_k(size)}/—", f"~{_k(size)}/200K ({size / 2000:.0f}%)",
        f"{_k(size)}/200K ({size / 2000:.0f}%)",
    ]


class CachingServer(LimitedProvider):
    """Reads all of a prompt but 100 tokens from its cache."""

    async def stream_with_tools(self, *args, **kwargs):
        async for item in super().stream_with_tools(*args, **kwargs):
            if item.facts:
                item.facts = replace(item.facts, cached_tokens=item.facts.prompt_tokens - 100)
            yield item


@pytest.mark.asyncio
async def test_summary_usage_survives_reply(tmp_path, monkeypatch):
    """Baseline regression (A39): nothing tells how often the context was compacted, or what that
    cost. Each compaction is one line in the chat, however many requests it took."""
    server = CachingServer(
        [chunk("Hello.")], [chunk("Fine.")], [calls(SUPPLIED)], [chunk("Folded.")], [calls(READ)],
        limits=None,
    )
    server.serve(LARGE.window)
    env, app = project(tmp_path, monkeypatch, ScriptedProvider([chunk("unused")]), server)
    (env.work / "notes.txt").write_text("\n".join(["z" * 99] * 320))

    def summaries() -> tuple:
        """How many compactions there were, the last one's request, and the lines about them."""
        stats, lines = _stats(app), _lines(app).splitlines()
        told = [line for line in lines if line.startswith(("Context compacted", "The context was"))]
        return stats.get("compactions"), stats.get("last_summary"), len(told)

    async with app.run_test(size=WIDE) as pilot:
        await _submit(app, pilot, "Hi")
        assert summaries() == (0, None, 0)

        _talked(app, 8, 8_000)
        server.holds = server.sizes[0] + 14_000
        await _command(app, pilot, "/compact")
        assert server.kinds.count("summary") == 2
        size = server.sizes[-1]
        cost = {"prompt_tokens": size, "cached_tokens": size - 100}
        assert summaries() == (1, cost, 1)
        assert (await _painted(app, pilot)).startswith("~")

        await _submit(app, pilot, "Go on.")
        assert summaries() == (1, cost, 1)
        assert _stats(app)["last_reply"]["prompt_tokens"] == server.sizes[-1] != size
        said = f"- Last summary request: prompt tokens: {size:,} · from cache: {size - 100:,}"
        assert said in await _context(app, pilot)

        server.summaries = [""]
        await _command(app, pilot, "/compact")  # brings nothing, so the one before is the last
        assert summaries() == (1, cost, 2)

        await _submit(app, pilot, "Fold it.")
        assert summaries() == (2, None, 3)
        assert "- Last summary request: unavailable" in await _context(app, pilot)

        server.holds = server.sizes[0] + 3_000  # loaded anew, with less room
        await _submit(app, pilot, "Read it.")
        assert "read_file" in app.conversation.snapshot.checkpoint.text
        assert summaries() == (3, None, 4)
        await _command(app, pilot, "/clear")
        assert _stats(app)["compactions"] == 0
