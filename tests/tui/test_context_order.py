"""What goes before what in the app's queue (Context 2, step 14, A18, A19, A29, A30, A36, A37).

A switch goes before prompts only while the turn that runs has sent nothing. Esc and Ctrl+C take
back a prompt whose request is not out. /clear goes before everything, and Ctrl+L only redraws.

Each profile has a server of its own, which counts a token for every four characters. Its lookups
are open until the test answers them, and ignore a cancellation. Environment: local-faked.
Layer: tui.
"""

from __future__ import annotations

import asyncio
import os
import threading
from contextlib import asynccontextmanager, contextmanager, nullcontext

import pytest
from textual._compositor import LayoutUpdate

from ayder_cli.context.facts import Limits
from ayder_cli.providers import provider_orchestrator
from ayder_cli.tools.builtins import context as context_tool
from ayder_cli.tui.screens import CLIConfirmScreen, CLISelectScreen
from tests.agents.test_integration import KEPT, READ, HoldCancellation, calls, role
from tests.agents.test_worktree_isolation import _git, _init_repo
from tests.conversations import history
from tests.loops.turn_fakes import (
    PARK_TIMEOUT,
    Late,
    LimitedProvider,
    ScriptedProvider,
    Stall,
    chunk,
)
from tests.providers.test_facts_session import Lookup
from tests.tools.test_skill_tool import _write_skill
from tests.tui.pilot_wait import until
from tests.tui.test_agent_contexts import dispatch, entered, needs_git
from tests.tui.test_agent_visibility import agent_app, setup_case, wait_for_child
from tests.tui.test_manual_context import _lines, _type, _type_ahead
from tests.tui.test_plugin_toggle_skills import DEMO, _settle, _submit

PROFILES = """
[llm.small]
driver = "openai"
model = "S"
api_key = "dummy"
max_output_tokens = 2048
stop_sequences = ["STOP"]
[llm.helper]
driver = "openai"
model = "H"
api_key = "dummy"
"""
LARGE = 1_048_576


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins(DEMO)


class Server(LimitedProvider):
    """The model behind one profile. The lookups after ``window`` is set are answered at once."""

    def __init__(self, *iterations, **settings) -> None:
        super().__init__(*(iterations or ([chunk("Fine.")],)), **settings)
        self.lookups: list[Lookup] = []
        self.window: int | None = None

    async def limits(self, model: str) -> Limits:
        self.lookups.append(lookup := Lookup(model))
        if self.window is not None:
            await self.answer_lookup(-1, self.window)
        return await lookup.result(stubborn=True)

    async def answer_lookup(self, position: int, window: int) -> None:
        lookup = self.lookups[position]
        if not lookup._answer.done():
            lookup._answer.set_result(Limits(window, None, None, {"window": "model list"}))

    def last_prompts(self) -> list[str]:
        """What was asked last in each ordinary request."""
        return [view[-1]["content"] for view in self.of("request")]


