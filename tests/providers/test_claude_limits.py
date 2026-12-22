"""Claude's reply cap: the one the user set, or else the model's maximum (Context 1, step 9, R1–R2).

The API requires a cap in every request. Without one in the request's options the driver waits for
the limits lookup, before the request takes a slot or starts a timer, and never makes a figure up.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

import httpx2
import pytest

from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.application import runtime_factory
from ayder_cli.context.facts import UNKNOWN_LIMITS
from ayder_cli.core import config as config_module
from ayder_cli.core.config import Config, load_config_for_provider
from ayder_cli.core.context import ProjectContext
from ayder_cli.providers.facts_session import FactsSession, ModelSwitched
from ayder_cli.providers.request_slots import RequestSlots
from tests.loops.turn_fakes import LimitedProvider, chunk, make_loop
from tests.providers.facts_suite import (
    MODES,
    ChatServer,
    collect,
    make_provider,
    run_between,
    wrap,
)
from tests.providers.llm_http_fakes import (
    anthropic_model,
    patch_anthropic,
    status,
    stream_ok,
)

both_modes = pytest.mark.parametrize("mode", MODES)
# A profile's options without a reply cap.
UNCAPPED = {"max_context_tokens": 4096, "stop_sequences": ["END"]}


class HeldModels:
    """The models endpoint, which answers when the test releases it."""

    def __init__(self, answer: httpx2.Response, trace: list | None = None) -> None:
        self._answer, self._trace = answer, [] if trace is None else trace
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self) -> httpx2.Response:
        self._trace.append("lookup")
        self.entered.set()
        await self.release.wait()
        return self._answer


class RecordingSlots(RequestSlots):
    def __init__(self, trace: list) -> None:
        super().__init__(1)
        self._trace = trace

    @asynccontextmanager
    async def hold(self, limit_from=None):
        async with super().hold(limit_from):
            self._trace.append("slot")
            yield


def _claude(listing, *replies, **config) -> tuple[ChatServer, object]:
    """A server of its own and the driver that talks to it."""
    server = ChatServer(httpx2, *(replies or [lambda body: stream_ok("anthropic")]), listing=listing)
    with pytest.MonkeyPatch.context() as patched:
        patch_anthropic(patched, server)
        return server, make_provider("anthropic", **config)


def _caps(server: ChatServer) -> list[int]:
    return [body["max_tokens"] for body in server.chats]


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wiring", ["direct", "retry-on", "retry-off", "nested"])
async def test_omitted_cap_waits_outside_slot(monkeypatch, mode, wiring):
    """Baseline regression: a request without a configured cap is sent with ayder's own 32768, and
    in a whole reply not sent at all."""
    trace: list[str] = []
    models = HeldModels(anthropic_model(max_tokens=64000), trace)

    def answer(body):
        trace.append("chat")
        return stream_ok("anthropic")

    server, provider = _claude(models, answer)
    slots = RecordingSlots(trace)
    if wiring == "nested":  # a registered driver may bring a wrapper of its own
        provider = wrap(provider)
    if wiring != "direct":
        provider = wrap(
            provider, enabled=wiring != "retry-off", request_timeout_seconds=60, slots=slots
        )
    real = asyncio.timeout

    def timeout(seconds):
        if seconds is not None:
            trace.append("timer")
        return real(seconds)

    monkeypatch.setattr(asyncio, "timeout", timeout)

    async def look():
        return list(trace), slots.in_use

    out, while_held = await run_between(collect(provider, mode, options=UNCAPPED), models, look())

    # The wrapped lookup has the one timer that bounds it; the request has none yet.
    lookup = ["lookup"] if wiring == "direct" else ["timer", "lookup"]
    request = {"direct": ["chat"]}.get(
        wiring, ["slot", "timer", "chat"] if mode == "stream" else ["slot", "chat"]
    )
    assert while_held == (lookup, 0)
    assert trace[: trace.index("chat") + 1] == [*lookup, *request]
    assert (out.text, out.error) == ("ok", None)
    assert (_caps(server), len(server.lookups)) == ([64000], 1)


@pytest.mark.asyncio
async def test_retries_keep_the_cap():
    """Baseline regression: 32768 is sent. The second attempt does not look the model up again."""
    server, provider = _claude(
        anthropic_model(max_tokens=64000), status(529), stream_ok("anthropic")
    )

    out = await collect(wrap(provider), "stream")

    assert (_caps(server), len(server.lookups)) == ([64000, 64000], 1)
    assert (out.text, out.error) == ("ok", None)


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize(
    "answer, wrapped",
    [
        pytest.param(lambda: anthropic_model(max_input_tokens=1000000), False, id="no-maximum"),
        pytest.param(lambda: anthropic_model(max_tokens=0), True, id="maximum-of-zero"),
        pytest.param(lambda: status(401), False, id="http-401"),
        pytest.param(lambda: status(404), True, id="http-404-wrapped"),
        pytest.param(lambda: HeldModels(anthropic_model(max_tokens=64000)), True, id="too-late"),
    ],
)
async def test_unknown_cap_prevents_send(loguru_caplog, mode, answer, wrapped):
    """Baseline regression: a request without a usable cap is sent with 32768."""
    server, provider = _claude(answer())
    if wrapped:
        provider = wrap(provider, request_timeout_seconds=0.01)

    out = await collect(provider, mode, options=UNCAPPED)

    assert "Set max_output_tokens" in str(out.error)
    assert (len(server.lookups), server.chats) == (1, [])
    assert loguru_caplog.only("ERROR").messages == []


@pytest.mark.asyncio
@both_modes
async def test_nested_wrappers_end_the_wait_for_a_cap(mode):
    """Baseline regression: a session drops the outer wrapper's deadline for the inner wrapper's 0.
    Its request waits on, holds the only slot, and is sent when the late answer arrives."""
    models = HeldModels(anthropic_model(max_tokens=64000))
    server, driver = _claude(models)
    slots = RequestSlots(1)
    provider = wrap(wrap(driver), request_timeout_seconds=0.01, slots=slots)
    session = FactsSession(provider, "m", driver="anthropic")

    async def ask():
        with session.bound():
            return await collect(provider, mode)

    session.start()
    await models.entered.wait()
    request = asyncio.create_task(ask())
    # A lookup that starts later, with the same deadline, says when the session's has passed.
    _, control = _claude(HeldModels(anthropic_model(max_tokens=1)))
    assert await wrap(control, request_timeout_seconds=0.01).limits("m") == UNKNOWN_LIMITS
    try:
        assert (session.snapshot.pending, slots.in_use) == (False, 0)
        assert "Set max_output_tokens" in str((await request).error)

        models.release.set()
        assert "Set max_output_tokens" in str((await ask()).error)
        assert (server.chats, len(server.lookups)) == ([], 1)
    finally:
        models.release.set()
        await session.aclose()


_CONFIG = """config_version = "2.0"

