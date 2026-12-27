"""Acceptance of the context manager (Context 2, steps 1 and 19).

``ayder_cli/context/`` imports the standard library and itself, nothing from the rest of ayder:
the application hands it everything else. From the files a user writes to the server, only what
the server reports and the user's own two caps bound a conversation.

Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import ast
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ayder_cli import cli_runner
from ayder_cli.agents import runner as agent_runner
from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.application.runtime_factory import create_runtime
from ayder_cli.context import facts
from ayder_cli.context.conversation import Conversation
from ayder_cli.core import config as config_module
from ayder_cli.core.config import load_config
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig
from tests.agents.test_catalog import setup_project
from tests.context.kit import answered, ask
from tests.conversations import history
from tests.loops.turn_fakes import RecordingCallbacks
from tests.providers.ollama_http import OllamaServer, call, event, show, stream

CONTEXT = Path(facts.__file__).resolve().parent
PACKAGE = "ayder_cli.context"

_IMPORT_ALL = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
for name in sys.argv[2:]:
    importlib.import_module(name)
"""
_LOADED = """
print(json.dumps({"said": said, "loaded": {
    name: getattr(module, "__file__", None) or "" for name, module in sys.modules.items()}}))
"""
# An application of its own: it renders the messages, writes the summary and hears what came of it.
_FOLD = """
import asyncio
from ayder_cli.context.budget import Budget
from ayder_cli.context.compaction import Compactor, Summary
from ayder_cli.context.conversation import Conversation, SkillText
from ayder_cli.context.facts import Limits, Usage

skill = "# tables\\nLine the columns up."
talk = Conversation("Be brief.", ("local", "m"))
talk.note(skill, load=SkillText("tables", 0, len(skill)))
talk.ask("Which file is the longest?")
talk.accept_request()
call = {"id": "1", "type": "function", "function": {"name": "sizes", "arguments": "{}"}}
talk.append({"role": "assistant", "content": "", "tool_calls": [call]})
talk.append({"role": "tool", "tool_call_id": "1", "name": "sizes", "content": "a.py 1\\n" * 1600})

def render(view):
    return len(json.dumps(view))

asked, heard = [], []

async def summarize(view):
    asked.append(view)
    return Summary("They listed the sizes.", Usage(render(view) // 4, 9, None, None, None))

view = talk.snapshot.view()
talk.measure(Usage(render(view) // 4, 900, None, None, None), render(view), talk.revision)
talk.learn(Limits(4096, None, None, {"window": "the server"}))
done = asyncio.run(Compactor(Budget(talk, render), summarize, emit=heard.append).automatic())
said = {"before": view, "asked": asked, "after": talk.snapshot.view(), "kept": len(talk.snapshot),
        "status": done.status.value, "heard": [one.line for one in heard], "line": done.line}
"""


def _name_of(path: Path) -> str:
    """The dotted name of a file below the package folder."""
    parts = path.relative_to(CONTEXT).with_suffix("").parts
    return ".".join([PACKAGE, *(part for part in parts if part != "__init__")])


def _imports(path: Path) -> set[str]:
    """Every module ``path`` imports by name: relative, nested and type-only imports too."""
    package = _name_of(path) if path.name == "__init__.py" else _name_of(path).rpartition(".")[0]
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")[: len(package.split(".")) - node.level + 1]
            names.add(".".join([*(base if node.level else ()), *filter(None, [node.module])]))
    return names


def _alone(tmp_path: Path, script: str) -> dict:
    """What ``script`` says in an interpreter that has nothing else of ayder than the package,
    which it loads whole."""
    alone = tmp_path / "alone" / "ayder_cli"
    shutil.copytree(CONTEXT, alone / "context", ignore=shutil.ignore_patterns("__pycache__"))
    (alone / "__init__.py").write_text("", encoding="utf-8")
    modules = [_name_of(path) for path in sorted(CONTEXT.rglob("*.py"))]

    # -I ignores the environment and the working directory, -S leaves site-packages out, where
    # ayder is installed.
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _IMPORT_ALL + script + _LOADED,
         str(alone.parent), *modules],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    answer = json.loads(run.stdout)
    loaded = {
        name: Path(file)
        for name, file in answer["loaded"].items()
        if name.split(".")[0] == "ayder_cli"
    }
    assert set(loaded) == {"ayder_cli", *modules}
    assert all(file.is_relative_to(alone) for file in loaded.values()), loaded
    return answer["said"]