class Session:
    """The app over the servers ``local`` (an Ollama one), ``remote`` and ``small``, and an agent
    over ``helper``."""

    def __init__(self, tmp_path, monkeypatch, local: Server, helper=None) -> None:
        self.env = setup_case(tmp_path, monkeypatch, "tag")
        config = self.env.cfg.read_text().replace('driver = "openai"', 'driver = "ollama"', 1)
        self.env.cfg.write_text(config.replace("[app]", '[app]\nskills=["alpha"]') + PROFILES)
        _write_skill(self.env.work, "alpha", "---\ndescription: d\n---\nKeep it tidy.")
        self.local, self.remote, self.small = local, Server(), Server()
        self.servers = {"local": local, "remote": self.remote, "small": self.small}
        role(self.env.work / ".ayder/agents", f'{KEPT}\nprovider="helper"')
        monkeypatch.setattr(
            provider_orchestrator, "create",
            lambda config: {**self.servers, "helper": helper}[config.provider],
        )
        self.app = agent_app(local, permissions={"r", "x"})
        self.holds: list[asyncio.Event] = []  # what the app cannot close without

    def talked(self, exchanges: int, characters: int) -> None:
        """So many answered questions, in a conversation that nobody has counted yet."""
        for i in range(exchanges):
            self.app.conversation.ask(f"Question {i}? " + "q" * characters)
            self.app.conversation.append({"role": "assistant", "content": f"Answer {i}."})
        self.app.conversation.close_request()

    @asynccontextmanager
    async def mounted(self):
        async with self.app.run_test() as self.pilot:
            try:
                yield self.app
            finally:
                for event in self.holds:
                    event.set()
                await self.answer_all()  # the app closes once they are over

    async def answer_all(self, window: int = LARGE) -> None:
        for server in self.servers.values():
            server.window = server.window or window
            for position in range(len(server.lookups)):
                await server.answer_lookup(position, window)

    async def waits(self) -> None:
        await until(self.pilot, self.is_waiting)

    def is_waiting(self) -> bool:
        return self.app._run_task is not None and self.app.chat_loop.facts.is_waiting(
            self.app._run_task
        )

    async def switch(self, *profiles: str) -> None:
        for profile in profiles:
            await _type(self.app, self.pilot, f"/provider {profile}")
        await self.pilot.pause()


def _switches(app) -> list[str]:
    said = "Switched to provider: "
    return [line[len(said):].split()[0] for line in _lines(app).splitlines() if said in line]


@pytest.mark.asyncio
@pytest.mark.parametrize("switches", [["small"], ["small", "local", "small"]], ids=["once", "back"])
async def test_switch_overtakes_unsent_only(tmp_path, monkeypatch, switches):
    """Baseline regression (A29, A30): the switch waits until both prompts were answered by the
    model that the user has left. Now the prompt that waits is folded for the new model and sent to
    it once, with its caps, and then the one behind it. Answers about a model that was left, or
    from an earlier lookup of the same model, count for nothing."""
    session = Session(tmp_path, monkeypatch, Server([chunk("Hello.")]))
    local, small = session.local, session.small
    session.talked(20, 40_000)
    async with session.mounted() as app:
        await _submit(app, session.pilot, "Hi")
        assert local.sizes[0] > 200_000 and len(local.lookups) == 2  # asked again after a reply
        await _type(app, session.pilot, "First?")
        await session.waits()
        await local.answer_lookup(0, LARGE)
        await session.pilot.pause()
        assert session.is_waiting()
        await _type_ahead(app, session.pilot, "Second?")

        await session.switch(*switches)
        for server in (local, small):
            for position in range(len(server.lookups) - (server is small)):
                await server.answer_lookup(position, LARGE)
        await session.pilot.pause()
        small.window = 32_768
        if small.lookups:
            await small.answer_lookup(-1, 32_768)
        await _settle(app, session.pilot)

        assert (local.last_prompts(), _switches(app)) == (["Hi"], switches)
        folds = small.kinds.index("request")
        assert folds > 1 and small.kinds == ["summary"] * folds + ["request"] * 2
        # The fold took the first prompt in, word for word.
        assert [text.rsplit("\n\n")[-1] for text in small.last_prompts()] == ["First?", "Second?"]
        assert max(small.sizes) <= 32_768 and set(small.models) == {"S"}
        caps = {"max_output_tokens": 2048, "stop_sequences": ["STOP"]}
        assert [{key: sent.get(key) for key in caps} for sent in small.options] == [caps] * len(
            small.options
        )


