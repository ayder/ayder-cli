"""What of a conversation a session file keeps (Context 2, step 15, A3, A4, A23, A26, A27, R2, R6).

ayder is quit and started again with ``--resume``, through its own command line, exit and file.
The server counts a token for every four characters. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter

import pytest

from ayder_cli.context.facts import Limits
from ayder_cli.core.session import messages_to_replay_items
from tests.agents.test_integration import calls
from tests.conversations import history
from tests.loops.turn_fakes import LimitedProvider, ScriptedProvider, Stall, chunk, window_with
from tests.tui.pilot_wait import until
from tests.tui.test_agent_contexts import entered, exit_project, headless, saved
from tests.tui.test_context_skills import BODY, LOAD, SHORTEST, _active, _held, _serve
from tests.tui.test_manual_context import _lines, _type, _type_ahead
from tests.tui.test_plugin_toggle_skills import _command, _settle, _submit

LARGE = Limits(1_048_576, None, None, {"window": "model list"})
READ = ("read_file", {"file_path": "notes.txt"})
UNLOAD = ("skill", {"action": "unload", "name": "alpha"})
GO_ON = {"role": "user", "content": "Go on."}


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


class Sessions:
    """One session after the other, each the resumed one before it, in a project with a skill of
    15,000 characters and a file."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.env, self.monkeypatch = exit_project(tmp_path, monkeypatch), monkeypatch
        config = self.env.cfg.read_text()
        self.env.cfg.write_text(config.replace("[app]", '[app]\nskills=["alpha"]'))
        skill = self.env.work / ".ayder/skills/alpha/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\ndescription: d\n---\n{BODY}")
        (self.env.work / "notes.txt").write_text("a note")
        self.stem = None

    def run(self, server, scenario, **options):
        """Returns the app, which has been quit."""
        app = headless(
            self.monkeypatch, ScriptedProvider([chunk("unused")]), scenario,
            main=server, resume=self.stem, **options,
        )
        self.file = saved(self.env, app)
        self.stem = self.file.stem
        return app

    def go_on(self, limits: Limits = LARGE) -> tuple[list[dict], list[str], str]:
        """Resume and ask for more. Returns what was sent, without the system prompt, the active
        skills, and the chat as it was after the start."""
        server, seen = LimitedProvider([chunk("Good.")], limits=limits), []

        async def scenario(app, pilot):
            seen.append(_lines(app))
            await _submit(app, pilot, GO_ON["content"])
            assert app.chat_loop.outcome.status == "completed"

        app = self.run(server, scenario)
        assert server.kinds == ["request"]
        return server.requests[0][1:], _active(app), seen[0]


def _talked(app, exchanges: int, characters: int) -> None:
    """So many answered questions."""
    for i in range(exchanges):
        app.conversation.ask(f"Question {i}? " + "q" * characters)
        app.conversation.append({"role": "assistant", "content": f"Answer {i}."})
    app.conversation.close_request()


def test_resume_at_raw_hole(tmp_path, monkeypatch):
    """Baseline regression (A3): every message is sent again, the refused one included. Now the
    request begins with the same message as before, and what was counted is still known. The chat
    shows it all."""
    sessions = Sessions(tmp_path, monkeypatch)
    window = Limits(16_384, None, None, {"window": "model list"})
    server = LimitedProvider(
        [chunk("Hello.")], [chunk("Fine.")], limits=window, holds=16_384, summaries=("THE SUMMARY",)
    )

    async def talk(app, pilot):
        _talked(app, 4, 10_000)
        await _submit(app, pilot, "Hi")
        await _command(app, pilot, "/compact")
        await _submit(app, pilot, "Too long: " + "z" * 60_000)
        assert app.chat_loop.outcome.stage == "context_overflow"
        await _command(app, pilot, "/skill alpha")
        await _submit(app, pilot, "And now?")

    app = sessions.run(server, talk)
    before, raw = app.conversation.snapshot, history(app)[1:]
    assert server.kinds == ["request", "summary", "request"]
    assert "THE SUMMARY" in str(server.requests[-1]) and "zzz" not in str(server.requests[-1])

    resumed = []
    again = LimitedProvider([chunk("Good.")], limits=window, holds=16_384)

    async def resume(app, pilot):
        resumed.extend((app.conversation.snapshot, history(app)[1:], _lines(app)))
        await _submit(app, pilot, GO_ON["content"])

    sessions.run(again, resume)
    answered = {"role": "assistant", "content": "Fine."}
    assert again.requests[0][1:] == [*server.requests[-1][1:], answered, GO_ON]
    now, messages, chat = resumed
    assert messages == raw
    assert "\n".join(text for _, text in messages_to_replay_items(raw)) in chat
    assert now.checkpoint == before.checkpoint and now.checkpoint.summary_usage.prompt_tokens > 14_000
    assert now.progress == before.progress and now.progress.requests_since_compaction > 0
    assert now.measured.prompt_tokens == before.measured.prompt_tokens
    assert (before.measured.estimated, now.measured.estimated) == (False, True)


