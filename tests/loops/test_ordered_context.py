"""A batch's results share what is left of the context, in the order of its calls (Context 2, step
12, A11).

Real tools run over a real folder. The server counts four characters a token and 500 tokens for each
reply, and names its window while the batch runs. Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from ayder_cli.agents.tool import AGENT_TOOL_DEFINITION
from ayder_cli.core.context import ProjectContext
from ayder_cli.core.context_manager import DEFAULT_TOOL_RESULT_MAX_CHARS, truncate_tool_result
from ayder_cli.core.skills import SkillScope
from ayder_cli.tools.definition import ToolDefinition
from ayder_cli.tools.registry import create_default_registry
from tests.agents.test_integration import calls
from tests.conversations import history
from tests.loops.turn_fakes import (
    PARK_TIMEOUT,
    CountingProvider,
    RecordingCallbacks,
    ScriptedProvider,
    chunk,
    make_loop,
    window_with,
)


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


class Folder:
    """A project whose tools run for real. A call for the file, skill or name ``held`` waits in its
    worker for ``release``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.registry = create_default_registry(ProjectContext(str(path)))
        self.registry.skill_scope = SkillScope(project_root=path)
        self.registry.add_pre_execute_callback(self._begin)
        self.ran: list[str] = []
        self.entered, self.release = threading.Event(), threading.Event()

    def _begin(self, name: str, args: dict) -> None:
        what = Path(args.get("file_path") or args.get("name") or name).name
        self.ran.append(what)
        if what == "held":
            self.entered.set()
            assert self.release.wait(PARK_TIMEOUT)

    def file(self, name: str, chars: int) -> tuple[str, dict]:
        """A call that reads a file, whose tool message takes ``chars`` of a request."""
        call = ("read_file", {"file_path": name})
        self._fill(self.path / name, "", chars, call)
        return call

    def skill(self, name: str, chars: int) -> tuple[str, dict]:
        """The same for a call that loads a skill."""
        call = ("skill", {"action": "load", "name": name})
        path = self.skill_file(name)
        path.parent.mkdir(parents=True)
        self._fill(path, "---\ndescription: Helps.\n---\n", chars, call)
        return call

    def skill_file(self, name: str) -> Path:
        return self.path / ".ayder/skills" / name / "SKILL.md"

    def _fill(self, path: Path, head: str, chars: int, call: tuple[str, dict]) -> None:
        tools = create_default_registry(ProjectContext(str(self.path)))
        tools.skill_scope = SkillScope(project_root=self.path)
        length = 1
        for _ in range(20):
            text = "x" * length
            lines = [text[i : i + 1000] for i in range(0, length, 1000)]
            path.write_text(head + "\n".join(lines))
            gap = chars - _taken(call[0], str(tools.execute(*call)))
            if not gap:
                return
            length += gap
        raise AssertionError(f"no text takes {chars} characters")


def _taken(name: str, content: str) -> int:
    message = {"role": "tool", "tool_call_id": "call_0", "name": name, "content": content}
    return len(json.dumps(message, ensure_ascii=False, separators=(",", ":")))


def _lookup(text: str, name: str = "lookup") -> tuple[ToolDefinition, object]:
    """A tool without a limit of its own, as an MCP server's are."""
    definition = ToolDefinition(
        name=name, description="Looks it up.", permission="r", parallel_safe=True,
        parameters={"type": "object", "properties": {"name": {"type": "string"}}},
    )
    return definition, lambda name=None: text


def _active(loop) -> list[str]:
    return [skill.name for skill in loop.conversation.snapshot.skills()]


async def _limits_known(loop) -> None:
    while loop.facts.snapshot.pending:
        await asyncio.sleep(0)