@pytest.mark.asyncio
async def test_switches_keep_their_order(tmp_path, monkeypatch):
    """Baseline regression (R12): both wait until the prompt before them was answered. The first
    was queued before the wait began, the second comes during it."""
    held = Stall()
    session = Session(tmp_path, monkeypatch, Server([held, chunk("Hello.")]))
    async with session.mounted() as app:
        await _type(app, session.pilot, "Hi")
        await entered(held)
        await _type_ahead(app, session.pilot, "First?")
        await session.switch("remote")
        held.release.set()
        await session.waits()
        before = _switches(app)
        await session.switch("small")
        await session.answer_all()
        await _settle(app, session.pilot)

        assert (before, _switches(app)) == ([], ["remote", "small"])
        assert (session.local.last_prompts(), session.remote.kinds) == (["Hi"], [])
        assert session.small.last_prompts() == ["First?"]
        assert (app.config.provider, app.model) == ("small", "S")
        assert session.small.options[0]["max_output_tokens"] == 2048


@pytest.mark.asyncio
async def test_a_switch_stays_behind_a_compaction(tmp_path, monkeypatch):
    """Preservation (R12): /compact came first, so it runs on the model being left, and the prompt
    before it goes there too."""
    session = Session(tmp_path, monkeypatch, Server([chunk("Hello.")]))
    session.talked(2, 4000)
    async with session.mounted() as app:
        await _submit(app, session.pilot, "Hi")
        await _type(app, session.pilot, "First?")
        await session.waits()
        app._handle_command("/compact")
        await session.switch("small")
        assert _switches(app) == [] and session.is_waiting()
        await session.answer_all()
        await _settle(app, session.pilot)
        await _submit(app, session.pilot, "Second?")

        assert session.local.kinds == ["request", "request", "summary"]
        assert (_switches(app), session.small.last_prompts()) == (["small"], ["Second?"])
        assert "They read the files." in session.small.requests[0][1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("held_up_by", ["reply", "lookup"])
async def test_sent_reply_finishes_before_switch(tmp_path, monkeypatch, held_up_by):
    """Preservation: a turn whose first request is out stays with its model, also where it waits
    for the limits before its second one. The prompt queued before the switch does too."""
    held = Stall()
    local = Server([held, *([calls(READ)] if held_up_by == "lookup" else [chunk("Hello.")])],
                   [chunk("Done.")])
    session = Session(tmp_path, monkeypatch, local)
    (session.env.work / "marker.txt").write_text("a marker")
    async with session.mounted() as app:
        await _type(app, session.pilot, "Hi")
        await entered(held)
        await _type_ahead(app, session.pilot, "First?")
        if held_up_by == "lookup":
            held.release.set()
            await session.waits()
        await session.switch("small")
        assert _switches(app) == []
        held.release.set()
        await session.answer_all()
        await _settle(app, session.pilot)
        await _submit(app, session.pilot, "Second?")

        sent = [view[-1]["role"] for view in local.requests]
        assert sent == (["user", "tool", "user"] if held_up_by == "lookup" else ["user", "user"])
        assert local.last_prompts()[-1] == "First?" and _switches(app) == ["small"]
        assert session.small.last_prompts() == ["Second?"]


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [False, True], ids=["prompt", "compact-first"])
async def test_manual_fold_finishes_on_old_target(tmp_path, monkeypatch, again):
    """Preservation (A24a): the summary comes from the model that was asked for it. The next one,
    whose window it does not fit, is sent nothing, and both sizes are named."""
    held = Stall()
    local = Server([chunk("Hello.")], summaries=([held, chunk("s" * 24_000)],))
    session = Session(tmp_path, monkeypatch, local)
    session.talked(2, 40_000)
    async with session.mounted() as app:
        await _submit(app, session.pilot, "Hi")
        await session.answer_all()
        app._handle_command("/compact")
        await entered(held)
        await session.switch("small")
        assert _switches(app) == []
        session.small.window = local.sizes[0] - 20_000 + 5000
        held.release.set()
        await _settle(app, session.pilot)
        assert _switches(app) == ["small"]
        covered = app.conversation.snapshot.checkpoint.covered
        if again:
            app._handle_command("/compact")
            await _settle(app, session.pilot)
        await _submit(app, session.pilot, "Next?")

        assert local.kinds == ["request", "summary"] and session.small.kinds == []
        assert app.conversation.snapshot.checkpoint.covered == covered == 6
        assert f"{session.small.window:,}" in app.chat_loop.outcome.message
        assert app.chat_loop.outcome.stage == "context_overflow"


