"""The app looks its model up while it is mounted, and leaves nothing behind (Context 1, steps 12
and 13).

A switch of the profile or model starts anew: nothing known of the earlier one, and nothing that
arrives late about it, counts. Esc ends a turn that waits for the limits, unless something on the
screen has a use for the key.

The real ``AyderApp`` runs over a real temporary profile. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import asyncio
import gc
import json
import weakref
from contextlib import asynccontextmanager
from functools import partial

import httpx
import httpx2
import pytest
from loguru import logger
from textual import events

from ayder_cli.context.facts import UNKNOWN_LIMITS, Usage
from ayder_cli.core import config as config_module
from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.base import ProviderUnavailableError
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.screens import CLIHelpScreen, CLISelectScreen
from ayder_cli.tui.types import MessageType
from ayder_cli.tui.widgets import ChatView, _SubmitTextArea
from tests.conversations import history
from tests.loops.turn_fakes import ScriptedProvider, Stall, chunk
from tests.providers.facts_suite import ChatServer, HeldBody
from tests.providers.llm_http_fakes import anthropic_model, patch_anthropic, stream_ok
from tests.providers.ollama_http import OllamaServer, event, ndjson, stream
from tests.providers.test_claude_limits import HeldModels
from tests.providers.test_facts_session import HeldDriver, Lookup, _served
from tests.tui.pilot_wait import until as _until

_PROFILE = """config_version = "2.0"
[app]
provider = "local"
[llm.local]
driver = "ollama"
model = "m"
base_url = "http://ollama.test"
chat_protocol = "ollama"
max_concurrent_requests = 1
[llm.other]
driver = "openai"
model = "n"
api_key = "k"
[llm.claude]
driver = "anthropic"
model = "m"
api_key = "k"
"""


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(_PROFILE)


async def _type(pilot, text: str) -> None:
    box = pilot.app.query_one("#chat-input", _SubmitTextArea)
    box.focus()
    box.text = text
    await pilot.press("enter")


@pytest.mark.asyncio
async def test_unmount_retires_lookup(monkeypatch):
    """Baseline regression: mounting the app looks nothing up. The lookup here ignores its
    cancellation, as a plugin's may; the app has closed only once it is over, and what it answers
    then belongs to no session, neither the closed one nor the next in the same process."""
    drivers = [HeldDriver(), HeldDriver()]
    unused = iter(drivers)
    monkeypatch.setattr(provider_orchestrator, "create", lambda config: next(unused))
    mounted, leave = asyncio.Event(), asyncio.Event()
    first = AyderApp()

    async def visit() -> None:
        async with first.run_test() as pilot:
            await pilot.pause()
            mounted.set()
            await leave.wait()

    visiting = asyncio.create_task(visit())
    await mounted.wait()
    leave.set()
    if drivers[0].calls == 0:
        await visiting
    assert drivers[0].calls == 1, "the mounted app looked nothing up"

    lookup = drivers[0].entered.get_nowait()
    told = asyncio.create_task(lookup.cancelled.wait())
    await asyncio.wait({visiting, told}, return_when=asyncio.FIRST_COMPLETED)
    closed_before_it_ended = visiting.done()
    await lookup.release(_served(8192))
    told.cancel()
    await visiting

    assert (lookup.cancellations > 0, closed_before_it_ended) == (True, False)
    closed = first.chat_loop.facts.snapshot
    assert (closed.limits, closed.pending) == (UNKNOWN_LIMITS, False)

    second = AyderApp()
    async with second.run_test() as pilot:
        await pilot.pause()
        await drivers[1].entered.get_nowait().release(_served(4096))
        await _until(pilot, lambda: not second.chat_loop.facts.snapshot.pending)
        assert second.chat_loop.facts.snapshot.limits == _served(4096)
    assert first.chat_loop.facts.snapshot is closed
    assert [driver.calls for driver in drivers] == [1, 1]


@pytest.mark.asyncio
async def test_ctrl_c_closes_ollama_response(monkeypatch):
    """Preservation: Ctrl+C while the server is silent ends the response and frees the profile's
    only slot, so the turn waiting behind it runs."""
    body = HeldBody(ndjson(event("half a reply")), ndjson(event(done=True)))
    server = OllamaServer(
        httpx.Response(200, stream=body),
        stream(event("the next reply"), event(done=True, done_reason="stop")),
        ps={"models": []},
    ).patch(monkeypatch)
    app = AyderApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        await _type(pilot, "first")
        await _until(pilot, body.entered.is_set)
        assert (body.entered.is_set(), body.closed) == (True, False)
        await _type(pilot, "second")

        await pilot.press("ctrl+c")
        await _until(pilot, lambda: len(server.chats) == 2 and not app.is_turn_running)

        assert body.closed
        assert [chat["messages"][-1]["content"] for chat in server.chats] == ["first", "second"]
        assert "first" in [message["content"] for message in server.chats[1]["messages"]]  # sent
        assert history(app)[-1]["content"] == "the next reply"


# -- Switches (step 13) --------------------------------------------------------------------------


class Model(ScriptedProvider):
    """One provider the app built. The test answers its lookups, which ignore a cancellation."""

    def __init__(self, profile: str, lookups: list, script: tuple) -> None:
        super().__init__(*(script or ([chunk("ok")],)))
        self._profile, self._lookups = profile, lookups
        self.listing: list | Exception = ["m1", "m3"]
        self.listed, self.release_list = asyncio.Event(), asyncio.Event()
        self.release_list.set()
        self.lister: asyncio.Task | None = None  # the task of the command that lists

    async def limits(self, model: str):
        lookup = Lookup(model)
        self._lookups.append((self._profile, lookup))
        return await lookup.result(stubborn=True)

    async def list_models(self) -> list:
        self.lister = asyncio.current_task()
        self.listed.set()
        await self.release_list.wait()
        if isinstance(self.listing, Exception):
            raise self.listing
        return self.listing


class Models:
    """The app over scripted providers: each one it built, and every lookup, in order."""

    def __init__(self, monkeypatch, **scripts: tuple) -> None:
        self._scripts = scripts
        self.built: list[Model] = []
        self._lookups: list[tuple[str, Lookup]] = []
        monkeypatch.setattr(provider_orchestrator, "create", self._create)

    def _create(self, config) -> Model:
        if config.provider == "claude":
            raise ProviderUnavailableError("claude", "anthropic", {"anthropic": False})
        self.built.append(
            Model(config.provider, self._lookups, self._scripts.get(config.provider, ()))
        )
        return self.built[-1]

    @property
    def asked(self) -> list[tuple[str, str]]:
        return [(profile, lookup.model) for profile, lookup in self._lookups]

    async def answer(self, position: int, window: int) -> None:
        await self._lookups[position][1].release(_served(window))

    async def answer_all(self, window: int) -> None:
        """Answer the lookups there are, but for those that have their answer."""
        for position in range(len(self._lookups)):
            await self.answer(position, window)

    @asynccontextmanager
    async def mounted(self, size: tuple[int, int] = (80, 24), **options):
        app = AyderApp(**options)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            try:
                yield app, pilot
            finally:
                await self.answer_all(1)  # the app closes once they are over


def _system_lines(app) -> list[str]:
    chat = app.query_one("#chat-view", ChatView)
    return [m["content"] for m in chat.messages if m["type"] == MessageType.SYSTEM]


async def _idle(app, pilot) -> None:
    """Let the app run until no turn is running and nothing is queued."""
    await _until(pilot, lambda: not app.is_turn_running and app._requests.empty())
    await pilot.pause()


@pytest.mark.asyncio
async def test_idle_lookup_and_switches(monkeypatch):
    """Baseline regression: the lookup of the first model is the only one. A lookup is still open at
    every switch here, and all of them are answered at the end, the abandoned ones first."""
    models = Models(monkeypatch)
    async with models.mounted() as (app, pilot):
        expected = [("local", "m")]
        for command, switched_to in [
            ("/provider other", ("other", "n")),
            ("/provider local", ("local", "m")),
            ("/model m2", ("local", "m2")),
            ("/model", ("local", "m3")),
        ]:
            await _type(pilot, command)
            if command == "/model":
                await _until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
                await pilot.press("down", "enter")
            await _until(pilot, lambda: (app.config.provider, app.model) == switched_to)
            await _idle(app, pilot)
            expected.append(switched_to)
            assert models.asked == expected
            facts = app.chat_loop.facts.snapshot
            assert (facts.limits, facts.pending) == (UNKNOWN_LIMITS, True)

        for position in range(len(expected) - 1):
            await models.answer(position, 1000 + position)
            await pilot.pause()
        assert app.chat_loop.facts.snapshot == facts
        await models.answer(-1, 4096)
        await _until(pilot, lambda: not app.chat_loop.facts.snapshot.pending)
        assert app.chat_loop.facts.snapshot.limits == _served(4096)


@pytest.mark.asyncio
async def test_switch_queued_behind_reply(monkeypatch):
    """Baseline regression: the new profile starts with the old one's last reply. The switch waits
    for the running reply, whose facts then go with its profile."""
    held, last = Stall(), chunk(" reply")
    last.facts = Usage(900, 20, None, None, None)
    models = Models(monkeypatch, local=([chunk("half a"), held, last],))
    async with models.mounted() as (app, pilot):
        await _type(pilot, "hi")
        await _until(pilot, held.entered.is_set)
        await _type(pilot, "/provider other")
        await pilot.pause()
        assert (app.config.provider, models.asked) == ("local", [("local", "m")])

        held.release.set()
        await _until(pilot, lambda: app.config.provider == "other")
        await _idle(app, pilot)

        assert history(app)[-1]["content"] == "half a reply"
        facts = app.chat_loop.facts.snapshot
        assert (facts.reply, facts.limits, facts.pending) == (None, UNKNOWN_LIMITS, True)
        # The second one follows an Ollama server's first reply; the switch comes after it.
        assert models.asked == [("local", "m"), ("local", "m"), ("other", "n")]


@pytest.mark.asyncio
@pytest.mark.parametrize("switches, model", [
    (["/provider other"], "n"), (["/provider other", "/provider local"], "m"),
], ids=["away", "away-and-back"])
async def test_stale_model_picker_cannot_switch_profile(monkeypatch, switches, model):
    """Baseline regression: a model picked from the old profile's list becomes the new profile's.
    The switch was asked for first and both wait for the running turn. The same profile entered
    anew counts as another."""
    held = Stall()
    models = Models(monkeypatch, local=([held, chunk("ok")],))
    async with models.mounted() as (app, pilot):
        await _type(pilot, "hi")
        await _until(pilot, held.entered.is_set)
        for switch in switches:
            await _type(pilot, switch)
        await _pick(app, pilot, "down")

        held.release.set()
        await _idle(app, pilot)

        profile = switches[-1].removeprefix("/provider ")
        assert (app.config.provider, app.model, app.chat_loop.config.model) == (
            profile, model, model)
        assert models.asked[-1] == (profile, model)


async def _pick(app, pilot, *keys: str) -> None:
    """Choose from the list of models: the keys lead from the first one to the choice."""
    await _type(pilot, "/model")
    await _until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
    await pilot.press(*keys, "enter")
    await _until(pilot, lambda: len(app.screen_stack) == 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["typed", "picked"])
async def test_the_last_queued_choice_wins(monkeypatch, first):
    """Baseline regression: of two models chosen during a reply the first stays, and the second is
    dropped without a word."""
    held = Stall()
    models = Models(monkeypatch, local=([held, chunk("ok")],))
    async with models.mounted() as (app, pilot):
        models.built[0].listing = ["m1", "m3", "m4"]
        await _type(pilot, "hi")
        await _until(pilot, held.entered.is_set)
        if first == "typed":
            await _type(pilot, "/model m3")
        else:
            await _pick(app, pilot, "down")
        await _pick(app, pilot, "down", "down")
        assert app.model == "m"

        held.release.set()
        await _idle(app, pilot)

        assert (app.model, app.chat_loop.config.model) == ("m4", "m4")
        assert [line for line in _system_lines(app) if "Switched" in line] == [
            "Switched to model: m3", "Switched to model: m4"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command, switched_to", [
    ("/provider other", ("other", "n")), ("/model m2", ("local", "m2")),
], ids=["provider", "model"])
async def test_a_switch_under_an_open_picker(monkeypatch, command, switched_to):
    """Preservation: the list on the screen belongs to what a queued switch has just left."""
    held = Stall()
    models = Models(monkeypatch, local=([held, chunk("ok")],))
    async with models.mounted() as (app, pilot):
        await _type(pilot, "hi")
        await _until(pilot, held.entered.is_set)
        await _type(pilot, command)
        await _type(pilot, "/model")
        await _until(pilot, lambda: isinstance(app.screen, CLISelectScreen))
        held.release.set()
        await _until(pilot, lambda: (app.config.provider, app.model) == switched_to)

        await pilot.press("down", "enter")
        await _until(pilot, lambda: len(app.screen_stack) == 1)
        await _idle(app, pilot)

        assert (app.config.provider, app.model) == switched_to
        assert models.asked[-1] == switched_to


@pytest.mark.asyncio
@pytest.mark.parametrize("command, switched_to", [
    ("/provider other", ("other", "n")), ("/model m2", ("local", "m2")),
], ids=["provider", "model"])
@pytest.mark.parametrize("listing", [["m1", "m3"], [], RuntimeError("boom")],
                         ids=["list", "empty", "error"])
async def test_a_late_listing_is_dropped(monkeypatch, listing, command, switched_to):
    """Baseline regression: a list asked for before a switch, or its error, appears after it. From
    such a list the user would replace the model they have just typed."""
    models = Models(monkeypatch)
    async with models.mounted() as (app, pilot):
        first = models.built[0]
        first.listing = listing
        first.release_list.clear()
        await _type(pilot, "/model")
        await _until(pilot, first.listed.is_set)
        await _type(pilot, command)
        await _until(pilot, lambda: (app.config.provider, app.model) == switched_to)
        await _idle(app, pilot)
        lines = _system_lines(app)

        first.release_list.set()
        await asyncio.wait({first.lister})

        assert (len(app.screen_stack), _system_lines(app)) == (1, lines)


@pytest.mark.asyncio
async def test_failed_switch_keeps_active_provider(monkeypatch):
    """Preservation: a profile whose package is missing changes nothing, also during a reply."""
    held = Stall()
    models = Models(monkeypatch, local=([held, chunk("first reply")], [chunk("second reply")]))
    async with models.mounted() as (app, pilot):
        await _type(pilot, "one")
        await _until(pilot, held.entered.is_set)
        before = app.chat_loop.facts.snapshot
        await _type(pilot, "/provider claude")
        await pilot.pause()
        assert app.chat_loop.facts.snapshot == before
        held.release.set()
        await _idle(app, pilot)
        assert history(app)[-1]["content"] == "first reply"

        await _type(pilot, "two")
        await _until(pilot, lambda: history(app)[-1]["content"] == "second reply")

        assert (app.config.provider, models.built[0].calls) == ("local", 2)
        assert models.asked == [("local", "m")] * 2  # at the mount, and after the first reply


@pytest.mark.asyncio
async def test_clear_resets_reply_only(monkeypatch):
    """Baseline regression: the last reply outlives the conversation it belongs to. The model stays,
    so its limits do too, and an Ollama server is not asked once more."""
    final = {"done": True, "done_reason": "stop", "eval_count": 20}
    server = OllamaServer(
        stream(event("one"), event(**final, prompt_eval_count=900)),
        stream(event("two"), event(**final, prompt_eval_count=30)),
        ps={"models": [{"name": "m:latest", "model": "m:latest", "context_length": 4096}]},
    ).patch(monkeypatch)
    app = AyderApp()
    async with app.run_test() as pilot:
        await _type(pilot, "first")
        await _until(pilot, lambda: len(server.chats) == 1)
        await _idle(app, pilot)
        assert app.chat_loop.facts.snapshot.reply.prompt_tokens == 900
        await _type(pilot, "/clear")
        await _until(pilot, lambda: any("history cleared" in line for line in _system_lines(app)))
        await _until(pilot, lambda: not app.chat_loop.facts.snapshot.pending)

        facts = app.chat_loop.facts.snapshot
        assert (len(server.chats), facts.reply, facts.limits.window) == (1, None, 4096)
        lookups = server.lookups.count("ps")

        await _type(pilot, "again")
        await _until(pilot, lambda: len(server.chats) == 2)
        await _idle(app, pilot)

        assert app.chat_loop.facts.snapshot.reply.prompt_tokens == 30
        assert (server.lookups.count("ps"), lookups) == (2, 2)


@pytest.mark.asyncio
async def test_a_finished_request_keeps_no_history(monkeypatch):
    """Preservation: what /clear took out of the conversation does not stay in memory until the
    next request, which may be hours away."""
    models = Models(monkeypatch)
    async with models.mounted() as (app, pilot):
        await _type(pilot, "hi")
        await _until(pilot, lambda: history(app)[-1]["content"] == "ok")
        await _idle(app, pilot)
        gone = weakref.ref(app.conversation.snapshot)
        await _type(pilot, "/clear")
        await _until(pilot, lambda: len(history(app)) == 1)
        await _idle(app, pilot)

        gc.collect()
        assert gone() is None


# -- A turn that waits for the limits is cancelled (step 13) -------------------------------------


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """The app over a Claude profile without a cap: its first request waits for the held lookup."""
    config = (tmp_path / "config.toml").read_text()
    (tmp_path / "config.toml").write_text(config.replace('provider = "local"', 'provider = "claude"'))
    entry = HeldModels(anthropic_model(max_tokens=64000))
    server = ChatServer(httpx2, lambda body: stream_ok("anthropic"), listing=entry)
    patch_anthropic(monkeypatch, server)
    return AyderApp(), server, entry


async def _waits(app, pilot, prompt: str) -> None:
    await _type(pilot, prompt)
    await _until(pilot, lambda: app._run_task and app.chat_loop.facts.is_waiting(app._run_task))
    assert app.chat_loop.facts.is_waiting(app._run_task)


def _asked(body: dict) -> str:
    """All that one request says in the user's name."""
    assert {message["role"] for message in body["messages"]} == {"user"}
    return json.dumps([message["content"] for message in body["messages"]])


