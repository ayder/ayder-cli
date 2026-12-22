"""/model listing: surfaced server errors and the evren terms-acceptance modal.

HTTP is faked with httpx.MockTransport; the 403 body is the one the evren gateway
returned before the account accepted its terms (2026-09-29).
"""

import asyncio
import json
from types import SimpleNamespace
from typing import Callable
from unittest.mock import patch

import httpx
import openai
import pytest
from textual.app import App
from textual.widgets import Markdown

from ayder_cli.core.config import Config
from ayder_cli.providers.facts_session import FactsSession
from ayder_cli.providers.impl.openai import OpenAIProvider
from ayder_cli.tui.commands import _list_and_show_models
from ayder_cli.tui.screens import CLISelectScreen, EvrenTermsScreen

EVREN = "https://evren-llmapi.ssyz.org.tr/v1"
OTHER = "https://api.example.com/v1"

TERMS_403 = {
    "error": {
        "message": (
            "kullanım şartlarının güncel sürümünü (v1) kabul etmeniz gerekiyor - metni GET "
            '/v1/terms/text ile okuyup POST /v1/terms/accept {"version": 1} ile onaylayın'
        ),
        "type": "permission_error",
        "param": None,
        "code": "terms_not_accepted",
        "evren": {"required_terms_version": 1},
    }
}
TERMS_TEXT = {
    "version": 1,
    "doc_path": "docs/legal/x.md",
    "content": "# EVREN Kullanım Şartları\n\nMadde 1.",
}
ACCEPTED = {"accepted_version": 1, "accepted_at": "2026-09-29T11:27:40.291459+00:00"}
MODELS = {
    "object": "list",
    "data": [
        {"id": "deepseek-v4-flash", "object": "model", "created": 0, "owned_by": "evren"},
        {"id": "dots-ocr", "object": "model", "created": 0, "owned_by": "evren"},
    ],
}
EMPTY = {"object": "list", "data": []}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeGateway:
    """Serves /v1/models from a queue (the last entry repeats) and the terms endpoints."""

    def __init__(self, models: list[httpx.Response], terms_text: httpx.Response | None = None):
        self.models = models
        self.terms_text = terms_text or httpx.Response(200, json=TERMS_TEXT)
        self.accepted = httpx.Response(200, json=ACCEPTED)
        self.requests: list[tuple[str, str, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/v1/models":
            return self.models.pop(0) if len(self.models) > 1 else self.models[0]
        if request.url.path == "/v1/terms/text":
            return self.terms_text
        if request.url.path == "/v1/terms/accept":
            return self.accepted
        return httpx.Response(404)

    def calls(self, method: str, path: str) -> list[object]:
        return [body for m, p, body in self.requests if m == method and p == path]


class ChatRecorder:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def add_system_message(self, text: str) -> None:
        self.messages.append(text)


class HarnessApp(App):
    """The slice of AyderApp that /model listing touches."""

    def __init__(self, base_url: str, gateway: FakeGateway) -> None:
        super().__init__()
        self.config = Config(provider="openai", base_url=base_url, api_key="k", model="m")
        self.model = "m"
        self.client = openai.AsyncOpenAI(
            base_url=base_url,
            api_key="k",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(gateway)),
        )
        self.llm = OpenAIProvider(self.config)
        self.llm.client = self.client
        self.chat_loop = SimpleNamespace(facts=FactsSession(self.llm, "m"))
        self.pushed: list[type] = []
        self.decided = asyncio.Event()  # the answer to a dialog has been dealt with
        self.on_worker: Callable[[], None] = lambda: None

    def switch(self) -> None:
        """What a committed ``/provider other`` changes of this slice."""
        self.config = Config(provider="other", driver="openai", api_key="k", model="n")
        self.llm = OpenAIProvider(self.config)
        self.chat_loop.facts.switch(self.llm, "n")

    def push_screen(self, screen, callback=None, **kwargs):  # type: ignore[override]
        self.pushed.append(type(screen))

        def decided(result) -> None:
            callback(result)
            self.decided.set()

        return super().push_screen(screen, decided if callback else None, **kwargs)

    def run_worker(self, work, **kwargs):  # type: ignore[override]
        worker = super().run_worker(work, **kwargs)
        self.on_worker()  # the worker's task exists and has not started
        return worker

    async def settled(self) -> None:
        """Return once the dialog's answer and all that it started are done."""
        await self.decided.wait()
        await self.workers.wait_for_complete()

    def request_turn(self, prepare: Callable[[], None], run_loop: bool = True) -> None:
        prepare()

    def update_system_prompt_model(self) -> None:
        pass


async def _run_listing(base_url: str, gateway: FakeGateway, then=None):
    """Run /model listing in the harness; `then(app, pilot)` drives the modal."""
    app = HarnessApp(base_url, gateway)
    chat = ChatRecorder()
    with patch("ayder_cli.providers.evren.make_client", return_value=app.client):
        async with app.run_test() as pilot:
            await _list_and_show_models(app, chat)  # type: ignore[arg-type]
            await pilot.pause()
            if then is not None:
                await then(app, pilot)
    return app, chat


@pytest.mark.anyio
async def test_model_listing_error_is_surfaced():
    gateway = FakeGateway([httpx.Response(403, json=TERMS_403)])

    app, chat = await _run_listing(OTHER, gateway)

    assert any(m.startswith("Error listing models:") and "403" in m for m in chat.messages), chat.messages
    assert not any(m.startswith("Current model:") for m in chat.messages)
    assert EvrenTermsScreen not in app.pushed
    assert not [r for r in gateway.requests if r[1].startswith("/v1/terms/")]


@pytest.mark.anyio
async def test_empty_listing_shows_current_model():
    gateway = FakeGateway([httpx.Response(200, json=EMPTY)])

    _app, chat = await _run_listing(OTHER, gateway)

    assert chat.messages == ["Current model: m"]


@pytest.mark.anyio
async def test_evren_terms_approve():
    gateway = FakeGateway(
        [httpx.Response(403, json=TERMS_403), httpx.Response(200, json=MODELS)]
    )
    seen: dict[str, object] = {}

    async def approve(app, pilot):
        assert isinstance(app.screen, EvrenTermsScreen)
        seen["content"] = app.screen.query_one("#terms-content", Markdown).source
        seen["focused"] = app.focused.id if app.focused else None
        await pilot.click("#terms-approve")
        await app.settled()
        assert isinstance(app.screen, CLISelectScreen)
        seen["select_items"] = getattr(app.screen, "items", None)

    _app, chat = await _run_listing(EVREN, gateway, approve)

    assert "Madde 1." in str(seen["content"])
    assert seen["focused"] == "terms-deny"
    assert gateway.calls("POST", "/v1/terms/accept") == [{"version": 1}]
    assert any("evren" in m and "v1" in m and "ccepted" in m for m in chat.messages), chat.messages
    assert seen["select_items"] == [("deepseek-v4-flash", "deepseek-v4-flash"), ("dots-ocr", "dots-ocr")]


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["escape", "click"])
async def test_evren_terms_deny(how):
    gateway = FakeGateway([httpx.Response(403, json=TERMS_403)])

    async def deny(app, pilot):
        assert isinstance(app.screen, EvrenTermsScreen)
        if how == "escape":
            await pilot.press("escape")
        else:
            await pilot.click("#terms-deny")
        await app.settled()
        assert not isinstance(app.screen, EvrenTermsScreen)

    _app, chat = await _run_listing(EVREN, gateway, deny)

    assert gateway.calls("POST", "/v1/terms/accept") == []
    assert any("evren" in m and "not accepted" in m for m in chat.messages), chat.messages