def test_context_imports_in_isolation(tmp_path):
    """Preservation: every module of the package loads in an interpreter that has nothing else of
    ayder, and names no import outside the standard library and the package."""
    outward = {
        (path.name, name)
        for path in sorted(CONTEXT.rglob("*.py"))
        for name in _imports(path)
        if name != PACKAGE
        and not name.startswith(f"{PACKAGE}.")
        and name.split(".")[0] not in sys.stdlib_module_names
    }
    assert not outward
    _alone(tmp_path, "said = None")


def test_isolated_fold_end_to_end(tmp_path):
    """Preservation (A44): the package folds a conversation with what it is handed, and nothing
    of ayder is imported on the way."""
    said = _alone(tmp_path, _FOLD)

    before, [asked], after = said["before"], said["asked"], said["after"]
    assert asked[:-1] == before and asked[-1]["role"] == "user"
    system, checkpoint = after
    assert system == before[0] and checkpoint["role"] == "user"
    for text in ("They listed the sizes.", before[1]["content"], "Which file is the longest?"):
        assert checkpoint["content"].count(text) == 1
    assert said["kept"] == len(before) - 1  # every message is still there, the system apart
    assert said["status"] == "done" and said["heard"] == [said["line"]]
    assert said["line"].startswith("Context compacted: ")


# ---- from the files to the server --------------------------------------------------------------

_CONFIG = """config_version = "2.0"
[app]
provider = "local"
{app}
[llm.local]
driver = "ollama"
base_url = "http://ollama.test"
model = "m"
{own}
"""
_OLD = """num_ctx = 65536
[context_manager]
enable_compression = true
max_context_tokens = 65536
reserve_ratio = 0.3
compaction_threshold = 0.7
"""


def _loads(window: int) -> dict:
    """The server says that it loaded the model with this window."""
    return {"models": [{"name": "m:latest", "model": "m:latest", "context_length": window}]}


def _done(content: str = "ok", **more) -> dict:
    return event(content, done=True, done_reason="stop", **more)


