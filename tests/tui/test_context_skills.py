"""A skill is active only where a prompt still fits beside its text, and agent results go out of
sight only when a skill really came or went (Context 2, step 12, A11c, A17, R6).

The server counts four characters a token, see ``CountingProvider``. Environment: local-faked.
Layer: tui.
"""

from __future__ import annotations

import threading

import pytest

from ayder_cli.core.skills import render_skill_block
from ayder_cli.tui.screens import CLISelectScreen
from tests.agents.test_integration import calls, role
from tests.conversations import history
from tests.loops.turn_fakes import (
    PARK_TIMEOUT,
    CountingProvider,
    ScriptedProvider,
    Stall,
    chunk,
    window_with,
)
from tests.tui.pilot_wait import until
from tests.tui.test_agent_contexts import dispatch, entered, project
from tests.tui.test_agent_visibility import wait_for_child
from tests.tui.test_manual_context import FIRST, _lines, _type
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit

BODY = ("Alpha says so. " * 1000).strip()
LOAD = ("skill", {"action": "load", "name": "alpha"})
SHORTEST = {"role": "user", "content": "x"}


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def _app(tmp_path, monkeypatch, *script, counts_from=0):
    """The app with the skill alpha, 15,000 characters long, and an agent that finds something."""
    main = CountingProvider(*script, counts_from=counts_from)
    env, app = project(
        tmp_path, monkeypatch, ScriptedProvider([chunk("the finding")]), main, skill=True
    )
    role(env.work / ".ayder/agents")
    (env.work / "notes.txt").write_text("a note")
    (env.work / ".ayder/skills/alpha/SKILL.md").write_text(BODY)
    return env, app, main


def _active(app) -> list[str]:
    return [skill.name for skill in app.conversation.snapshot.skills()]