def test_resume_projection_and_delayed_limits(tmp_path, monkeypatch):
    """Baseline regression (A26): the resumed session sends the skill at once. Now it asks for the
    limits first, for which the skill is too long: its call keeps an answer, and its sibling's is
    as it was. No later session brings it back."""
    sessions = Sessions(tmp_path, monkeypatch)
    server = LimitedProvider([calls(LOAD, READ)], [chunk("Done.")], limits=None, counts_from=1)

    async def load(app, pilot):
        await _submit(app, pilot, "Load it.")
        assert _active(app) == ["alpha"]

    sessions.run(server, load)
    sent = server.requests[-1]
    again = LimitedProvider([chunk("Good.")], limits=None)

    async def resume(app, pilot):
        size = app.chat_loop.context.budget.size([*app.conversation.snapshot.prefix(), SHORTEST])
        await _type(app, pilot, "And now?")
        await pilot.pause()
        assert again.calls == 0  # nobody knows yet whether it fits
        await _serve(app, pilot, again, int(size) - 1000)
        await _settle(app, pilot)
        assert app.chat_loop.outcome.status == "completed" and _active(app) == []

    sessions.run(again, resume)
    request = again.requests[0]
    loaded, read = [i for i, message in enumerate(sent) if message["role"] == "tool"]
    assert "Alpha says so." in sent[loaded]["content"] and "Alpha says so." not in str(request)
    assert {**request[loaded], "content": ""} == {**sent[loaded], "content": ""}
    assert request[read] == sent[read]

    request, active, _ = sessions.go_on()
    assert request == [*again.requests[0][1:], {"role": "assistant", "content": "Good."}, GO_ON]
    assert active == []


async def _unload_without_room(app, pilot, server) -> None:
    waits, release, ended = _held(app, "read_file")
    await _command(app, pilot, "/skill alpha")
    await _type(app, pilot, "Unload it.")
    try:
        await until(pilot, waits.is_set)
        await until(pilot, lambda: "skill" in ended)
        await _serve(app, pilot, server, window_with(app.chat_loop, 1))
    finally:
        release.set()
    await _settle(app, pilot)
    told = [m["content"] for m in history(app) if m["role"] == "tool"]
    assert len(told) == 2 and all("This call ran" in text for text in told)


async def _cancel_a_command(app, pilot, server) -> None:
    await _submit(app, pilot, "Hi")
    await _type(app, pilot, "/skill alpha sweep the floor")
    await until(pilot, lambda: app.chat_loop.facts.is_waiting(app._run_task))
    await pilot.press("ctrl+c")
    await _settle(app, pilot)


async def _refused_twice(app, pilot, server) -> None:
    server.serve(LARGE.window)
    _talked(app, 4, 10_000)
    await _submit(app, pilot, "Hi")
    server.holds, server.numbered = server.sizes[0] + 200, False
    await _submit(app, pilot, "Too long: " + "z" * 52_000)
    assert server.kinds.count("refused request") == 2 and "summary" in server.kinds
    server.holds = None
    await _submit(app, pilot, "And now?")


async def _stubbed(app, pilot, server) -> None:
    server.serve(LARGE.window)
    (app.registry.project_ctx.root / "notes.txt").write_text("\n".join(["z" * 99] * 320))
    await _submit(app, pilot, "Hi")
    server.holds = server.sizes[0] + 3000
    await _submit(app, pilot, "Read it.")
    assert "read_file" in app.conversation.snapshot.checkpoint.text


@pytest.mark.parametrize("before,script,gone,kept", [
    (_unload_without_room, [[calls(UNLOAD, READ)]], "Alpha says so.", "Unload it."),
    (_cancel_a_command, [], "sweep the floor", "Alpha says so."),
    (_refused_twice, [], "zzz", "And now?"),
    (_stubbed, [[chunk("Hello! How can I help you today?")], [calls(READ)]], "zzz", "read_file"),
], ids=["withheld-unload", "cancelled-command", "refused-replay", "stub"])
def test_resume_keeps_what_was_left_out(tmp_path, monkeypatch, before, script, gone, kept):
    """Baseline regression (A23, A27, R2, R6): it is all sent again. Now the next request is the one
    that this session would have sent, also in the session after the next, with one answer for
    each call. Nothing is lost: the messages are in the file."""
    sessions = Sessions(tmp_path, monkeypatch)
    server = LimitedProvider(*script, [chunk("Fine.")], limits=None)

    async def scenario(app, pilot):
        await before(app, pilot, server)

    app = sessions.run(server, scenario)
    view, active = app.conversation.snapshot.view()[1:], _active(app)
    assert gone in str(history(app)) and gone not in str(view) and kept in str(view)
    for _ in range(2):
        assert gone in str(json.loads(sessions.file.read_text())["messages"])
        request, now_active, _ = sessions.go_on()
        assert (request, now_active) == ([*view, GO_ON], active)
        answers = Counter(m["tool_call_id"] for m in request if m["role"] == "tool")
        asked = [call["id"] for m in request for call in m.get("tool_calls") or []]
        assert answers == Counter(asked) and set(answers.values()) <= {1}
        view = [*request, {"role": "assistant", "content": "Good."}]


