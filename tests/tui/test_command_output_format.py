"""Command output reads as Markdown (2.5.13 command-output plan, step 3).

/context stats and /context list printed the context tool's raw JSON, and
/agent list a plain system line; /tools cut each description at 100
characters onto one bullet. They now draw as Markdown: lists and tables.

Layer: tui, the real AyderApp under ``run_test()`` with a scripted provider,
the real ``context`` tool and agent registry; the rows checked are painted.
"""

from __future__ import annotations

import re

import pytest

from ayder_cli.core.config import Config
from ayder_cli.tui import app as app_module
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.loops.turn_fakes import ScriptedProvider, chunk


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_app(monkeypatch, tmp_path, **config) -> AyderApp:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app_module, "load_config_for_provider",
                        lambda provider: Config(tool_tags=["core"], **config))
    app = AyderApp(model="test", provider="test")
    app.chat_loop.llm = ScriptedProvider([chunk(content="unused")])
    return app


@pytest.fixture
def app(monkeypatch, tmp_path):
    from tests.agents.test_catalog import agent_files

    agent_files(tmp_path, coder="x")
    app = _make_app(monkeypatch, tmp_path)
    app.registry.execute(
        "context", {"action": "save", "name": "handoff", "content": "Where we left off."}
    )
    return app


async def _type(app, pilot, text: str) -> list[str]:
    """Type ``text`` and Enter; the painted rows of what it posts."""
    box = app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    await pilot.pause()
    box.text = text
    await pilot.press("enter")
    for _ in range(15):
        await pilot.pause()
    rows = [strip.text.rstrip() for strip in app.screen._compositor.render_strips()]
    start = max(i for i, row in enumerate(rows) if row.strip() == f"> {text}") + 1
    end = next(i for i in range(start, len(rows)) if rows[i].strip().startswith("━"))
    return [row for row in rows[start:end] if row.strip()]


@pytest.mark.anyio
async def test_context_stats_reads_as_a_list(app):
    """Baseline regression: the stats were the tool's JSON."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(row.strip() for row in await _type(app, pilot, "/context stats"))
    assert "{" not in text and '"total_tokens"' not in text
    assert "Context" in text
    assert "• Tokens: 0 of 65,536 (0.0%)" in text
    assert "• Messages: 0 · compactions: 0 (0 messages compacted)" in text
    assert "• Cache: n/a" in text
    assert "• Saved contexts: 1" in text


@pytest.mark.anyio
async def test_context_list_reads_as_a_table(app):
    """Baseline regression: the slots were the tool's JSON."""
    async with app.run_test(size=(120, 50)) as pilot:
        rows = await _type(app, pilot, "/context list")
    text = "\n".join(rows)
    assert '"name":' not in text
    header = next(row for row in rows if "Name" in row)
    assert re.search(r"│\s*Name\s*│\s*Saved\s*│\s*Size\s*│", header)
    slot = next(row for row in rows if "handoff" in row)
    assert re.search(r"│\s*handoff\s*│\s*\d{4}-\d\d-\d\d \d\d:\d\d\s*│\s*\d+ B\s*│", slot)


@pytest.mark.anyio
async def test_no_saved_contexts_says_so(monkeypatch, tmp_path):
    """New interface: an empty list is a sentence, not `[]`."""
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(await _type(app, pilot, "/context list"))
    assert "No saved contexts." in text


@pytest.mark.anyio
async def test_agent_list_reads_as_a_list(app):
    """Baseline regression: a plain system line with indented names."""
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(row.strip() for row in await _type(app, pilot, "/agent list"))
    assert "# Configured agents" not in text
    assert "Agents" in text
    assert "• coder — idle" in text


def _tool_cells(rows: list[str]) -> dict[str, int]:
    """Each table row's tool name -> the number of painted lines it takes."""
    cells: dict[str, int] = {}
    name = None
    for row in rows:
        if "├" in row or "└" in row or "┌" in row:
            name = None
            continue
        match = re.match(r"\s*│\s*(\S*)\s*│", row)
        if not match:
            continue
        if match.group(1) and name is None:
            name = match.group(1)
            cells[name] = 0
        if name is not None:
            cells[name] += 1
    cells.pop("Tool", None)
    return cells


@pytest.mark.anyio
@pytest.mark.parametrize("width", [80, 120])
async def test_tools_is_a_table_with_descriptions_of_at_most_three_lines(app, width):
    """Baseline regression: one bullet per tool, cut at 100 characters."""
    names = [s["function"]["name"]
             for s in app.registry.get_schemas(tags=app.chat_loop.config.tool_tags)]
    async with app.run_test(size=(width, 200)) as pilot:
        rows = await _type(app, pilot, "/tools")
    cells = _tool_cells(rows)
    assert set(cells) == set(names)
    assert max(cells.values()) <= 3
    assert any(row.rstrip(" │").endswith("…") for row in rows)
    assert not [row for row in rows if "..." in row]
    assert any("<text>" in row for row in rows)  # read_file's "<line_no>: <text>": not read as HTML


def test_a_hand_made_slot_stays_in_its_cells():
    """Baseline regression (review 2, n3): a pipe in saved_at shifted the row,
    and asterisks in a name became emphasis."""
    from markdown_it import MarkdownIt

    from ayder_cli.tui.commands import format_context_list

    html = MarkdownIt("commonmark").enable("table").render(format_context_list([
        {"name": "we|ird<b>*x*", "saved_at": "|a|b|c|d|e|f|", "size_bytes": 5, "unreadable": True},
    ]))
    row = html.split("<tbody>")[1]
    assert row.count("<td>") == 3
    assert "we|ird&lt;b&gt;*x* (unreadable)" in row and "<em>" not in row


