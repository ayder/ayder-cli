"""The two caps a user may set, from the files to the runtime (Context 2, step 8, R8).

``max_context_tokens`` belongs to a profile or an agent. ``max_output_tokens`` does too, with
``[app]`` as its fallback. Neither has a value until a user writes one, and ``num_ctx`` is no
longer read.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import tomllib
from unittest.mock import MagicMock

import pytest
import tomlkit

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.importer import import_agents
from ayder_cli.agents.runner import AgentRunner
from ayder_cli.application.runtime_factory import create_agent_runtime
from ayder_cli.cli_runner import run_command
from ayder_cli.core import config as config_module
from ayder_cli.core.config import Config, load_config, load_config_for_provider
from ayder_cli.core.config_editor import validate
from tests.agents.test_catalog import setup_project
from tests.providers.ollama_http import OllamaServer, event, stream

CAPS = ("max_context_tokens", "max_output_tokens")


def _caps(config: Config) -> tuple:
    return tuple(getattr(config, name, "no such setting") for name in CAPS)


def _keys(table: dict) -> set[str]:
    """Every key of a TOML document, at any depth."""
    nested = [_keys(value) for value in table.values() if isinstance(value, dict)]
    return set(table).union(*nested)


_V2 = """config_version = "2.0"
[app]
provider = "local"
{app}
[llm.local]
driver = "openai"
model = "m"
api_key = "k"
{own}
{rest}
"""


def test_profile_caps_and_legacy_files(tmp_path, monkeypatch):
    """Baseline regression: a config without a cap has 32768 for the reply, and the context cap
    is no setting of a profile."""
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)

    def loaded(text: str | None = None) -> tuple:
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text)
        return _caps(load_config())

    def profile(own: str = "", *, app: str = "", rest: str = "") -> tuple:
        return loaded(_V2.format(app=app, own=own, rest=rest))

    unversioned = '[openai]\nmodel = "m"\nnum_ctx = 12345\n'
    written = {}
    for name, text in {"fresh": None, "migrated": unversioned}.items():
        written[name] = (loaded(text), _keys(tomllib.loads(path.read_text())) & {*CAPS, "num_ctx"})
    assert written == {"fresh": ((None, None), set()), "migrated": ((None, None), set())}

    context, output = "max_context_tokens = 8192\n", "max_output_tokens = 1024\n"
    old = "num_ctx = 65536\n"
    parent = "max_output_tokens = 2048"
    assert {
        "migrated with its caps": loaded(unversioned + context + output),
        "old keys alone": profile(
            old, app="num_ctx = 1000\nmax_context_tokens = 2000",
            rest="[context_manager]\nmax_context_tokens = 3000\nreserve_ratio = 0.3",
        ),
        "caps beside an old key": profile(old + context + output),
        "both, over the app's": profile(context + output, app=parent),
        "reply cap cleared, over the app's": profile(context, app=parent),
        "reply cap cleared": profile(context),
        "context cap cleared": profile(output),
        "both cleared": profile(),
    } == {
        "migrated with its caps": (8192, 1024),
        "old keys alone": (None, None),
        "caps beside an old key": (8192, 1024),
        "both, over the app's": (8192, 1024),
        "reply cap cleared, over the app's": (8192, 2048),
        "reply cap cleared": (8192, None),
        "context cap cleared": (None, 1024),
        "both cleared": (None, None),
    }
    for name in CAPS:
        for bad in (0, -1):
            with pytest.raises(ValueError, match=f"{name} must be positive"):
                Config(llm={"openai": {name: bad}})


@pytest.mark.parametrize("app, rest", [
    ("", "[context_manager]\nreserve_ratio = 0"),
    ("max_history_messages = -5", ""),
], ids=["table", "history"])
def test_a_retired_setting_cannot_be_wrong(tmp_path, monkeypatch, app, rest):
    """Baseline regression: one bad value of the old context managers costs the user the whole
    file, and the wizard refuses to save it. A cap in use is still checked."""
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config_module, "CONFIG_PATH", path)
    path.write_text(_V2.format(app=app, own="max_output_tokens = 1001", rest=rest))

    active = load_config()
    assert (active.provider, active.model, *_caps(active)) == ("local", "m", None, 1001)
    edited = tomlkit.parse(path.read_text())
    assert load_config_for_provider("local") == validate(edited, active="local") == active

    path.write_text(path.read_text().replace("= 1001", "= 0"))
    with pytest.raises(ValueError, match="max_output_tokens must be positive"):
        load_config_for_provider("local")


_PROFILE = '[llm.capped]\ndriver = "openai"\nmodel = "C"\napi_key = "k"\n'
_BOTH = "max_context_tokens = 4096\nmax_output_tokens = 512\n"


def test_agent_cap_round_trip(tmp_path, monkeypatch, install_global_plugins):
    """Baseline regression: an agent file cannot cap the context, and keeps ``num_ctx``.

    Each definition goes from a real file, or the config's old table, into the agent's runtime."""
    install_global_plugins()
    ctx = setup_project(tmp_path, monkeypatch)
    with config_module.CONFIG_PATH.open("a") as file:
        file.write(_PROFILE + "max_context_tokens = 8192\nmax_output_tokens = 1024\n")
        file.write(f'[agents.old]\nprovider = "capped"\nnum_ctx = 65536\n{_BOTH}')
        file.write('[agents.typo]\nmax_contxt_tokens = 1\n')
    catalog = AgentCatalog(ctx)
    folder = ctx.harness_dir("agents")
    folder.mkdir(parents=True)

    def runtime_caps(name: str) -> tuple | str:
        snapshot = catalog.scan()
        if name not in snapshot.definitions:
            return snapshot.problems.get(name, "no such agent")
        runtime = create_agent_runtime(
            agent_config=snapshot.definitions[name], parent_config=load_config(),
            project_ctx=ctx, process_manager=MagicMock(), permissions={"r"},
        )
        return _caps(runtime.config)

    def role(header: str) -> tuple | str:
        (folder / "a.md").write_text(f"---\n{header}\n---\nReview.")
        return runtime_caps("a")

    assert import_agents(catalog, ["old", "typo"], False, project=True) == 1
    pinned = 'provider = "capped"\n'
    assert {
        "imported": runtime_caps("old"),
        "imported without the typo": (folder / "typo.md").exists(),
        "both": role(pinned + _BOTH + "num_ctx = 65536"),
        "as text": role(pinned + 'max_context_tokens = "4096"\nmax_output_tokens = "512"'),
        "context cap deleted": role(pinned + "max_output_tokens = 512"),
        "reply cap deleted": role(pinned + "max_context_tokens = 4096"),
        "both deleted": role(pinned + "num_ctx = 65536"),
        "of an open profile": role(_BOTH),
        "none anywhere": role('description = "x"'),
        "a typo": role("max_contxt_tokens = 1"),
    } == {
        "imported": (4096, 512),
        "imported without the typo": False,
        "both": (4096, 512),
        "as text": (4096, 512),
        "context cap deleted": (8192, 512),
        "reply cap deleted": (4096, 1024),
        "both deleted": (8192, 1024),
        "of an open profile": (4096, 512),
        "none anywhere": (None, None),
        "a typo": "a.md: unknown header key max_contxt_tokens",
    }
    assert "num_ctx" not in (folder / "old.md").read_text()
    for name in CAPS:
        assert name in role(f"{name} = 0"), "a cap of zero is accepted"


_OLLAMA = """config_version = "2.0"
[app]
provider = "local"
[llm.local]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
num_ctx = 65536
max_context_tokens = 8192
max_output_tokens = 1024
stop_sequences = ["END"]
"""


def test_runs_send_the_profiles_caps(tmp_path, monkeypatch, install_global_plugins):
    """Baseline regression: a one-shot run and an agent's run tell the server nothing of them. An
    agent sends its own cap and what is left of its profile's."""
    install_global_plugins()
    ctx = setup_project(tmp_path, monkeypatch)
    config_module.CONFIG_PATH.write_text(_OLLAMA)
    server = OllamaServer(
        stream(event("ok", done=True, done_reason="stop")), ps={"models": []}
    ).patch(monkeypatch)

    assert run_command("hi", permissions={"r"}) == 0
    role = AgentDefinition(name="a", max_output_tokens=512)
    run = AgentRunner(role, load_config(), ctx, MagicMock(), {"r"})
    assert asyncio.run(run.run("hi")).status == "done"

    assert [body.get("options") for body in server.chats] == [
        {"num_ctx": 8192, "num_predict": 1024, "stop": ["END"]},
        {"num_ctx": 8192, "num_predict": 512, "stop": ["END"]},
    ]