def _not_loaded() -> OllamaServer:
    """The model is not loaded, and the server would load it with far less than its maximum."""
    def reply(body: dict):
        return stream(_done(prompt_eval_count=len(json.dumps(body)) // 4, eval_count=3))

    return OllamaServer(
        reply, ps={"models": []}, show={**show("qwen3", 262144), "serving_context_length": 8192}
    )


@pytest.mark.parametrize("server_says", ["everything", "nothing"])
def test_legacy_limits_cannot_shorten_history(
    tmp_path, monkeypatch, install_global_plugins, server_says
):
    """Preservation (A44, A45): a file with every limit of the old managers loads, and none of
    them counts. The server is sent each message, on a window of its own that they fit in, and
    also a much longer conversation where it neither counts nor names a window."""
    install_global_plugins()
    setup_project(tmp_path, monkeypatch)
    config_module.CONFIG_PATH.write_text(
        _CONFIG.format(app="max_history_messages = 40", own=_OLD)
    )
    known = server_says == "everything"

    def reply(body: dict):
        size = len(json.dumps(body)) // 4
        return stream(_done(**({"prompt_eval_count": size, "eval_count": 3} if known else {})))

    server = OllamaServer(
        reply, ps=_loads(1_048_576) if known else {"models": []}, show={}
    ).patch(monkeypatch)
    rt = create_runtime()
    for number in range(30 if known else 150):  # 60,000 tokens and more, and 300,000
        ask(rt.conversation, f"Question {number}. " + "x" * 4000)
        answered(rt.conversation, f"Answer {number}. " + "y" * 4000)
    caps = {name: getattr(rt.config, name) for name in ("max_context_tokens", "max_output_tokens")}
    loop = ChatLoop(
        llm=rt.llm_provider, registry=rt.tool_registry, conversation=rt.conversation,
        config=ChatLoopConfig(model=rt.config.model, provider=rt.config.provider, **caps),
        callbacks=RecordingCallbacks(),
    )
    readings = []

    async def turns() -> None:
        async with loop.session_facts(rt.config):
            for text in ("And now?", "And then?"):  # the first has a size only when it is answered
                loop.conversation.ask(text)
                await loop.run()
                readings.append(loop.context.reading())

    asyncio.run(turns())

    raw = history(loop)
    assert [message["content"] for message in raw[-4:]] == ["And now?", "ok", "And then?", "ok"]
    assert [[m["content"] for m in body["messages"]] for body in server.chats] == [
        [m["content"] for m in raw[:end]] for end in (-3, -1)
    ]
    assert [body.get("options") for body in server.chats] == [None, None]
    last = readings[-1]
    assert (last.limits.window, last.limits.source.get("window"), last.room, last.compactions) == (
        (1_048_576, "loaded by the server", 3, 0) if known else (None, None, None, 0)
    )
    assert loop.cb.system == [] and loop.outcome.status == "completed"


@pytest.mark.parametrize("app_cap", [None, 2048], ids=["alone", "over-the-app's"])
@pytest.mark.parametrize("owner", ["profile", "agent"])
def test_both_bounds_from_file_and_agent(
    tmp_path, monkeypatch, install_global_plugins, owner, app_cap
):
    """Preservation (A29, A33, A34): each cap goes from the file it is written in to the server and
    into the line the conversation is held to, and is gone from both once it is taken out of the
    file. A reply cap of ``[app]`` stands in where there is no other."""
    install_global_plugins()
    ctx = setup_project(tmp_path, monkeypatch)
    folder = ctx.harness_dir("agents")
    folder.mkdir(parents=True)
    Path("a.txt").write_text("one\n")  # in the project folder
    loops: list[ChatLoop] = []

    class Noted(ChatLoop):
        def __init__(self, **parts) -> None:
            super().__init__(**parts)
            loops.append(self)

    for module in (cli_runner, agent_runner):
        monkeypatch.setattr(module, "ChatLoop", Noted)

    def run(own: str) -> tuple:
        """One run with these lines in the owner's file: what the server was told, and the line
        by the time of the second request, when the first is counted and the window known."""
        lines: list[tuple] = []

        def second(body: dict):
            now = loops[-1].context.reading()
            lines.append((now.limits.window, now.limits.source["window"], now.room, now.room_source))
            return stream(_done("Done."))

        count = {"prompt_eval_count": 900, "eval_count": 7}
        server = OllamaServer(
            stream(event(calls=[call("read_file", {"file_path": "a.txt"})]), _done("", **count)),
            second, ps=_loads(65_536),
        )
        app = "" if app_cap is None else f"max_output_tokens = {app_cap}"
        config_module.CONFIG_PATH.write_text(
            _CONFIG.format(app=app, own=own if owner == "profile" else "")
        )
        with pytest.MonkeyPatch.context() as patched:
            server.patch(patched)
            if owner == "profile":
                assert cli_runner.run_command("hi", permissions={"r"}) == 0
            else:
                (folder / "a.md").write_text(f"---\ndescription = \"x\"\n{own}\n---\nReview.")
                role = AgentCatalog(ctx).scan().definitions["a"]
                agent = agent_runner.AgentRunner(role, load_config(), ctx, MagicMock(), {"r"})
                assert asyncio.run(agent.run("hi")).status == "done"
        first, again = (body.get("options") for body in server.chats)
        assert first == again
        return first, *lines

    context, reply = "max_context_tokens = 8192\n", "max_output_tokens = 1024\n"
    window, capped = (65_536, "loaded by the server"), (8192, "max_context_tokens")
    own_room = (1024, "max_output_tokens")
    if app_cap is None:
        inherited, room = {}, (7, "longest reply since the last compaction")
    else:
        inherited, room = {"num_predict": app_cap}, (app_cap, "max_output_tokens")
    nothing = (inherited or None, (*window, *room))
    assert [run(own) for own in ("", context + reply, context, reply, "")] == [
        nothing,
        ({"num_ctx": 8192, "num_predict": 1024}, (*capped, *own_room)),
        ({"num_ctx": 8192, **inherited}, (*capped, *room)),
        ({"num_predict": 1024}, (*window, *own_room)),
        nothing,
    ]


def test_restored_ollama_conversation_compacts_before_chat(
    tmp_path, monkeypatch, install_global_plugins
):
    """Baseline regression: a conversation that comes back is measured against the maximum of a
    model that is not loaded, and is sent whole to a server that will load far less."""
    install_global_plugins()
    setup_project(tmp_path, monkeypatch)
    config_module.CONFIG_PATH.write_text(_CONFIG.format(app="", own=""))
    server = _not_loaded().patch(monkeypatch)
    rt = create_runtime()
    talk = rt.conversation
    for number in range(10):
        ask(talk, f"Question {number}. " + "x" * 4000)
        answered(talk, f"Answer {number}. " + "y" * 4000)
    assert talk.measure(facts.Usage(20_000, 5, None, None, None), 80_000, talk.revision)
    loop = ChatLoop(
        llm=rt.llm_provider, registry=rt.tool_registry,
        conversation=Conversation.restore(json.loads(json.dumps(talk.capture()))),
        config=ChatLoopConfig(model=rt.config.model, provider=rt.config.provider),
        callbacks=RecordingCallbacks(),
    )

    async def turn() -> facts.Limits:
        async with loop.session_facts(rt.config):
            await loop.facts.wait(loop.facts.snapshot.epoch)
            loop.conversation.ask("And now?")
            known = loop.context.reading().limits
            assert server.chats == []
            await loop.run()
            return known

    known = asyncio.run(turn())

    first = server.chats[0]["messages"][-1]["content"]
    assert (known.window, known.source["window"], first[:21]) == (
        8192, "to be loaded by the server", "A summary is about to",
    )
    assert loop.outcome.status == "completed"


def test_agent_ollama_lookup_uses_chat_cap(tmp_path, monkeypatch, install_global_plugins):
    """Baseline regression: the lookup does not say which context the agent's requests will ask
    for. The cap in the agent's file goes before the profile's, in both."""
    install_global_plugins()
    ctx = setup_project(tmp_path, monkeypatch)
    folder = ctx.harness_dir("agents")
    folder.mkdir(parents=True)
    (folder / "a.md").write_text(
        '---\ndescription = "x"\nmax_context_tokens = 16384\n---\nReview.'
    )
    config_module.CONFIG_PATH.write_text(_CONFIG.format(app="", own="max_context_tokens = 32768"))
    server = _not_loaded().patch(monkeypatch)
    role = AgentCatalog(ctx).scan().definitions["a"]
    agent = agent_runner.AgentRunner(role, load_config(), ctx, MagicMock(), {"r"})
    rt, loop = agent._prepared(RecordingCallbacks())

    async def turn() -> list[dict]:
        async with loop.session_facts(rt.config):
            await loop.facts.wait(loop.facts.snapshot.epoch)
            # Later the model's driver is chosen by another ``/api/show``, which has no options.
            asked = [json.loads(r.content) for r in server.requests if r.url.path == "/api/show"]
            loop.conversation.ask("hi")
            await loop.run()
            return asked

    asked = asyncio.run(turn())

    assert [body["options"] for body in server.chats] == [{"num_ctx": 16384}]
    assert asked == [{"model": "m", "options": {"num_ctx": 16384}}]