# -- Taking back a prompt ------------------------------------------------------------------------


async def _press(app, pilot, key: str) -> None:
    if key == "ctrl+x":
        app.set_focus(None)  # the input box cuts with it
    await pilot.press(key)


async def _held_back(session, where: str, prompt: str, held: Stall) -> None:
    """Ask ``prompt``, and return while the turn is held up at ``where``."""
    app, local = session.app, session.local
    await _submit(app, session.pilot, "Hi")
    hi = local.sizes[0]
    if where == "refused":
        local.holds, local.numbered = hi + 2, False
    elif where != "lookup":
        # A little more than the last request, or than half of the conversation.
        await session.answer_all(hi + 400 if where == "summary" else hi - 6000)
    if where == "refused":
        await session.answer_all()
    await _type(app, session.pilot, prompt)
    await (session.waits() if where == "lookup" else entered(held))
    await _type_ahead(app, session.pilot, "And now?")


def _script(where: str, held: Stall) -> tuple:
    piece = [held, chunk("THE HELD SUMMARY")]
    return ("THE FIRST PIECE", piece) if where == "second-piece" else (piece,)


async def _taken_back(tmp_path, monkeypatch, where, key, fused) -> None:
    held = Stall()
    local = Server([chunk("Hello.")], [chunk("Fine.")], summaries=_script(where, held))
    session = Session(tmp_path, monkeypatch, local)
    session.talked(6, 10_000)
    command = "sweep the floor"
    async with session.mounted() as app:
        await _held_back(session, where, f"/skill alpha {command}" if fused else command, held)
        asked, before = local.calls, app.conversation.snapshot
        raw = before.messages()
        assert command in raw[-1]["content"]

        await _press(app, session.pilot, key)
        held.release.set()
        await session.answer_all()
        await _settle(app, session.pilot)

        now = app.conversation.snapshot
        assert now.messages()[: len(raw)] == raw  # the conversation and the chat keep it
        assert _lines(app).count("Turn cancelled.") == 1
        after = local.requests[asked:]
        assert [view for view in after if command in str(view)] == []
        assert after[-1][-1]["content"].endswith("And now?") and "Fine." in _lines(app)
        assert ("Keep it tidy." in str(after[-1])) == fused
        assert [skill.name for skill in now.skills()] == ["alpha"] * fused
        assert "THE HELD SUMMARY" not in str(after)
        if where == "second-piece":
            assert "THE FIRST PIECE" in str(after[0]) and before.covered > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fused", [False, True], ids=["prompt", "skill-and-command"])
@pytest.mark.parametrize("key", ["escape", "ctrl+c", "ctrl+x"])
@pytest.mark.parametrize("where", ["summary", "second-piece", "refused"])
async def test_escape_at_each_boundary(tmp_path, monkeypatch, where, key, fused):
    """Baseline regression (A18, R2): Esc does nothing here, and after the other two the model gets
    the prompt with the next one. The request is not out while a summary is written before it, nor
    after the server refused it. A summary that is in place already stays."""
    await _taken_back(tmp_path, monkeypatch, where, key, fused)


@pytest.mark.asyncio
@pytest.mark.parametrize("fused", [False, True], ids=["prompt", "skill-and-command"])
@pytest.mark.parametrize("key", ["escape", "ctrl+c"])
async def test_escape_while_a_counted_turn_waits(tmp_path, monkeypatch, key, fused):
    """Preservation: a turn that waits for the limits before a fold could be needed."""
    await _taken_back(tmp_path, monkeypatch, "lookup", key, fused)


# -- /clear and Ctrl+L ---------------------------------------------------------------------------