async def _held_up(app, pilot, server, where: str, prompt: str, held: Stall) -> None:
    """Ask ``prompt``, and return while the turn is held up at ``where`` with a prompt behind it."""
    _talked(app, 6, 10_000)
    await _submit(app, pilot, "Hi")
    size = server.sizes[0]
    if where == "refused":
        server.holds, server.numbered = size + 2, False
    if where in ("refused", "reply"):
        await _serve(app, pilot, server, LARGE.window)
    elif where != "lookup":
        # A little more than the last request, or than half of the conversation.
        await _serve(app, pilot, server, size + 400 if where == "summary" else size - 6000)
    await _type(app, pilot, prompt)
    if where == "lookup":
        await until(pilot, lambda: app.chat_loop.facts.is_waiting(app._run_task))
    else:
        await entered(held)
    await _type_ahead(app, pilot, "And then?")


@pytest.mark.parametrize("fused", [False, True], ids=["prompt", "skill-and-command"])
@pytest.mark.parametrize("where", ["lookup", "summary", "second-piece", "refused"])
def test_quit_during_preflight(tmp_path, monkeypatch, where, fused):
    """Baseline regression (A18, R2): the turn goes on after the app has closed, and ayder never
    ends when it was at a summary. Now it is over before the session is saved, as after Esc: the
    prompt stays in the file and out of the view, the skill it came with stays active, and so does
    a summary that was in place. What was queued behind it never began."""
    held = Stall()
    piece = [held, chunk("THE HELD SUMMARY")]
    server = LimitedProvider(
        [chunk("Hello.")], limits=None,
        summaries=("THE FIRST PIECE", piece) if where == "second-piece" else (piece,),
    )
    sessions, command = Sessions(tmp_path, monkeypatch), "sweep the floor"
    raw, going_on = [], []

    async def scenario(app, pilot):
        await _held_up(
            app, pilot, server, where, f"/skill alpha {command}" if fused else command, held
        )
        raw.extend(history(app)[1:])

    async def see_what_goes_on(app):
        going_on.append(not app._engine_task.done())
        if going_on[0]:  # end it, or the process never does
            app._engine_task.cancel()
            await asyncio.wait([app._run_task])

    app = sessions.run(server, scenario, after_unmount=see_what_goes_on)
    assert going_on == [False]
    assert history(app)[1:] == raw and command in raw[-1]["content"]
    asked = server.calls

    request, active, chat = sessions.go_on()
    assert command not in str(request) and command in chat
    assert ("Alpha says so." in str(request), active) == (fused, ["alpha"] * fused)
    assert ("THE FIRST PIECE" in str(request)) == (where == "second-piece")
    assert "THE HELD SUMMARY" not in str(request) and "And then?" not in chat
    assert request[-1] == GO_ON and server.calls == asked


def test_quit_during_a_reply(tmp_path, monkeypatch):
    """Preservation: the prompt was sent, so it stays in the view without an answer."""
    held = Stall()
    server = LimitedProvider([chunk("Hello.")], [held, chunk("TOO LATE")], limits=None)
    sessions = Sessions(tmp_path, monkeypatch)

    async def scenario(app, pilot):
        await _held_up(app, pilot, server, "reply", "sweep the floor", held)

    sessions.run(server, scenario)
    request, _, chat = sessions.go_on()
    assert request == [*server.requests[-1][1:], GO_ON]
    assert "TOO LATE" not in chat and "And then?" not in chat


def test_v1_replays_all_messages(tmp_path, monkeypatch):
    """Preservation (A4): a file from before has the messages alone. All of them are sent and
    shown, also once the session was saved again."""
    from tests.core.test_session import session_file

    call = {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "Read it."},
        {"role": "assistant", "content": "I read.", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "a note"},
        {"role": "assistant", "content": "It is a note."},
        {"role": "user", "content": "Thanks."},
        {"role": "assistant", "content": "Any time."},
    ]
    sessions = Sessions(tmp_path, monkeypatch)
    old = [{"role": "system", "content": "THE OLD PROMPT"}, *messages]
    sessions.stem = session_file(sessions.env.work, messages=old, model="m").stem
    for _ in range(2):
        request, _, chat = sessions.go_on()
        assert request == [*messages, GO_ON]
        assert all(text in chat for _, text in messages_to_replay_items(messages))
        messages = [*request, {"role": "assistant", "content": "Good."}]