@pytest.mark.anyio
async def test_evren_terms_second_refusal():
    gateway = FakeGateway([httpx.Response(403, json=TERMS_403)])

    async def approve(app, pilot):
        assert isinstance(app.screen, EvrenTermsScreen)
        await pilot.click("#terms-approve")
        await app.settled()

    app, chat = await _run_listing(EVREN, gateway, approve)

    assert len(gateway.calls("GET", "/v1/models")) == 2
    assert app.pushed.count(EvrenTermsScreen) == 1
    assert len(gateway.calls("POST", "/v1/terms/accept")) == 1
    assert any(m.startswith("Error listing models:") for m in chat.messages), chat.messages


@pytest.mark.anyio
@pytest.mark.parametrize(
    "during, answer, lines",
    [
        ("the text", 200, []),
        ("the decision", 200, []),
        ("the worker's start", 200, []),
        ("the acceptance", 200, ["Accepted evren terms v1 for the profile 'openai'."]),
        ("the acceptance", 500, ["Could not accept evren terms for the profile 'openai': "]),
    ],
)
async def test_a_switch_ends_the_terms_flow(during, answer, lines):
    """Baseline regression: the acceptance is sent for a profile that the user has left, or its
    result passes for one of the new profile. The switch happens here at each of the waits, and
    where the approval's worker is queued and has not started. What was sent before is reported."""
    apps: list[HarnessApp] = []

    class SwitchingGateway(FakeGateway):
        def __call__(self, request):
            waits = {"/v1/terms/text": "the text", "/v1/terms/accept": "the acceptance"}
            if waits.get(request.url.path) == during:
                apps[0].switch()
            return super().__call__(request)

    gateway = SwitchingGateway(
        [httpx.Response(403, json=TERMS_403), httpx.Response(200, json=MODELS)]
    )
    if answer != 200:
        gateway.accepted = httpx.Response(answer, json={"error": {"message": "boom"}})
    app, chat = HarnessApp(EVREN, gateway), ChatRecorder()
    apps.append(app)
    if during == "the worker's start":
        app.on_worker = app.switch
    with patch("ayder_cli.providers.evren.make_client", return_value=app.client):
        async with app.run_test() as pilot:
            await _list_and_show_models(app, chat)  # type: ignore[arg-type]
            await pilot.pause()
            if during == "the decision":
                app.switch()
            if isinstance(app.screen, EvrenTermsScreen):
                await pilot.click("#terms-approve")
                await app.settled()

    assert app.pushed == ([] if during == "the text" else [EvrenTermsScreen])
    assert gateway.calls("POST", "/v1/terms/accept") == ([{"version": 1}] if lines else [])
    assert len(gateway.calls("GET", "/v1/models")) == 1
    assert len(chat.messages) == len(lines)
    assert all(shown.startswith(line) for shown, line in zip(chat.messages, lines)), chat.messages


@pytest.mark.anyio
async def test_evren_terms_text_failure():
    gateway = FakeGateway(
        [httpx.Response(403, json=TERMS_403)],
        terms_text=httpx.Response(500, json={"error": {"message": "boom", "code": "http_500"}}),
    )

    app, chat = await _run_listing(EVREN, gateway)

    assert any("evren" in m and "500" in m for m in chat.messages), chat.messages
    assert EvrenTermsScreen not in app.pushed
    assert gateway.calls("POST", "/v1/terms/accept") == []