async def _queue_work(session) -> None:
    """One request of each kind behind what runs: a prompt, a skill from the picker, a saved
    context, a compaction, a shell command, and at last a switch and a plugin's tools."""
    app, pilot = session.app, session.pilot
    await _type_ahead(app, pilot, "The old question?")
    app._handle_command("/skill")
    await until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
    await pilot.press("enter")
    await until(pilot, lambda: len(app.screen_stack) == 1)
    for command in ("/context load memo", "/compact"):
        app._handle_command(command)
    await _type(app, pilot, "!touch ran")
    app._handle_command("/provider small")
    app._handle_command("/plugin demo")


@pytest.mark.asyncio
@pytest.mark.parametrize("running", ["summary", "reply", "shell-command"])
async def test_clear_intent_beats_reply(tmp_path, monkeypatch, running):
    """Baseline regression (A19, A36, R11): /clear waits its turn, so all that was asked before it
    is still done and sent. Now it ends what runs at once and drops what waits for the old
    conversation, however late a reply comes: the copy that /clear saves is without it. The switch
    stays, and so does what is asked next, which is all the model gets."""
    held, working = Stall(), Stall()
    held.release, hold = Late(), HoldCancellation()
    working.release = hold
    late = [held, chunk("TOO LATE")]
    script = [[chunk("Hello.")], late] if running == "reply" else [[chunk("Hello.")]]
    session = Session(
        tmp_path, monkeypatch, Server(*script, summaries=(late,)), ScriptedProvider([working])
    )
    session.holds.append(hold.finish)
    env, local, small = session.env, session.local, session.small
    memo = {"action": "save", "name": "memo", "content": "THE SAVED CONTEXT"}
    pipe = env.work / "pipe"
    os.mkfifo(pipe)
    async with session.mounted() as app:
        assert "memo" in app.registry.execute("context", memo)
        session.talked(4, 10_000)
        await _submit(app, session.pilot, "Hi")
        await session.answer_all(local.sizes[0] + 400 if running == "summary" else LARGE)
        await dispatch(app)
        await entered(working)
        if running == "shell-command":
            await _type(app, session.pilot, "!cat pipe")
            writer = await asyncio.to_thread(open, pipe, "w")  # returns once it is read from
        else:
            await _type(app, session.pilot, "The running question?")
            await entered(held)
        await _queue_work(session)
        asked, revision, task = local.calls, app.conversation.revision, app._run_task
        before, saved = (history(app), app.chat_loop.facts.snapshot.reply), []

        def save(project_ctx, messages):
            saved.append((messages, app.chat_loop.facts.snapshot.reply, _lines(app)))
            return save_copy(project_ctx, messages)

        save_copy = context_tool.snapshot_conversation_for_clear
        monkeypatch.setattr(context_tool, "snapshot_conversation_for_clear", save)
        app._handle_command("/clear")
        try:
            assert app.conversation.revision > revision
            assert task is None or task.cancelling()
        finally:
            held.release.set()
            if running == "shell-command":
                writer.write("TOO LATE")
                writer.close()
        await until(session.pilot, hold.stopping.is_set)
        assert len(history(app)) > 8  # until the agent has stopped
        [(*kept, shown)] = saved
        assert kept == list(before) and ("TOO LATE" in shown) == (running == "shell-command")
        await _type_ahead(app, session.pilot, "The new question?")
        await session.pilot.pause()
        assert (local.calls, small.calls) == (asked, 0)
        hold.finish.set()
        await _settle(app, session.pilot)

        new = {"role": "user", "content": "The new question?"}
        system, *rest = history(app)
        assert (local.calls, small.requests) == (asked, [[system, new]])
        assert rest == [new, {"role": "assistant", "content": "Fine."}]
        now = app.conversation.snapshot
        assert (now.covered, now.skills(), now.measured.target) == (0, [], ("small", "S"))
        said = _lines(app)
        assert "history cleared" in said and "Plugin 'demo'" in said and "TOO LATE" not in said
        assert (_switches(app), (env.work / "ran").exists()) == (["small"], False)