async def _cancel(app, pilot, key: str) -> None:
    if key == "ctrl+x":
        app.set_focus(None)  # the input box cuts with it
    await pilot.press(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["escape", "ctrl+c", "ctrl+x"])
@pytest.mark.parametrize("queued", [True, False], ids=["queued-before", "typed-after"])
async def test_escape_cancels_wait_only(claude, queued, key):
    """Baseline regression: the next request sends the abandoned prompt too, and the model does what
    the user cancelled. The lookup goes on, for the next prompt, and the chat still shows both."""
    app, server, entry = claude
    async with app.run_test() as pilot:
        await _waits(app, pilot, "the abandoned one")
        if queued:
            await _type(pilot, "the next one")
        await _cancel(app, pilot, key)
        if not queued:
            await _idle(app, pilot)
            await _type(pilot, "the next one")
        await _until(pilot, lambda: app._run_task and app.chat_loop.facts.is_waiting(app._run_task))
        assert server.chats == []
        entry.release.set()
        await _until(pilot, lambda: server.chats)
        await _idle(app, pilot)

        assert [line for line in _system_lines(app) if "cancelled" in line] == ["Turn cancelled."]
        assert [body["max_tokens"] for body in server.chats] == [64000]
        sent = _asked(server.chats[0])
        assert ("the abandoned one" in sent, sent.count("the next one")) == (False, 1)
        assert len(server.lookups) == 1
        chat = app.query_one("#chat-view", ChatView)
        assert [m["content"] for m in chat.messages if m["type"] == MessageType.USER] == [
            "the abandoned one", "the next one"]
        asked = [m["content"] for m in history(app) if m["role"] == "user"]
        assert asked == ["the abandoned one", "the next one"]  # the conversation keeps both


