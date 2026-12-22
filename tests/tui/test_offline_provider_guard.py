"""The offline guard really stands between the app's providers and the network (Context 1, step 11).

Each test mounts the real ``AyderApp`` over a real temporary profile with the SDK's own client: no
scripted provider and no injected transport. The guard answers the metadata and refuses the chat.

Kind: preservation (tests only; the guard is ``tests.offline_guard``). Environment: local-faked.
Layer: tui.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager

import aiohttp
import httpx
import httpx2
import pytest
import requests

from ayder_cli.context.facts import Limits
from ayder_cli.core import config as config_module
from ayder_cli.core.default_context_manager import TokenCounter
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.widgets import _SubmitTextArea
from tests.tui.pilot_wait import until
from tests.offline_guard import GUARD_MODEL, Seen, install
from tests.providers.facts_suite import MODES, make_provider

HI = [{"role": "user", "content": "hi"}]
_PROFILE = """config_version = "2.0"

[app]
provider = "guarded"

[llm.guarded]
driver = "{driver}"
model = "{model}"
api_key = "key-id.not-a-secret"
"""


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    """``async with mounted(driver, base_url=…)``: the app over that profile, and its pilot."""
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)

    @asynccontextmanager
    async def mount(driver: str, base_url: str | None = None):
        profile = _PROFILE.format(driver=driver, model=GUARD_MODEL)
        if base_url:
            profile += f'base_url = "{base_url}"\n'
        (tmp_path / "config.toml").write_text(profile)
        app = AyderApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            yield app, pilot

    return mount


async def _refused(app: AyderApp, provider_guard, stack: str) -> None:
    """One chat of the app's own provider is refused in this task."""
    with pytest.raises(pytest.fail.Exception, match="unexpected provider chat"):
        await app.chat_loop.llm.chat(HI, GUARD_MODEL)
    assert provider_guard.take_refusals() == [Seen(stack, "POST", "chat")]


@pytest.mark.asyncio
async def test_httpx_guard_on_ollama(provider_guard, mounted):
    async with mounted("ollama", "http://ollama.test/prefix") as (app, _):
        limits = await app.chat_loop.llm.limits(GUARD_MODEL)
        assert limits == Limits(32768, None, None, {"window": "model maximum"})
        assert provider_guard.routes("httpx")[:2] == ["ps", "show"]
        await _refused(app, provider_guard, "httpx")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "driver, route, expected",
    [
        ("openai", "models", Limits(1048576, None, 393216, {
            "window": "context_window", "max_output": "max_output_tokens"})),
        ("deepseek", "models", Limits(1048576, None, 393216, {
            "window": "context_window", "max_output": "max_output_tokens"})),
        ("anthropic", "model", Limits(1000000, None, 64000, {
            "window": "max_input_tokens", "max_output": "max_tokens"})),
    ],
)
async def test_httpx2_guard_on_models(provider_guard, mounted, driver, route, expected):
    async with mounted(driver, "https://llm.test/prefix/v1") as (app, _):
        assert await app.chat_loop.llm.limits(GUARD_MODEL) == expected
        assert set(provider_guard.routes("httpx2")) == {route}
        await _refused(app, provider_guard, "httpx2")


@pytest.mark.asyncio
@pytest.mark.parametrize("stack", ["aiohttp", "httpx2", "httpx"])
async def test_aiohttp_guard_on_google(provider_guard, mounted, monkeypatch, stack):
    """The stock client, and the two it falls back to where aiohttp is not installed. There its
    model request looks like Anthropic's."""
    if stack != "aiohttp":
        from google.genai import _api_client

        monkeypatch.setattr(_api_client, "has_aiohttp", False)
        monkeypatch.setenv("GOOGLE_GENAI_HTTP_CLIENT", stack)
    async with mounted("google") as (app, _):
        assert await app.chat_loop.llm.limits(GUARD_MODEL) == Limits(None, 1048576, 65536, {
            "max_input": "input_token_limit", "max_output": "output_token_limit"})
        assert set(provider_guard.routes(stack)) == {"model"}
        await _refused(app, provider_guard, stack)


@pytest.mark.asyncio
async def test_blocking_client_in_a_worker_thread(provider_guard, mounted):
    """The GLM SDK blocks, so the driver runs it in a thread."""
    async with mounted("glm") as (app, _):
        await _refused(app, provider_guard, "httpx")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_requests_guard_on_qwen(provider_guard, mode):
    """The DashScope SDK blocks as well, and has a stack of its own. The refusal is on record also
    when nobody sees it: here the request's task ends with it, and nothing asks that task."""
    provider = make_provider("qwen", base_url=None)

    async def ask():
        if mode == "chat":
            return await provider.chat(HI, GUARD_MODEL)
        return [part async for part in provider.stream_with_tools(HI, GUARD_MODEL)]

    await asyncio.gather(ask(), return_exceptions=True)
    assert provider_guard.take_refusals() == [Seen("requests", "POST", "chat")]