async def _reversed(loop, folder: Folder, count: int, window) -> None:
    """Run a turn whose first call ends after its siblings, and after the server named its
    window."""
    others = asyncio.Event()
    loop.cb.raises["on_tool_complete"] = lambda *_: (
        others.set() if len(loop.cb.of("on_tool_complete")) == count - 1 else None
    )
    loop.facts.start()
    turn = asyncio.create_task(loop.run())
    try:
        assert await asyncio.to_thread(folder.entered.wait, PARK_TIMEOUT)
        await asyncio.wait_for(others.wait(), PARK_TIMEOUT)
        loop.llm.serve(window())
        await _limits_known(loop)
    finally:
        folder.release.set()
    await turn
    await loop.facts.aclose()


@pytest.mark.parametrize("case", ["results", "loads", "checkpoint", "one", "spent", "none"])
def test_reverse_completion_and_late_limit(tmp_path, case):
    """Baseline regression: each result goes in whole, whatever is left. The first call ends last,
    and still has the first claim."""
    folder = Folder(tmp_path)
    space, checkpoint = 5492, 0
    if case == "loads":
        tools = [folder.skill("held", 16_000), folder.skill("other", 16_000)]
    elif case == "checkpoint":
        tools, checkpoint = [folder.skill("held", 16_000), folder.file("b.txt", 80 * 4)], 12_000
    elif case == "one":
        folder.registry.register_dynamic_tool(*_lookup("x" * 30_000))
        tools = [("lookup", {"name": "held"}), folder.file("b.txt", 400)]
    elif case == "none":
        space = -100
        folder.registry.register_dynamic_tool(*_lookup("x" * 70_000))
        tools = [folder.skill("held", 16_000), ("lookup", {})]
    elif case == "spent":
        space = 30
        tools = [folder.file("held", 4000), folder.file("b.txt", 4000), folder.file("c.txt", 200)]
    else:
        folder.registry.register_dynamic_tool(*_lookup("y" * 16_000))
        tools = [folder.file("held", 16_000), ("lookup", {}), folder.file("c.txt", 400)]
    provider = CountingProvider([calls(*tools)], [chunk("Done.")])
    loop = make_loop(provider, registry=folder.registry)
    if checkpoint:
        loop.conversation.close_request()
        loop.conversation.append({"role": "assistant", "content": "z" * 60_000})
        loop.context.compactor.supply("s" * checkpoint)
        loop.conversation.ask("go on")
        loop.cb.calls.clear()

    def window() -> int:
        return window_with(loop, space - checkpoint // 4)

    asyncio.run(_reversed(loop, folder, len(tools), window))

    results = [m for m in history(loop) if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [f"call_{i}" for i in range(len(tools))]
    said = [m["content"] for m in results]
    limit = f"{provider._served.window:,} tokens left in the context"
    if case == "loads":
        assert "### SKILL LOADED: held" in said[0]
        assert "'other' was not loaded" in said[1] and f"1,492 of {limit}" in said[1]
        assert _active(loop) == ["held"]
    elif case == "checkpoint":
        assert "'held' was not loaded" in said[0] and f"2,492 of {limit}" in said[0]
        assert _active(loop) == [] and "showing lines" in said[1]
    elif case == "one":
        assert "This call ran" in said[0]
        assert "30,000 characters, ~7,500 tokens" in said[0] and f"5,492 of {limit}" in said[0]
        assert "showing lines" in said[1]
    elif case == "none":
        # Nothing to share: the old rule for a long text holds, and the skill is still refused.
        assert "'held' was not loaded" in said[0] and _active(loop) == []
        assert said[1] == truncate_tool_result("x" * 70_000)
    elif case == "spent":
        assert f"30 of {limit}" in said[0] and f"0 of {limit}" in said[2]
        assert all("This call ran" in text for text in said)
    else:
        assert len(said[0]) > 15_000 and "showing lines" in said[2]
        assert "This call ran" in said[1] and f"1,492 of {limit}" in said[1]

    # Each ran once and was shown once, as it ended; what was withheld is told afterwards.
    assert len(folder.ran) == len(tools)
    completes = [key for _, (key, _) in loop.cb.of("on_tool_complete")]
    assert completes[-1] == "call_0" and len(completes) == len(set(completes)) == len(tools)
    withheld = [text for text in said if "tokens left in the context" in text]
    told = loop.cb.system[: len(withheld)]
    assert len(told) == len(withheld)
    assert all(line.endswith(text) for line, text in zip(told, withheld))
    assert "tokens left in the context" not in str(loop.cb.system[len(withheld) :])
    assert "tokens left in the context" not in str(loop.cb.of("on_tool_complete"))


def test_cancelled_results_remain_paired(tmp_path):
    """Baseline regression: the texts go in whole. With one token left each call still has one
    answer, and none says that a call ran which did not."""
    folder = Folder(tmp_path)
    done, held = folder.file("a.txt", 2000), folder.file("held", 2000)
    write = ("bash", {"command": "echo text > new.txt"})
    provider = CountingProvider([calls(("read_file", {}), write, done, held, write)])
    loop = make_loop(
        provider, registry=folder.registry, permissions={"r"},
        callbacks=RecordingCallbacks(confirm="deny"),
    )

    async def cancelled() -> None:
        read = asyncio.Event()
        loop.cb.raises["on_tool_complete"] = lambda key, _: read.set() if key == "call_2" else None
        loop.facts.start()
        turn = asyncio.create_task(loop.run())
        try:
            assert await asyncio.to_thread(folder.entered.wait, PARK_TIMEOUT)
            await asyncio.wait_for(read.wait(), PARK_TIMEOUT)
            provider.serve(window_with(loop, 1))
            await _limits_known(loop)
            loop.cb.cancelled = True
            turn.cancel()
            await asyncio.wait([turn])
            settled = history(loop), loop.cb.of("on_tool_complete")
        finally:
            folder.release.set()
        await asyncio.wait(asyncio.all_tasks() - {asyncio.current_task()})  # the late worker
        assert (history(loop), loop.cb.of("on_tool_complete")) == settled
        await loop.facts.aclose()

    asyncio.run(cancelled())
    said = [m["content"] for m in history(loop) if m["role"] == "tool"]
    for text, truth in zip(said, (
        "did not run: its arguments were not valid",
        "did not run: the user denied it",
        "This call ran",
        "was interrupted while it ran",
        "did not run: it was skipped",
    ), strict=True):
        assert truth in text and "tokens left in the context" in text
    assert loop.outcome.status == "cancelled" and sorted(folder.ran) == ["a.txt", "held"]
    ends = loop.cb.completes_by_key()
    assert {key: len(shown) for key, shown in ends.items()} == {f"call_{i}": 1 for i in range(5)}


@pytest.mark.parametrize("fake", [ScriptedProvider, CountingProvider], ids=["no-count", "no-limit"])
def test_cold_exemptions(tmp_path, fake):
    """Preservation: without all the figures a long result is cut to the old size, but for the
    tools that bound their own."""
    folder, long = Folder(tmp_path), "x" * 70_000
    folder.registry.register_dynamic_tool(*_lookup(long))
    folder.registry.register_dynamic_tool(AGENT_TOOL_DEFINITION, lambda **_: long)
    load = folder.skill("alpha", 400)
    folder.skill_file("alpha").write_text("x" * 65_500)  # with its frame it is over that size
    script = calls(
        ("lookup", {}),
        folder.file("a.txt", 66_000),
        load,
        ("bash", {"command": "printf '%070000d' 0", "max_result_chars": 100_000}),
        ("agent", {"action": "list"}),
    )
    loop = make_loop(fake([script], [chunk("Done.")]), registry=folder.registry)
    asyncio.run(loop.run())

    said = [m["content"] for m in loop.llm.requests[1] if m["role"] == "tool"]
    assert said[0] == truncate_tool_result(long) != long
    assert _taken("read_file", said[1]) == 66_000 and "x" * 65_500 in said[2]
    assert min(map(len, said[1:3])) > DEFAULT_TOOL_RESULT_MAX_CHARS
    assert "0" * 70_000 in said[3] and said[4] == long
    assert _active(loop) == ["alpha"]