CLEAR_FAILED = "Could not clear all agent contexts"


@contextmanager
def _locked_checkout(app, repo):
    """The checkout of the app's first agent cannot be removed, so /clear fails."""
    checkout = str(repo / app._agent_registry.read_result(1)["worktree_path"])
    _git(repo, "worktree", "lock", checkout)
    try:
        yield
    finally:
        _git(repo, "worktree", "unlock", checkout)


async def _agent_with_a_checkout(session) -> None:
    app = session.app
    await dispatch(app, branch_name="agent/kept")
    await wait_for_child(app, session.pilot, 1)
    await until(session.pilot, lambda: session.local.calls == 1)  # told of the result
    await _settle(app, session.pilot)


@needs_git
@pytest.mark.asyncio
async def test_a_failed_clear_replays_nothing(tmp_path, monkeypatch):
    """Baseline regression (R11): the prompt that waited is sent. An agent's checkout cannot be
    removed here, so the conversation stays, without what was asked before /clear and not done,
    and without the reply that came after it."""
    held = Stall()
    held.release = Late()
    session = Session(
        tmp_path, monkeypatch,
        Server([chunk("Noted.")], [chunk("Hello.")], [held, chunk("TOO LATE")], [chunk("Fine.")]),
        ScriptedProvider([chunk("done")]),
    )
    _init_repo(session.env.work)
    async with session.mounted() as app:
        await session.answer_all()
        await _agent_with_a_checkout(session)
        with _locked_checkout(app, session.env.work):
            await _submit(app, session.pilot, "Hi")
            await _type(app, session.pilot, "The running question?")
            await entered(held)
            await _type_ahead(app, session.pilot, "The old question?")
            app._handle_command("/clear")
            held.release.set()
            await until(session.pilot, lambda: CLEAR_FAILED in _lines(app))
            assert "TOO LATE" not in _lines(app)
            await _submit(app, session.pilot, "The new question?")

        asked = ("Hi", "The running question?", "The old question?", "The new question?")
        said = [m["content"] for m in session.local.requests[-1] if m["content"] in asked]
        assert said == ["Hi", "The running question?", "The new question?"]
        assert "The old question?" not in str(session.local.requests)
        assert "TOO LATE" not in str(history(app))


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["cleared", "clear-fails"])
async def test_a_shell_question_answered_after_clear(tmp_path, monkeypatch, fails):
    """Baseline regression (R11): the command runs, although /clear came while its question was
    open. Its result alone was dropped."""
    session = Session(
        tmp_path, monkeypatch, Server([chunk("Noted.")]), ScriptedProvider([chunk("done")])
    )
    _init_repo(session.env.work)
    async with session.mounted() as app:
        await session.answer_all()
        await _agent_with_a_checkout(session)
        app.chat_loop.config.permissions.discard("x")
        with _locked_checkout(app, session.env.work) if fails else nullcontext():
            await _type(app, session.pilot, "!touch ran")
            await until(session.pilot, lambda: isinstance(app.screen, CLIConfirmScreen))
            before = history(app)
            app._handle_command("/clear")
            await session.pilot.press("enter")
            told = CLEAR_FAILED if fails else "Conversation history cleared"
            await until(session.pilot, lambda: told in _lines(app))

        assert not (session.env.work / "ran").exists()
        assert history(app) == (before if fails else before[:1]) and session.local.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["handoff", "summary"])