async def _serve(app, pilot, main, window: int) -> None:
    main.serve(window)
    await until(pilot, lambda: not app.chat_loop.facts.snapshot.pending)


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["picker", "command"])
@pytest.mark.parametrize("short", ["thousand-tokens", "nothing-left", "one-character-left"])
async def test_picker_and_command_guard(tmp_path, monkeypatch, short, via):
    """Baseline regression: the skill is loaded, and no later prompt would fit. The window becomes
    known after the user has opened the picker."""
    env, app, main = _app(tmp_path, monkeypatch, [chunk("Hello.")])
    context, skill_file = app.chat_loop.context, env.work / ".ayder/skills/alpha/SKILL.md"

    def request_chars(*more) -> int:
        [info] = [skill for skill in app.registry.skill_scope.all_skills() if skill.name == "alpha"]
        text = render_skill_block(info)
        return context.budget.render([*app.conversation.snapshot.prefix(text), *more])

    async with app.run_test() as pilot:
        await _submit(app, pilot, "Hi")
        prompt = [] if short == "one-character-left" else [SHORTEST]
        left = 1 if short == "one-character-left" else 0
        # Four characters are a token: the text ends where the count comes out even.
        skill_file.write_text(BODY + "y" * (-(request_chars(*prompt) + left) % 4))
        window = (request_chars(*prompt) + left) // 4
        assert window * 4 == request_chars(*prompt) + left
        if short == "thousand-tokens":
            window -= 1000

        before, generation = history(app), app._agent_registry.current_generation
        if via == "picker":
            app._handle_command("/skill")
            await until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
            await _serve(app, pilot, main, window)
            await pilot.press("enter")
            await _settle(app, pilot)
        else:
            await _serve(app, pilot, main, window)
            await _command(app, pilot, "/skill alpha")

        assert (_active(app), history(app)) == ([], before)
        assert "'alpha' was not loaded" in _lines(app) and f"{window:,} tokens" in _lines(app)
        assert app._agent_registry.current_generation == generation
        await _submit(app, pilot, "And now?")
        assert main.requests[-1] == [*before, {"role": "user", "content": "And now?"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["picker", "command"])
async def test_a_skill_that_fits_is_loaded(tmp_path, monkeypatch, via):
    """Preservation: one token below the window is enough."""
    _, app, main = _app(tmp_path, monkeypatch, [chunk("Hello.")])
    async with app.run_test() as pilot:
        await _submit(app, pilot, "Hi")
        generation = app._agent_registry.current_generation
        size = app.chat_loop.context.budget.size
        await _serve(app, pilot, main, int(size(app.conversation.snapshot.view())) + 5000)
        if via == "picker":
            app._handle_command("/skill")
            await until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
            await pilot.press("enter")
            await _settle(app, pilot)
        else:
            await _command(app, pilot, "/skill alpha")
        assert _active(app) == ["alpha"]
        assert app._agent_registry.current_generation == generation + 1
        await _submit(app, pilot, "And now?")
        assert BODY in main.requests[-1][-2]["content"]


@pytest.mark.asyncio
async def test_a_late_limit_lets_go_of_a_skill(tmp_path, monkeypatch):
    """Baseline regression: the skill goes on being sent, and no prompt fits any more. Its call
    keeps an answer, its sibling's stays as it was, and agent results stay in sight."""
    _, app, main = _app(
        tmp_path, monkeypatch,
        [calls(LOAD, ("read_file", {"file_path": "notes.txt"}))], [chunk("Done.")],
        counts_from=1,
    )
    agents = app._agent_registry
    async with app.run_test() as pilot:
        await _submit(app, pilot, "Load it.")
        assert _active(app) == ["alpha"]
        generation, sent = agents.current_generation, main.requests[-1]
        size = app.chat_loop.context.budget.size([*app.conversation.snapshot.prefix(), SHORTEST])
        await _serve(app, pilot, main, int(size) - 1000)
        await _submit(app, pilot, "And now?")

        request = main.requests[-1]
        loaded, read = [i for i, m in enumerate(sent) if m["role"] == "tool"]
        assert BODY in sent[loaded]["content"] and "Alpha says so." not in str(request)
        assert {**request[loaded], "content": ""} == {**sent[loaded], "content": ""}
        assert request[read] == sent[read] and request[-1]["content"] == "And now?"
        assert _active(app) == [] and "Skill 'alpha' is not active any more" in _lines(app)
        assert agents.current_generation == generation


async def _found(app, pilot) -> int:
    """An agent's run whose result can be read. Returns the generation it belongs to."""
    await dispatch(app)
    await wait_for_child(app, pilot, 1)
    assert app._agent_registry.read_result(1)["result"] == "the finding"
    return app._agent_registry.current_generation


def _held(app, name: str) -> tuple[threading.Event, threading.Event, list[str]]:
    """Calls of this tool wait in their worker: when one waits, what lets it go, and the tools
    that have ended."""
    waits, release, ended = threading.Event(), threading.Event(), []

    def begin(tool: str, args: dict) -> None:
        if tool == name:
            waits.set()
            assert release.wait(PARK_TIMEOUT)

    app.registry.add_pre_execute_callback(begin)
    app.registry.add_post_execute_callback(lambda done: ended.append(done.tool_name))
    return waits, release, ended


@pytest.mark.asyncio
@pytest.mark.parametrize("fate", ["accepted", "withheld", "abandoned"])
async def test_generation_follows_committed_change(tmp_path, monkeypatch, fate):
    """Baseline regression: the worker that reads the skill hides agent results at once, whatever
    becomes of the load."""
    batch = calls(LOAD, ("read_file", {"file_path": "notes.txt"}))
    _, app, main = _app(
        tmp_path, monkeypatch, [chunk("Noted.")], [chunk("I know.")], [batch], [chunk("Done.")],
        counts_from=2 if fate == "withheld" else 4,
    )
    agents = app._agent_registry
    waits, release, ended = _held(app, "skill" if fate == "abandoned" else "read_file")
    async with app.run_test() as pilot:
        await _submit(app, pilot, "Hi")
        generation = await _found(app, pilot)
        await _type(app, pilot, "Load it.")
        try:
            await until(pilot, waits.is_set)
            if fate == "abandoned":
                app.action_cancel()
                await _settle(app, pilot)
            else:
                await until(pilot, lambda: "skill" in ended)
            if fate == "withheld":
                await _serve(app, pilot, main, window_with(app.chat_loop, 100))
            assert agents.current_generation == generation
        finally:
            release.set()
        await until(pilot, lambda: "skill" in ended and "read_file" in ended)
        await _settle(app, pilot)

        accepted = fate == "accepted"
        assert _active(app) == (["alpha"] if accepted else [])
        assert agents.current_generation == generation + accepted
        assert (agents.read_result(1) is None) is accepted


@pytest.mark.asyncio
async def test_a_withheld_unload_counts(tmp_path, monkeypatch):
    """Baseline regression: the result goes in whole. The skill leaves the summary message that
    carried it although there is no space left to say so."""
    unload = ("skill", {"action": "unload", "name": "alpha"})
    _, app, main = _app(
        tmp_path, monkeypatch,
        [chunk("Noted.")], [chunk("THE SUMMARY")], [chunk("I know.")],
        [calls(unload, ("read_file", {"file_path": "notes.txt"}))], [chunk("Done.")],
        counts_from=3,
    )
    agents = app._agent_registry
    waits, release, ended = _held(app, "read_file")
    async with app.run_test() as pilot:
        await _command(app, pilot, "/skill alpha")
        await _submit(app, pilot, FIRST)
        await _command(app, pilot, "/compact")
        generation = await _found(app, pilot)
        await _type(app, pilot, "Unload it.")
        try:
            await until(pilot, waits.is_set)
            await until(pilot, lambda: "skill" in ended)
            assert "Alpha says so." in str(main.requests[-1])
            await _serve(app, pilot, main, window_with(app.chat_loop, 1))
        finally:
            release.set()
        await _settle(app, pilot)

        system, summary = main.requests[-1][:2]
        assert "THE SUMMARY" in summary["content"] and "Alpha says so." not in str(main.requests[-1])
        told = [m["content"] for m in main.requests[-1] if m["role"] == "tool"]
        assert len(told) == 2 and all("This call ran" in text for text in told)
        assert _active(app) == [] and agents.current_generation == generation + 1


@pytest.mark.asyncio
async def test_a_skill_with_a_command_counts_once_answered(tmp_path, monkeypatch):
    """Baseline regression: it hides agent results before the server has taken the request."""
    held = Stall()
    _, app, main = _app(
        tmp_path, monkeypatch, [chunk("Noted.")], [chunk("I know.")], [held, chunk("Done.")],
        counts_from=3,
    )
    agents = app._agent_registry
    async with app.run_test() as pilot:
        await _submit(app, pilot, "Hi")
        generation = await _found(app, pilot)
        app._handle_command("/skill alpha do it")
        try:
            await entered(held)
            assert main.requests[-1][-1]["content"].endswith("do it")
            assert agents.current_generation == generation
        finally:
            held.release.set()
        await _settle(app, pilot)
        assert _active(app) == ["alpha"] and agents.current_generation == generation + 1