[app]
provider = "claude"
{app}

[llm.claude]
driver = "anthropic"
api_key = "k"
model = "m"
{profile}
"""


@pytest.mark.asyncio
async def test_real_cap_sources(tmp_path, monkeypatch):
    """Baseline regression: a config without the setting sends the same 32768 as one that sets it.

    Each source goes through the real file, profile and agent loading. A set cap needs no lookup:
    its request is answered although the models endpoint never is."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    registry = MagicMock()
    registry.get_system_prompts.return_value = ""

    async def sent(app="", profile="", agent=None) -> tuple[list[int], int]:
        (tmp_path / "config.toml").write_text(_CONFIG.format(app=app, profile=profile))
        models = HeldModels(anthropic_model(max_tokens=64000))
        server = ChatServer(httpx2, stream_ok("anthropic"), listing=models)
        with pytest.MonkeyPatch.context() as patched, patch.object(
            runtime_factory, "create_default_registry", return_value=registry
        ):
            patch_anthropic(patched, server)
            config = load_config_for_provider("claude")
            if agent is None:
                runtime = runtime_factory.create_runtime(config=config, project_root=tmp_path)
            else:
                runtime = runtime_factory.create_agent_runtime(
                    agent_config=AgentDefinition.parse("a.md", f"---\n{agent}\n---\nReview."),
                    parent_config=config, project_ctx=ProjectContext(tmp_path),
                    process_manager=MagicMock(), permissions={"r"},
                )
        # The loop leaves an unset cap out of the request's options.
        cap = runtime.config.max_output_tokens
        out, _ = await run_between(
            collect(
                runtime.llm_provider, "stream",
                options={} if cap is None else {"max_output_tokens": cap},
            ),
            models, asyncio.sleep(0),
        )
        assert out.error is None
        return _caps(server), len(server.lookups)

    default, low = "max_output_tokens = 32768", "max_output_tokens = 2048"
    assert {
        "omitted": await sent(),
        "app": await sent(app=default),
        "profile": await sent(profile=default),
        "profile over app": await sent(app=default, profile=low),
        "agent without one": await sent(agent='description = "x"'),
        "agent with its profile's": await sent(profile=low, agent='description = "x"'),
        "agent": await sent(agent=default),
        "agent over profile": await sent(profile=low, agent=default),
    } == {
        "omitted": ([64000], 1),
        "app": ([32768], 0),
        "profile": ([32768], 0),
        "profile over app": ([2048], 0),
        "agent without one": ([64000], 1),
        "agent with its profile's": ([2048], 0),
        "agent": ([32768], 0),
        "agent over profile": ([32768], 0),
    }


