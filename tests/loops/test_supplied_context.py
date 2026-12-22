"""``context(action="clear")``: the model hands in the summary itself (Context 2, step 11, A21).

It takes effect when every call of its batch has its result, in a one-shot run and in an agent run
as in the TUI. Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ayder_cli import cli_runner
from ayder_cli.agents import runner
from ayder_cli.loops import chat_loop
from ayder_cli.tools.builtins.context import RECOVERY_SLOT_NAME
from tests.agents.test_integration import KEPT, calls, result_of, role, session
from tests.cli_harness import make_cli_env
from tests.conversations import history
from tests.loops.turn_fakes import ScriptedProvider, chunk
from tests.test_cli_agent import turn


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


TASK = "Look at both files."


def _batch(keep: int):
    """The summary comes first, and the last sibling ends after it."""
    return calls(
        ("read_file", {"file_path": "a.txt"}),
        ("context", {"action": "clear", "content": "THE SUMMARY", "name": "memo", "keep_last_n": keep}),
        ("read_file", {"file_path": "b.txt"}),
    )


def _files(folder: Path) -> Path:
    (folder / "a.txt").write_text("the letter A")
    (folder / "b.txt").write_text("the letter B")
    return folder


def _one_shot(tmp_path, monkeypatch, script) -> tuple[Path, list[list[dict]]]:
    env, provider = make_cli_env(tmp_path), ScriptedProvider(*script)
    _files(env.work)
    assert turn(env, monkeypatch, provider, "-w", TASK) == 0
    return env.work, provider.requests


async def _kept_agent(tmp_path, monkeypatch, script) -> tuple[Path, list[list[dict]]]:
    """The second run of an agent that keeps its context."""
    agents, _, provider, request = session(
        tmp_path, monkeypatch, [chunk("An earlier answer.")], *script
    )
    role(agents, KEPT)
    folder = _files(agents.parent.parent)
    await request("call", name="a", task="An earlier task.")
    first = await result_of(request, 1)
    await request("call", name="a", task=TASK, context_id=first["context_id"])
    assert "Done." in (await result_of(request, 2))["result"]
    return folder, provider.requests[1:]


def _roles(messages: list[dict]) -> list[str]:
    return [message["role"] for message in messages]


@pytest.mark.parametrize("host", ["cli", "agent"])
@pytest.mark.parametrize("keep", [0, 1])
def test_supplied_clear_after_siblings(tmp_path, monkeypatch, host, keep):
    """Baseline regression: both hosts refuse it, for want of a running TUI."""
    loops: list = []

    class Loop(chat_loop.ChatLoop):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            loops.append(self)

    monkeypatch.setattr(cli_runner, "ChatLoop", Loop)
    monkeypatch.setattr(runner, "ChatLoop", Loop)
    script = [[_batch(keep)], [chunk("Done.")]]
    if host == "cli":
        folder, requests = _one_shot(tmp_path, monkeypatch, script)
    else:
        folder, requests = asyncio.run(_kept_agent(tmp_path, monkeypatch, script))

    batch, after = requests
    raw = history(loops[-1])
    [assistant] = [m for m in raw if m.get("tool_calls")]
    results = [m for m in raw if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [c["id"] for c in assistant["tool_calls"]]
    if keep == 0:
        # The summary and the request that is being worked on; nothing older.
        assert _roles(after) == ["system", "user"], after
        assert "THE SUMMARY" in after[1]["content"] and TASK in after[1]["content"]
        assert "the letter" not in str(after)
    elif host == "agent":
        assert "THE SUMMARY" in after[1]["content"] and TASK not in after[1]["content"], after
        assert "earlier" not in str(after)
        assert _roles(after) == ["system", "user", "user", "assistant", "tool", "tool", "tool"]
    else:
        # The only exchange there is stays.
        assert after[: len(batch)] == batch and _roles(after)[-3:] == ["tool"] * 3
        assert "THE SUMMARY" not in after[1]["content"]
    assert after[0] == batch[0]

    slots = {path.stem: json.loads(path.read_text()) for path in folder.glob(".ayder/context/*")}
    assert set(slots) == {"memo", RECOVERY_SLOT_NAME}
    assert slots["memo"]["content"] == "THE SUMMARY"
    saved = slots[RECOVERY_SLOT_NAME]["content"]
    assert "the letter A" in saved and "the letter B" in saved