@pytest.mark.asyncio
@pytest.mark.parametrize("command, stays, goes", [
    ("/compact", ["an earlier request"], "summary"),
    ("/skill tidy sweep the floor", ["an earlier request", "Keep things tidy."], "sweep the floor"),
    ("!echo done", ["an earlier request", "$ echo done"], None),
], ids=["compact", "skill", "shell"])
async def test_escape_takes_back_only_the_request(claude, tmp_path, command, stays, goes):
    """Baseline regression, except the last case. The conversation that /compact was given, a skill
    that was loaded and a shell command that has run are not what Esc cancels."""
    skill = tmp_path / ".ayder" / "skills" / "tidy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: tidy\ndescription: d\n---\nKeep things tidy.\n")
    _, server, entry = claude
    app = AyderApp(permissions={"r", "x"})
    app.conversation.ask("an earlier request")
    app.conversation.close_request()
    async with app.run_test() as pilot:
        await _waits(app, pilot, command)
        await pilot.press("escape")
        await _idle(app, pilot)
        await _waits(app, pilot, "the next one")
        entry.release.set()
        await _until(pilot, lambda: server.chats)
        await _idle(app, pilot)

        sent = _asked(server.chats[0])
        assert goes is None or goes not in sent, sent
        assert [text for text in [*stays, "the next one"] if sent.count(text) != 1] == [], sent
        if command.startswith("/skill"):
            assert goes in str(history(app))  # the conversation keeps it