class RunningSession:
    """A session whose lookup is open, and its requests, made the way the chat loop makes them."""

    def __init__(self, maximum: int, *, wrapped: bool) -> None:
        self.models = HeldModels(anthropic_model(max_tokens=maximum))
        self.server, driver = _claude(self.models)
        self.provider = wrap(driver) if wrapped else driver
        self.facts = FactsSession(self.provider, "m", driver="anthropic")

    async def start(self) -> RunningSession:
        self.facts.start()
        await self.models.entered.wait()
        return self

    async def ask(self, mode: str, provider=None):
        with self.facts.bound():
            return await collect(provider or self.provider, mode)

    async def waiting(self, mode: str) -> asyncio.Task:
        """A request that is held up by the lookup."""
        asked = asyncio.Event()

        async def ask():
            asked.set()
            return await self.ask(mode)

        task = asyncio.create_task(ask())
        await asked.wait()
        assert self.facts.is_waiting(task)
        return task


def _assert_sessions_can_be_bound():
    assert hasattr(FactsSession, "bound"), "a request cannot use its session's lookup"


@pytest.mark.asyncio
@both_modes
@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
async def test_requests_share_their_sessions_lookup(mode, wrapped):
    """New interface. Two sessions wait at the same time: each request takes the answer of its own
    session's one lookup, and so does the next one."""
    _assert_sessions_can_be_bound()
    large = await RunningSession(64000, wrapped=wrapped).start()
    small = await RunningSession(8000, wrapped=wrapped).start()
    first, second = await large.waiting(mode), await small.waiting(mode)

    small.models.release.set()
    assert (await second).text == "ok"
    assert (_caps(small.server), large.server.chats) == ([8000], [])
    large.models.release.set()
    assert (await first).text == "ok"
    assert (await large.ask(mode)).text == "ok"

    assert _caps(large.server) == [64000, 64000]
    assert [len(s.server.lookups) for s in (large, small)] == [1, 1]
    # Another provider's request, made while this session is bound, asks for itself.
    assert (await large.ask(mode, small.provider)).text == "ok"
    assert (_caps(small.server), len(small.server.lookups)) == ([8000, 8000], 2)
    for session in (large, small):
        await session.facts.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["switch", "close", "cancel"])
async def test_a_waiting_request_is_never_sent(ends):
    """New interface. A switch, the session's end or a cancellation ends the wait, not a chat."""
    _assert_sessions_can_be_bound()
    session = await RunningSession(64000, wrapped=True).start()
    request = await session.waiting("stream")

    if ends == "cancel":
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert session.facts.snapshot.pending  # the lookup goes on for the next request
    else:
        if ends == "switch":
            session.facts.switch(object(), "other")
        else:
            await session.facts.aclose()
        error = (await request).error
        if ends == "switch":  # the loop asks the other model instead
            assert isinstance(error, ModelSwitched)
        else:
            assert "Set max_output_tokens" in str(error)

    assert session.server.chats == []
    await session.facts.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["cancel", "no-maximum", "switch"])
async def test_only_a_request_that_goes_out_counts(ends):
    """Baseline regression: a first request that was never sent counts among those since the last
    fold, and as one of the turn's calls. Switch: preservation, the request goes out once."""
    session = RunningSession(0 if ends == "no-maximum" else 64000, wrapped=True)
    loop, other = make_loop(session.provider, model="m"), LimitedProvider([chunk("Fine.")])
    loop.facts.start()
    await session.models.entered.wait()
    turn = asyncio.create_task(loop.run())
    while not loop.facts.is_waiting(turn):
        await asyncio.sleep(0)

    if ends == "cancel":
        loop.cb.cancelled = True
        loop.conversation.abandon_request()
        turn.cancel()
    elif ends == "no-maximum":
        session.models.release.set()
    else:
        loop.llm, loop.config.model = other, "other"
        loop.switch_facts(Config(provider="other", driver="openai"))
    await asyncio.wait({turn})
    await loop.facts.aclose()

    sent = int(ends == "switch")
    assert (session.server.chats, other.calls) == ([], sent)
    progress = loop.conversation.snapshot.progress
    assert (progress.requests_since_compaction, loop.context.allowance.made) == (sent, sent)
    status = {"cancel": "cancelled", "no-maximum": "failed", "switch": "completed"}[ends]
    assert loop.outcome.status == status