@pytest.mark.asyncio
@pytest.mark.parametrize("lib", [httpx, httpx2], ids=lambda lib: lib.__name__)
@pytest.mark.parametrize("path, route", [("/v1/chat/completions", "chat"), ("/api/show", "other")])
async def test_a_streamed_body_is_refused_too(provider_guard, lib, path, route):
    """Such a body cannot be read before it is sent, and an error of that reading would pass for
    one of the client. The only request whose body counts is refused without it."""
    async def body():
        yield b"{}"

    async with lib.AsyncClient() as client:
        await asyncio.gather(client.post(f"https://llm.test{path}", content=body()),
                             return_exceptions=True)
    assert provider_guard.take_refusals() == [Seen(lib.__name__, "POST", route)]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    b"", b"{", b"[]", b"{}", b'{"model": null}', b'{"model": []}', b'{"model": ""}',
    b'{"model": " "}', b'{"model": 7}',
])
async def test_a_malformed_metadata_request_is_refused(provider_guard, body):
    async with httpx.AsyncClient() as client:
        await asyncio.gather(client.post("http://ollama.test/api/show", content=body),
                             return_exceptions=True)
    assert provider_guard.take_refusals() == [Seen("httpx", "POST", "other")]


@pytest.mark.asyncio
async def test_an_unfamiliar_model_has_no_figures(provider_guard):
    async with httpx.AsyncClient() as client:
        reply = await client.post("http://ollama.test/api/show", json={"model": "some-other"})
    assert reply.json() == {"model_info": {}, "details": {}}


ENCODINGS = "https://openaipublic.blob.core.windows.net/encodings/"
VOCABULARY = ENCODINGS + "cl100k_base.tiktoken"


@pytest.fixture
def network(monkeypatch):
    """What passes a guard over ``requests``: an adapter underneath that records and sends none."""
    sent: list[str] = []

    def send(self, request, **kwargs):
        sent.append(request.url)
        reply = requests.Response()
        reply.status_code, reply._content = 200, b""
        return reply

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return sent, install(monkeypatch)


@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4", "claude", "any"])
def test_the_tokenizer_may_fetch_its_vocabulary(network, monkeypatch, tmp_path, model):
    """A machine without tiktoken's cached file, such as a new CI runner, gets it from the network.
    The real tokenizer asks here, and stops at the empty answer."""
    from tiktoken import registry

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "ENCODINGS", {})
    sent, guard = network
    with pytest.raises(ValueError, match="Hash mismatch"):
        TokenCounter(model)
    assert (sent, guard.take_refusals()) == ([VOCABULARY], [])


@pytest.mark.parametrize("url, extra", [
    (ENCODINGS + "v1/models", {}),
    (ENCODINGS + "o200k_base.tiktoken", {}),
    (VOCABULARY.replace("openaipublic", "elsewhere"), {}),
    (VOCABULARY, {"params": {"key": "k"}}),
    (VOCABULARY, {"data": b"hi"}),
    (VOCABULARY, {"headers": {"Authorization": "Bearer k"}}),
    (VOCABULARY, {"headers": {"X-Api-Key": "k"}}),
    (VOCABULARY, {"auth": ("user", "k")}),
    (VOCABULARY, {"cookies": {"session": "k"}}),
], ids=["path", "unused", "host", "query", "body", "authorization", "key", "auth", "cookie"])
def test_nothing_else_passes_as_a_vocabulary(network, url, extra):
    """Only the bare download is no provider's request."""
    sent, guard = network
    with contextlib.suppress(pytest.fail.Exception):
        requests.get(url, **extra)
    assert (sent, guard.take_refusals()) == ([], [Seen("requests", "GET", "other")])


def test_a_vocabulary_is_only_fetched(network):
    sent, guard = network
    with contextlib.suppress(pytest.fail.Exception):
        requests.post(VOCABULARY)
    assert (sent, guard.take_refusals()) == ([], [Seen("requests", "POST", "other")])


@pytest.mark.asyncio
@pytest.mark.parametrize("stack", ["httpx", "httpx2", "aiohttp", "requests"])
async def test_any_other_request_is_refused(provider_guard, stack):
    async def ask():
        if stack == "aiohttp":
            async with aiohttp.ClientSession() as session:
                await session.get("https://elsewhere.test/v1/usage?key=k")
        elif stack == "requests":
            await asyncio.to_thread(requests.get, "https://elsewhere.test/v1/usage?key=k")
        else:
            async with {"httpx": httpx, "httpx2": httpx2}[stack].AsyncClient() as client:
                await client.get("https://elsewhere.test/v1/usage?key=k")

    with pytest.raises(pytest.fail.Exception, match="^unexpected network request$"):
        await ask()
    assert provider_guard.take_refusals() == [Seen(stack, "GET", "other")]


@pytest.mark.asyncio
async def test_a_refusal_in_a_turn_still_fails_the_test(provider_guard, mounted):
    """An unscripted chat in a mounted app's turn ends the turn's task, which no test awaits. The
    guard's record is what fails that test at its end."""
    async with mounted("ollama") as (app, pilot):
        box = app.query_one("#chat-input", _SubmitTextArea)
        box.focus()
        box.text = "hi"
        await pilot.press("enter")
        await until(pilot, provider_guard.refused)

        with pytest.raises(pytest.fail.Exception, match=r"unexpected provider chat \(httpx POST chat\)"):
            provider_guard.check()
        assert provider_guard.take_refusals() == [Seen("httpx", "POST", "chat")]
        provider_guard.check()