@pytest.mark.anyio
async def test_an_agent_name_with_a_backtick_shows_whole(monkeypatch, tmp_path):
    """Baseline regression (review 2, n3): a backtick broke the code span."""
    from tests.agents.test_catalog import agent_files

    agent_files(tmp_path, **{"co`der": "x"})
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 50)) as pilot:
        text = "\n".join(row.strip() for row in await _type(app, pilot, "/agent list"))
    assert "• co`der" in text


@pytest.mark.anyio
async def test_slash_dispatch_catalog_errors(monkeypatch, tmp_path):
    folder = tmp_path / ".ayder/agents"
    folder.mkdir(parents=True)
    (folder / "coder.md").touch()
    (folder / "bad.md").write_text("---\n")
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 50)) as pilot:
        bad = " ".join(await _type(app, pilot, "/agent bad review"))
        ghost = " ".join(await _type(app, pilot, "/agent ghost review"))
        assert "bad.md" in bad and "unclosed" in bad
        assert "bad" in ghost and "coder" in ghost
        assert app._agent_registry.snapshot() == []
        assert not app.chat_loop.llm.calls


@pytest.mark.anyio
async def test_agent_problem_in_picker_list_and_call(tmp_path, monkeypatch):
    from tests.agents.test_catalog import agent_files

    files = agent_files(tmp_path, coder="x", bad="---\n")
    cause = files.scan().problems["bad"]
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(130, 50)) as pilot:
        app._handle_command("/agent")
        await pilot.pause()
        picker = app.screen._render_list().plain
        await pilot.press("escape")
        listing = " ".join(await _type(app, pilot, "/agent list"))
        for text in (picker, listing):
            assert "coder" in text and cause in text
        agent_files(tmp_path, spaces='---\ndescription="   "\n---')
        app._handle_command("/agent")
        await pilot.pause()
        text = app.screen._render_list().plain
        assert "spaces" in text and "coder" in text and cause in text
        await pilot.press("escape")


@pytest.mark.anyio
@pytest.mark.parametrize("folder", [".ayder", ".ayder/agents"])
async def test_agent_folder_problem_in_both_views(tmp_path, monkeypatch, folder):
    from ayder_cli.tui.screens import AgentListScreen
    from tests.agents.test_catalog import agent_files

    project = tmp_path / "project"
    project.mkdir()
    files = agent_files(project, coder="x")
    outside = tmp_path / "outside"
    target = outside / "agents" if folder == ".ayder" else outside
    target.mkdir(parents=True)
    (target / "sentinel.md").touch()
    monkeypatch.setattr(AgentListScreen, "REFRESH_INTERVAL", 0.05)
    app = _make_app(monkeypatch, project)
    async with app.run_test(size=(130, 50)) as pilot:
        app._handle_command("/agent")
        await pilot.pause()
        assert "coder" in app.screen._render_list().plain
        link = project / folder
        link.rename(tmp_path / "old")
        link.symlink_to(outside)
        await pilot.pause(0.2)
        refreshed = app.screen._render_list().plain
        await pilot.press("escape")
    problem = files.scan().problem
    other = _make_app(monkeypatch, project)
    async with other.run_test(size=(130, 50)) as pilot:
        picker = " ".join(await _type(other, pilot, "/agent"))
        listing = " ".join(await _type(other, pilot, "/agent list"))
        for text in (picker, listing, refreshed):
            assert text.count(problem) == 1
            assert "sentinel" not in text and "import" not in text and "coder" not in text


@pytest.mark.anyio
@pytest.mark.parametrize("remove", [False, True])
async def test_empty_catalog_suggests_import(tmp_path, monkeypatch, remove):
    from ayder_cli.tui.screens import AgentListScreen
    from tests.agents.test_catalog import agent_files

    if remove:
        agent_files(tmp_path, coder="x")
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(120, 50)) as pilot:
        if remove:
            (tmp_path / ".ayder/agents/coder.md").unlink()
        for command in ("/agent", "/agent list"):
            app._handle_command(command)
            await pilot.pause()
            assert not isinstance(app.screen, AgentListScreen)
            text = "\n".join(s.text for s in app.screen._compositor.render_strips())
            assert "ayder agent import" in text
            assert "~/.ayder/agents/" in text and "--project" in text


@pytest.mark.anyio
async def test_sources_and_partial_problem(tmp_path, monkeypatch):
    from pathlib import Path

    from tests.agents.test_catalog import agent_files

    agent_files(tmp_path, coder="x")
    agent_files(Path.home(), reader="x", broken="---\n")
    home = Path.home() / ".ayder/agents"
    app = _make_app(monkeypatch, tmp_path)
    async with app.run_test(size=(140, 50)) as pilot:
        listing = "\n".join(await _type(app, pilot, "/agent list"))
        app._handle_command("/agent")
        await pilot.pause()
        for text in (listing, app.screen._render_list().plain):
            for name, source in [("coder", "project"), ("reader", "user"), ("broken", "user")]:
                assert any(name in row and source in row for row in text.splitlines())
        home.rename(home.with_name("backup"))
        home.touch()
        app.screen._on_tick()
        refreshed = app.screen._render_list().plain
        await pilot.press("escape")
        for text in (refreshed, "\n".join(await _type(app, pilot, "/agent list"))):
            assert "coder" in text and "reader" not in text
            assert text.count("~/.ayder/agents") == 1
