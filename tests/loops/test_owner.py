"""A conversation that reaches no limit only grows (Context 2, step 11, A1).

The loop runs over real tools in a real folder, the agent through its registry. Environment:
local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
from itertools import pairwise

import pytest

from ayder_cli.core.context import ProjectContext
from ayder_cli.tools.registry import create_default_registry
from tests.agents.test_integration import KEPT, READ, calls, result_of, role, session
from tests.conversations import history
from tests.loops.turn_fakes import RecordingCallbacks, ScriptedProvider, chunk, make_loop


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def test_four_turn_prefix(tmp_path):
    """Preservation: every request begins with the whole request before it, and its system prompt,
    tools and options are the same."""
    (tmp_path / "a.txt").write_text("the letter A")
    (tmp_path / "b.txt").write_text("the letter B")
    provider = ScriptedProvider(
        [chunk("Hello.")],
        [calls(("read_file", {"file_path": "a.txt"}), text="Reading.")],
        [chunk("It holds an A.")],
        [calls(("read_file", {"file_path": "b.txt"}), ("search_codebase", {"pattern": "letter"}))],
        [chunk("And a B.")],
        [chunk("Bye.")],
    )
    loop = make_loop(
        provider,
        registry=create_default_registry(ProjectContext(str(tmp_path))),
        messages=[{"role": "system", "content": "Be brief."}],
        max_output_tokens=900,
        stop_sequences=["END"],
    )

    async def four_turns() -> None:
        for text in ("Hi", "What is in a.txt?", "And in b.txt?", "Thanks"):
            loop.conversation.ask(text)
            await loop.run()

    asyncio.run(four_turns())

    assert provider.calls == 6
    for earlier, later in pairwise(provider.requests):
        assert later[: len(earlier)] == earlier
    results = [m["content"] for m in provider.requests[-1] if m["role"] == "tool"]
    assert len(results) == 3 and "the letter A" in results[0] and "the letter B" in results[1]
    assert provider.requests[0][0] == {"role": "system", "content": "Be brief."}
    assert provider.schemas[0] and all(tools == provider.schemas[0] for tools in provider.schemas)
    assert provider.options == [{"max_output_tokens": 900, "stop_sequences": ["END"]}] * 6


@pytest.mark.asyncio
async def test_reply_and_raw_agent_offset(tmp_path, monkeypatch):
    """Preservation: a reply is in the conversation when the first callback after it runs. What an
    agent answers is what it wrote in this run, not what it wrote in the one before."""
    seen: list[dict] = []
    callbacks = RecordingCallbacks(raises={"on_token_usage": lambda _: seen.append(history(loop)[-1])})
    loop = make_loop(ScriptedProvider([chunk("Recorded.")]), callbacks=callbacks)
    await loop.run()
    assert seen == [{"role": "assistant", "content": "Recorded."}]

    folder, registry, provider, request = session(
        tmp_path, monkeypatch,
        [chunk("the first answer")], [calls(READ)], [RuntimeError("gone")], [chunk("the third answer")],
    )
    role(folder, KEPT)
    results: list[dict] = []
    for number in (1, 2, 3):
        same = {"context_id": results[0]["context_id"]} if results else {}
        await request("call", name="a", task=f"task {number}", **same)
        results.append(await result_of(request, number))
        registry.clear_provider_blocks()  # as the user's next input does
    assert "the first answer" in results[0]["result"]
    assert "gone" in str(results[1]) and "the first answer" not in str(results[1])
    assert "the third answer" in results[2]["result"]
    assert "the first answer" in str(provider.requests[-1])