async def test_clear_drains_agent_compaction(tmp_path, monkeypatch, phase):
    """Baseline regression (A36, A43): the main model has an agent's context compacted. /clear ends
    that at once, whether its worker is still on the way to the registry or the summary is being
    written, and drops the context only after the agent's driver is done. The next request is the
    system prompt and the new question."""
    held = Stall()
    held.release = Late()
    helper = LimitedProvider([chunk("done")], summaries=([held, chunk("TOO LATE")],))
    asks = calls(("agent", {"action": "compact", "name": "a"}))
    local = Server([chunk("Noted.")], [asks], [chunk("Fine.")])
    session = Session(tmp_path, monkeypatch, local, helper)
    reached, over, answers = asyncio.Event(), asyncio.Event(), []
    gate, notify = threading.Event(), asyncio.get_running_loop().call_soon_threadsafe
    async with session.mounted() as app:
        await session.answer_all()
        await dispatch(app)
        await wait_for_child(app, session.pilot, 1)
        await until(session.pilot, lambda: local.calls == 1)  # told of the result
        await _settle(app, session.pilot)

        def before(name, args):
            notify(reached.set)
            gate.wait(PARK_TIMEOUT)

        def after(result):
            answers.append(str(result.result or result.error))
            notify(over.set)

        app.registry.add_pre_execute_callback(before)
        app.registry.add_post_execute_callback(after)
        await _type(app, session.pilot, "Compact its context.")
        await asyncio.wait_for(reached.wait(), PARK_TIMEOUT)
        if phase == "summary":
            gate.set()
            await until(session.pilot, lambda: held.entered.is_set() or over.is_set())
            assert held.entered.is_set(), answers
        revision, task = app.conversation.revision, app._run_task
        app._handle_command("/clear")
        assert app.conversation.revision > revision and task.cancelling()
        if phase == "handoff":  # the turn is over at once, and so is the reset
            await _type(app, session.pilot, "The new question?")
        else:
            await _type_ahead(app, session.pilot, "The new question?")
            assert (local.calls, len(app._agent_registry._contexts)) == (2, 1)
        held.release.set()
        await _settle(app, session.pilot)
        gate.set()
        await asyncio.wait_for(over.wait(), PARK_TIMEOUT)
        await _settle(app, session.pilot)

        assert ("wanted" if phase == "handoff" else "interrupted") in answers[0]
        assert helper.kinds == ["request"] + ["summary"] * (phase == "summary")
        assert app._agent_registry._contexts == {} and "TOO LATE" not in _lines(app)
        system = app.conversation.snapshot.messages()[0]
        assert local.requests[2:] == [[system, {"role": "user", "content": "The new question?"}]]
        now = app.conversation.snapshot
        assert (now.covered, now.compactions) == (0, 0)


@pytest.mark.asyncio
async def test_redraw_keeps_running_state(tmp_path, monkeypatch):
    """Baseline regression (A37): Ctrl+L clears the conversation and stops the agents. Now the
    terminal gets the whole screen again, and that is all."""
    working = Stall()
    session = Session(
        tmp_path, monkeypatch, Server([chunk("Hello.")], [chunk("Fine.")]),
        ScriptedProvider([working, chunk("the finding")]),
    )
    session.talked(2, 4000)
    frames: list = []
    async with session.mounted() as app:
        await session.answer_all()
        await _submit(app, session.pilot, "Hi")
        app._handle_command("/compact")
        await _settle(app, session.pilot)
        await dispatch(app)
        await entered(working)
        await session.pilot.pause()
        before, lines = app.conversation.snapshot, _lines(app)
        assert before.covered and before.measured
        monkeypatch.setattr(app, "_display", lambda screen, frame: frames.append(frame))
        try:
            await session.pilot.press("ctrl+l")
            await _settle(app, session.pilot)
            assert app.conversation.snapshot is before and _lines(app) == lines
            assert app._agent_registry.snapshot()[0]["status"] == "working"
            [whole] = [frame for frame in frames if isinstance(frame, LayoutUpdate)]
            painted = "".join(part.text for row in whole.strips for strip in row for part in strip)
            assert "Hello." in painted and "Context compacted" in painted
            await _submit(app, session.pilot, "And now?")
        finally:
            working.release.set()
        assert session.local.requests[-1][:-1] == before.view()
