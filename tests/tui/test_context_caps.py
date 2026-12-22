"""The app sends the caps of the profile it is on (Context 2, steps 8 and 9, A29, A35).

The real ``AyderApp`` runs over a real temporary profile, and the SDK's own client sends to a
scripted server. Environment: local-faked. Layer: tui.
"""

from __future__ import annotations

import json
import tomllib

import pytest
from textual.widgets import Button, Checkbox, Input

from ayder_cli.core import config as config_module
from ayder_cli.core.config import load_config_for_provider
from ayder_cli.core.config_editor import PRESETS
from ayder_cli.tui.app import AyderApp
from ayder_cli.tui.config_wizard import ConfigWizardScreen, ProfileFormScreen, ProviderTypeScreen
from tests.providers.llm_http_fakes import Script, patch_openai, stream_ok
from tests.providers.ollama_http import OllamaServer, event, stream
from tests.tui.pilot_wait import until
from tests.tui.test_facts_lifecycle import _idle, _type

_PROFILES = """config_version = "2.0"
[app]
provider = "large"
[llm.large]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
max_context_tokens = 8192
max_output_tokens = 1024
stop_sequences = ["END"]
[llm.small]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
max_output_tokens = 2048
stop_sequences = ["STOP"]
[llm.plain]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
"""


@pytest.fixture
def config_file(tmp_path, monkeypatch, install_global_plugins):
    install_global_plugins()
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path / "config.toml"


@pytest.fixture
def server(monkeypatch) -> OllamaServer:
    return OllamaServer(
        stream(event("ok", done=True, done_reason="stop")), ps={"models": []}
    ).patch(monkeypatch)


@pytest.mark.asyncio
async def test_switch_takes_the_profiles_caps(config_file, server):
    """Baseline regression: the server hears of no cap and no stop sequence, and the loop keeps the
    reply cap and the stop sequences of the profile that was left."""
    config_file.write_text(_PROFILES)
    app = AyderApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        for profile in ("large", "small", "plain"):
            if app.config.provider != profile:
                await _type(pilot, f"/provider {profile}")
                await until(pilot, lambda: app.config.provider == profile)
            await _type(pilot, "hi")
            await pilot.pause()
            await _idle(app, pilot)

    assert [body.get("options") for body in server.chats] == [
        {"num_ctx": 8192, "num_predict": 1024, "stop": ["END"]},
        {"num_predict": 2048, "stop": ["STOP"]},
        None,
    ]


# --- /config ------------------------------------------------------------------------------------

_INTERLEAVED = """config_version = "2.0"
# at home
[llm.local]
driver = "ollama"  # native
base_url = "http://ollama.test"
model = "m"
num_ctx = 65536
[app]
provider = "local"
{app}
[llm.deep]
driver = "deepseek"
base_url = "https://deep.test/v1"
api_key = "k"  # work
model = "d"
num_ctx = 4096
max_concurrent_requests = 2
"""


async def _open(app, pilot, *keys: str) -> ProfileFormScreen:
    """/config, then ``keys`` up to a profile's form."""
    await _type(pilot, "/config")
    await until(pilot, lambda: isinstance(app.screen, ConfigWizardScreen))
    await pilot.press(*keys)
    await until(pilot, lambda: isinstance(app.screen, ProfileFormScreen))
    return app.screen


async def _save(app, pilot, form: ProfileFormScreen, **fields: str) -> None:
    """Fill the form in, save it and go back to the chat."""
    for key, text in fields.items():
        found = form.query(f"#adv-{key}")
        assert found, f"the form has no {key}"
        found.first(Input).value = text
    form.query_one("#save", Button).press()
    await until(pilot, lambda: isinstance(app.screen, ConfigWizardScreen))
    await pilot.press("escape")
    await until(pilot, lambda: app.screen is app.screen_stack[0])
    await _idle(app, pilot)