@pytest.mark.asyncio
async def test_the_first_prompt_goes_on_with_another_model(claude, request, tmp_path, monkeypatch):
    """Baseline regression: the prompt goes to the model that the user has left, once its server
    has said how long a reply may be. Now the other one gets it, once, and the request that was
    never made counts neither towards max_iterations nor as an iteration."""
    config = (tmp_path / "config.toml").read_text()
    (tmp_path / "config.toml").write_text(config.replace("[app]", "[app]\nmax_iterations = 1"))
    _, server, entry = claude
    reply = stream(event("one"), event(done=True, done_reason="stop"))
    ollama = OllamaServer(reply).patch(monkeypatch)
    app = AyderApp()
    phases, rounds = [], []
    for name in ("on_thinking_start", "on_thinking_stop"):
        monkeypatch.setattr(app._callbacks, name, partial(phases.append, name))
    sink = logger.add(
        lambda line: rounds.append(line.record["extra"]), level=0,
        filter=lambda record: record["extra"].get("evt") == "iteration",
    )
    request.addfinalizer(partial(logger.remove, sink))
    async with app.run_test() as pilot:
        await _waits(app, pilot, "first")
        await _type(pilot, "/provider local")
        await pilot.pause()
        entry.release.set()
        await _idle(app, pilot)

        assert (len(server.chats), len(ollama.chats)) == (0, 1)
        [chat] = ollama.chats
        assert [m["content"] for m in chat["messages"] if m["role"] == "user"] == ["first"]
        assert app.chat_loop.outcome.status == "completed"
        assert phases == ["on_thinking_start", "on_thinking_stop"]
        assert [event["n"] for event in rounds] == [1]