@pytest.mark.asyncio
@pytest.mark.parametrize("app_cap", [None, 2048], ids=["alone", "over-the-app's"])
async def test_clear_one_profile_cap(app_cap, config_file, server):
    """Baseline regression: the form has no field for the context cap, and an Ollama profile's has
    none for its reply cap or stop sequences.

    Each save is read back from the file and heard by the server."""
    config_file.write_text(
        _INTERLEAVED.format(app="" if app_cap is None else f"max_output_tokens = {app_cap}")
    )
    inherited = {} if app_cap is None else {"num_predict": app_cap}
    stop = {"stop_sequences": ["END"]}
    steps = [
        ({"max_context_tokens": "8192", "max_output_tokens": "1024", "stop_sequences": "END"},
         {"max_context_tokens": 8192, "max_output_tokens": 1024, **stop},
         {"num_ctx": 8192, "num_predict": 1024, "stop": ["END"]}),
        ({"max_context_tokens": ""},
         {"max_output_tokens": 1024, **stop}, {"num_predict": 1024, "stop": ["END"]}),
        ({"max_context_tokens": "8192", "max_output_tokens": ""},
         {"max_context_tokens": 8192, **stop}, {"num_ctx": 8192, **inherited, "stop": ["END"]}),
        ({"max_context_tokens": ""}, stop, {**inherited, "stop": ["END"]}),
    ]
    app = AyderApp()
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        await _type(pilot, "hi")
        await _idle(app, pilot)
        assert (server.chats[-1].get("options") or {}) == inherited
        for number, (fields, saved, sent) in enumerate(steps):
            form = await _open(app, pilot, "e")
            # The user's editor saves another table while the form is open.
            config_file.write_text(config_file.read_text() + f"# note {number}\n")
            await _save(app, pilot, form, **fields)
            assert tomllib.loads(config_file.read_text())["llm"]["local"] == {
                "driver": "ollama", "base_url": "http://ollama.test", "model": "m", **saved,
            }
            await _type(pilot, "hi")
            await _idle(app, pilot)
            assert (server.chats[-1].get("options") or {}) == sent

    text = config_file.read_text()
    kept = ["# at home", "# native", "# work", *(f"# note {n}" for n in range(len(steps)))]
    assert [comment for comment in kept if comment not in text] == []
    deep = tomllib.loads(text)["llm"]["deep"]
    assert (deep["num_ctx"], deep["max_concurrent_requests"]) == (4096, 2)


@pytest.mark.asyncio
async def test_clear_deepseek_reply_cap(config_file, server, monkeypatch):
    """Baseline regression: a DeepSeek profile's form has neither cap."""
    config_file.write_text(_INTERLEAVED.format(app=""))
    deepseek = Script([stream_ok("openai")])
    patch_openai(monkeypatch, deepseek)
    app = AyderApp()
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        await _type(pilot, "/provider deep")
        await until(pilot, lambda: app.config.provider == "deep")
        heard = []
        for text in ("512", ""):
            await _save(
                app, pilot, await _open(app, pilot, "down", "e"),
                max_context_tokens=text, max_output_tokens=text,
            )
            await _type(pilot, "hi")
            await _idle(app, pilot)
            body = json.loads(deepseek.requests[-1].content)
            profile = tomllib.loads(config_file.read_text())["llm"]["deep"]
            heard.append((body.get("max_tokens"), profile))

    rest = {"driver": "deepseek", "base_url": "https://deep.test/v1", "api_key": "k",
            "model": "d", "max_concurrent_requests": 2}
    assert heard == [
        (512, {**rest, "max_context_tokens": 512, "max_output_tokens": 512}), (None, rest),
    ]


@pytest.mark.asyncio
async def test_new_profile_inherits_provider(config_file, server):
    """Baseline regression: a profile made from a preset is given a context size of ayder's own."""
    config_file.write_text(_PROFILES)
    app = AyderApp()
    async with app.run_test(size=(100, 60)) as pilot:
        await pilot.pause()
        filled = {}
        for number, name in enumerate(PRESETS):
            await _type(pilot, "/config")
            await until(pilot, lambda: isinstance(app.screen, ConfigWizardScreen))
            await pilot.press("a")
            await until(pilot, lambda: isinstance(app.screen, ProviderTypeScreen))
            await pilot.press(*["down"] * number, "enter")
            await until(pilot, lambda: isinstance(app.screen, ProfileFormScreen))
            form = app.screen
            filled[name] = [w.id for w in form.query(".advanced-field").results(Input) if w.value]
            form.query_one("#model", Input).value = "m"
            form.query_one("#make-default", Checkbox).value = name == "ollama"
            await _save(app, pilot, form)
        await _type(pilot, "hi")
        await _idle(app, pilot)

    profiles = tomllib.loads(config_file.read_text())["llm"]
    caps = {"num_ctx", "max_context_tokens", "max_output_tokens"}
    assert {name: (filled[name], caps & set(profiles[name])) for name in PRESETS} == {
        name: ([], set()) for name in PRESETS
    }
    loaded = [load_config_for_provider(name) for name in PRESETS]
    assert {(c.max_context_tokens, c.max_output_tokens) for c in loaded} == {(None, None)}
    assert (app.config.provider, [body.get("options") for body in server.chats]) == (
        "ollama", [None],
    )