async def _open_picker(app, pilot) -> None:
    await pilot.press("@")


async def _paste(app, pilot) -> None:
    app.post_message(events.Paste("\n".join("abcdefgh")))
    await pilot.pause()


async def _select(app, pilot) -> None:
    app.screen.text_select_all()


async def _open_help(app, pilot) -> None:
    app.push_screen(CLIHelpScreen())
    await pilot.pause()


def _input(app) -> _SubmitTextArea:
    return app.screen_stack[0].query_one("#chat-input", _SubmitTextArea)


CLAIMS = {
    "picker": (_open_picker, lambda app: _input(app)._file_picker_active()),
    "paste": (_paste, lambda app: bool(_input(app)._pastes)),
    "selection": (_select, lambda app: bool(app.screen.selections)),
    "dialog": (_open_help, lambda app: len(app.screen_stack) > 1),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", list(CLAIMS))
async def test_escape_priority_and_idle_probe(claude, claim):
    """Preservation: whatever Esc does on the screen today, it still does that first. The turn goes
    on waiting. With no turn there is nothing to cancel, and the lookup goes on as well."""
    app, server, entry = claude
    show, shown = CLAIMS[claim]
    async with app.run_test() as pilot:
        await _until(pilot, entry.entered.is_set)
        await pilot.press("escape")
        await _waits(app, pilot, "first")
        await show(app, pilot)
        assert shown(app)

        await pilot.press("escape")
        await pilot.pause()
        assert (shown(app), app.is_turn_running) == (False, True)
        entry.release.set()
        await _until(pilot, lambda: server.chats)
        await _idle(app, pilot)

        assert not [line for line in _system_lines(app) if "cancelled" in line]
        assert (len(server.chats), len(server.lookups)) == (1, 1)
