"""The main model compacts a kept agent context (Context 2, step 17, A42, A43, R4, R5, R9, R10).

The call goes through the main session's own tool loop: its scripted model asks for
``agent(action="compact")`` and gets the answer as the tool's result. Each profile has a server of
its own, which counts four characters a token and 500 for each reply, see ``LimitedProvider``.
Environment: local-faked servers, real folders, role files and git repositories. Layer: unit.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ayder_cli.agents.catalog import AgentCatalog
from ayder_cli.agents.contexts import load_contexts
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.agents.registry import AgentRegistry
from ayder_cli.agents.tool import create_agent_handler, register_agent_tool
from ayder_cli.core.config import load_config
from ayder_cli.core.result import ToolError
from ayder_cli.core.session import load_session, persist_and_announce
from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.base import rendered_chars
from ayder_cli.providers.retry import RetryConfig, RetryingProvider
from ayder_cli.tools.registry import create_default_registry
from tests.agents.test_integration import (
    KEPT,
    HoldCancellation,
    assert_switch,
    calls,
    collect,
    destroy,
    held_tool,
    kept_call,
    repaired_agent_call,
    result_of,
    role,
    session,
)
from tests.agents.test_worktree_isolation import _git, _init_repo, needs_git
from tests.conversations import conversation
from tests.loops.turn_fakes import (
    PARK_TIMEOUT,
    LimitedProvider,
    Pool,
    ScriptedProvider,
    Stall,
    chunk,
    make_loop,
    tool_messages,
)


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


LONG = ("look around " * 500).strip()  # longer than the summary that takes its place


def staffed(tmp_path, monkeypatch, local, remote=None, slots=2):
    """Roles ``a`` on the profile ``local`` and ``b`` on ``remote``, each with its server."""
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("unused")], slots=slots)
    servers = {"local": local, "remote": remote or local}
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: servers[cfg.provider])
    role(folder, KEPT)
    role(folder, 'provider="remote"', name="b")
    return folder, registry, request


def main_loop(registry, **args):
    """A turn of the main session whose model asks for one compaction."""
    tools = create_default_registry(registry.catalog.ctx)
    register_agent_tool(tools, registry)
    asks = calls(("agent", {"action": "compact", **args}))
    return make_loop(
        ScriptedProvider([asks], [chunk("ok")]), registry=tools, tool_tags=frozenset({"agents"})
    )


def told(loop):
    """What the main model was told: the contexts and the failures, or a plain refusal."""
    [result] = tool_messages(loop)
    text = result["content"]
    return json.loads(text) if text.startswith("{") else {"refused": text}


async def compact(registry, name="a", key=None):
    loop = main_loop(registry, name=name, **({"context_id": key} if key else {}))
    await loop.run()
    return told(loop)


async def sizes(request):
    """The size of each kept context in every row that lists it."""
    rows = (await request())["agents"]
    return {
        (row["name"], entry["id"]): entry.get("tokens")
        for row in rows for entry in row["contexts"]
    }


def snapshot(registry, key):
    return registry._contexts[key].history.conversation.snapshot


async def until_set(event, *work):
    """Return once ``event`` is set. It never will be if ``work`` ends without it."""
    waiting = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait(
            {waiting, *work}, timeout=PARK_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        assert waiting.done(), "the compaction never got there"
    finally:
        waiting.cancel()


DONE = r"Context compacted: (\S+) → (\S+) tokens\."


@pytest.mark.asyncio
async def test_named_agent_compacts_and_lists(tmp_path, monkeypatch):
    """Baseline regression (A42): the tool knows no such action. Now the agent's own model writes
    one summary of what the agent's next run would start from, and the answer and the list name the
    sizes. The next run starts from the summary, without the task that is done. No run is started."""
    local = LimitedProvider(
        [chunk("the older answer")], [chunk("the answer")], [chunk("more")], counts_from=1
    )
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    uncounted = await kept_call(request, LONG)
    await collect(request, 1, "the older answer")
    key = await kept_call(request, LONG + "x" * 4 * (28_000 - local.sizes[0]))
    await collect(request, 2, "the answer")
    before, generation = await sizes(request), registry.current_generation

    reply = await compact(registry, key=key)
    assert list(reply.get("contexts", ())) == [key], reply
    assert before == {("a", uncounted): "—", ("a", key): "28,000"}
    was, now = re.fullmatch(DONE, reply["contexts"][key]).groups()
    assert was.startswith("~28,0") and int(now[1:].replace(",", "")) < local.sizes[0]
    assert await sizes(request) == {("a", uncounted): "—", ("a", key): now}

    assert local.kinds == ["request", "request", "summary"]
    run, summary = local.requests[1:]
    assert summary[:-1] == [*run, {"role": "assistant", "content": "the answer"}]
    for sent in (local.schemas, local.options, local.models):
        assert sent[2] == sent[1]
    assert len(registry.snapshot()) == 2 and registry.current_generation == generation
    assert (await request())["agents"][0]["running_count"] == 0

    await kept_call(request, "go on", key=key)
    await collect(request, 3, "more")
    system, folded, asked = local.requests[-1]
    assert (system, asked) == (run[0], {"role": "user", "content": "go on"})
    assert "They read the files." in folded["content"] and "look around" not in folded["content"]

    reply = await compact(registry)
    assert set(reply["contexts"]) == {uncounted, key} and local.kinds[4:] == ["summary"] * 2
    assert all(re.fullmatch(DONE, line) for line in reply["contexts"].values())
    reply = await compact(registry)
    assert set(reply["contexts"].values()) == {"There is nothing to compact."}
    assert len(local.kinds) == 6


@pytest.mark.asyncio
async def test_a_co_owner_with_another_model(tmp_path, monkeypatch):
    """Baseline regression (R10): the agent that is named does it, with its own model, prompt and
    tools, whoever wrote last. What went by the other model starts anew, and both owners are shown
    one size."""
    local = LimitedProvider([chunk("By a.")], [chunk("By a again.")])
    remote = LimitedProvider([chunk("By b.")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local, remote)
    role(folder, 'provider="remote"\ntools=["read_file"]', name="b")
    key = await kept_call(request, LONG)
    await collect(request, 1, "By a.")
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 2, "By b.")
    await kept_call(request, "again " + "x" * 40_000, key=key)
    await collect(request, 3, "By a again.")
    before = await sizes(request)

    reply = await compact(registry, "b", key)
    assert list(reply.get("contexts", ())) == [key], reply
    assert before == dict.fromkeys([("a", key), ("b", key)], f"{local.sizes[-1]:,}")
    assert (len(local.kinds), remote.kinds) == (2, ["request", "summary"])
    assert remote.models == ["R", "R"] and remote.schemas[1] == remote.schemas[0]
    assert remote.requests[1][0] == remote.requests[0][0] != local.requests[-1][0]
    now = snapshot(registry, key)
    assert (now.target, now.measured.target) == (("remote", "R"), ("remote", "R"))
    assert now.progress.largest_reply == 0
    size = re.fullmatch(DONE, reply["contexts"][key])[2]
    assert await sizes(request) == dict.fromkeys(before, size)

    await kept_call(request, "go on", name="b", key=key)
    await collect(request, 4, "By b.")
    system, folded, asked = remote.requests[-1]
    assert system == remote.requests[0][0] and "They read the files." in folded["content"]
    assert_switch(asked["content"], "go on", "a", "b")  # a wrote last, as before


@pytest.mark.asyncio
async def test_a_unit_that_never_fits_gets_a_note(tmp_path, monkeypatch):
    """Baseline regression (R4): the server came back with less room than one of the messages
    needs. A note stands for it, which the model gets with the rest to summarize, and the next run
    is answered. The agent's limit of model calls is one of its runs, not of this."""
    read = ("read_file", {"file_path": "big.txt"})
    local = LimitedProvider([calls(read)], [chunk("the answer")], [chunk("more")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local)
    role(folder, KEPT + "\nmax_iterations=2")
    (tmp_path / "project/big.txt").write_text("\n".join(["x" * 99] * 320))
    key = await kept_call(request, LONG)
    await collect(request, 1, "the answer")
    local.holds = local.sizes[0] + 3000

    reply = await compact(registry, key=key)
    assert list(reply.get("contexts", ())) == [key], reply
    assert "Not summarized" in reply["contexts"][key] and local.holds < local.sizes[1]
    assert "[Not summarized, for its length:" in str(local.of("summary")[-1])
    await kept_call(request, "go on", key=key)
    await collect(request, 2, "more")
    system, folded, asked = local.requests[-1]
    assert asked["content"] == "go on" and "xxx" not in folded["content"]


@pytest.mark.asyncio
async def test_a_cut_off_call_compacts_nothing(tmp_path, monkeypatch):
    """Baseline regression: arguments that were cut off can have lost the ID of the one context
    that was meant, as for destroy."""
    local = LimitedProvider([chunk("the answer")])
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    await kept_call(request, LONG)
    await collect(request, 1, "the answer")
    reply = await repaired_agent_call(registry, {"action": "compact", "name": "a"})
    assert "cut off" in reply and "resend" in reply.lower()
    assert local.kinds == ["request"]


# -- What cannot be compacted --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_independent_failures(tmp_path, monkeypatch):
    """Baseline regression (R5): an agent that is not there, is blocked or keeps nothing is
    refused by name. Where one context fails the next is compacted all the same, and the failure
    of its provider is no run and blocks nobody."""
    failing = [chunk("They"), RuntimeError("auth 401")]
    local = LimitedProvider([chunk("an answer")], summaries=(failing,))
    remote = LimitedProvider([RuntimeError("quota 429")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local, remote)
    role(folder, KEPT, name="gone")
    role(folder, name="none")
    first, second = await kept_call(request, LONG), await kept_call(request, LONG)
    lost = await kept_call(request, LONG, name="gone")
    shared = await kept_call(request, "review", name="b", key=first)
    for number in (1, 2, 3):
        await collect(request, number, "an answer")
    assert (await result_of(request, 4))["error_kind"] == "provider"
    (folder / "gone.md").unlink()
    (folder / "broken.md").write_text('---\nprovider="ghost"\n---')
    runs, asked = registry.snapshot(), len(remote.kinds)

    why = {
        "gone": "file missing", "broken": "ghost", "b": "quota 429",
        "none": "no kept context", "ghost": "not found",
    }
    refused = {name: (await compact(registry, name)).get("refused", "") for name in why}
    assert {name for name, cause in why.items() if cause in refused[name]} == set(why), refused
    foreign = (await compact(registry, key=lost))["refused"]
    assert lost in foreign and "does not own" in foreign

    reply = await compact(registry)
    assert set(reply["failures"]) == {first} == {shared} and "auth 401" in reply["failures"][first]
    assert re.fullmatch(DONE, reply["contexts"].pop(second)) and not reply["contexts"]
    assert snapshot(registry, first).covered == 0
    assert (registry.snapshot(), len(remote.kinds)) == (runs, asked)
    assert set(await compact(registry, key=first)) == {"contexts"}
    await kept_call(request, "again", key=first)
    await collect(request, 5, "an answer")


@pytest.mark.asyncio
async def test_a_driver_that_cannot_be_built(tmp_path, monkeypatch):
    """Baseline regression: the role names a profile now whose SDK is not installed."""
    local = LimitedProvider([chunk("an answer")])
    folder, registry, _, request = session(tmp_path, monkeypatch, [chunk("unused")], cloud=True)
    build = provider_orchestrator.create  # fails for the profile "cloud"
    monkeypatch.setattr(
        provider_orchestrator, "create",
        lambda cfg: local if cfg.provider == "local" else build(cfg),
    )
    role(folder, KEPT)
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    before = snapshot(registry, key)
    role(folder, KEPT + '\nprovider="cloud"')
    reply = await compact(registry)
    assert "anthropic" in reply.get("failures", {}).get(key, ""), reply
    assert snapshot(registry, key) is before and len(registry.snapshot()) == 1
    role(folder, KEPT)
    assert set(await compact(registry)) == {"contexts"}


async def two_long_tasks(request, local, first="x" * 20_000):
    """A context whose server has room for a summary of one of its two tasks at a time."""
    key = await kept_call(request, first)
    await collect(request, 1, "an answer")
    await kept_call(request, "y" * 20_000, key=key)
    await collect(request, 2, "an answer")
    local.holds = local.sizes[-1] - 1000
    return key


async def one_piece_at_a_time(tmp_path, monkeypatch, *summaries):
    local = LimitedProvider([chunk("an answer")], summaries=summaries)
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    return registry, await two_long_tasks(request, local)


@pytest.mark.asyncio
async def test_a_failure_after_the_first_piece(tmp_path, monkeypatch):
    """Baseline regression (R5): the server has room for one piece at a time, and its provider
    fails at the second. The first stays, the answer says so, and the next compaction goes on."""
    registry, key = await one_piece_at_a_time(
        tmp_path, monkeypatch, "THE FIRST PIECE", [RuntimeError("quota 429")]
    )
    reply = await compact(registry, key=key)
    now, why = snapshot(registry, key), reply["failures"][key]
    assert now.covered == 2 and "THE FIRST PIECE" in now.view()[1]["content"]
    assert "not compacted" not in why, why
    assert "stopped" in why and "first 2 of 4 messages" in why and "quota 429" in why
    assert set(await compact(registry, key=key)) == {"contexts"}
    assert snapshot(registry, key).covered == 4


@pytest.mark.asyncio
async def test_no_summary_after_the_first_piece(tmp_path, monkeypatch):
    """Preservation (R5): the model writes nothing for the second piece. The answer has the sizes
    before and after the first one, which stays, and the cause."""
    registry, key = await one_piece_at_a_time(tmp_path, monkeypatch, "THE FIRST PIECE", "")
    reply = await compact(registry, key=key)
    now, why = snapshot(registry, key), reply["failures"][key]
    assert now.covered == 2 and "THE FIRST PIECE" in now.view()[1]["content"]
    assert re.fullmatch(
        r"The context was compacted only in part: ~[\d,]+ → ~[\d,]+ tokens\. "
        r"The model wrote no summary\.", why,
    ), why


def resumed(registry, kept):
    """The next session of the project, started like the last one, with what that one kept."""
    again = AgentRegistry(
        catalog=AgentCatalog(registry.catalog.ctx), parent_config=load_config(),
        project_ctx=registry.catalog.ctx, process_manager=MagicMock(),
        permissions=set(registry._read_permissions()), read_tags=registry._read_tags,
    )
    again.set_loop(asyncio.get_running_loop())
    again.restore_session(*kept)
    handler = create_agent_handler(again)

    async def request(action="list", **args):
        reply = await asyncio.to_thread(handler, action=action, **args)
        return reply if action == "call" else json.loads(reply)

    return again, request


@pytest.mark.asyncio
async def test_first_list_after_a_resume(tmp_path, monkeypatch):
    """Baseline regression (R10): the size includes the agent's tools, as before, for both owners
    and without a request. It is still there after another session that did nothing with it, and is
    what the agent finds."""
    local = LimitedProvider([chunk("an answer")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local)
    role(folder, KEPT, name="b")
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 2, "an answer")
    assert set(await compact(registry, key=key)) == {"contexts"}
    before, asked = await sizes(request), local.calls
    assert set(before) == {("a", key), ("b", key)} and before["a", key].startswith("~")

    for _ in range(2):
        contexts, agents = await registry.finish_session()
        saved = {"schema_version": 2, "agent_contexts": [one.to_record() for one in contexts]}
        kept = load_contexts(json.loads(json.dumps(saved))), agents
        registry, request = resumed(registry, kept)
        assert await sizes(request) == before
    assert (await compact(registry))["contexts"] == {key: "There is nothing to compact."}
    assert await sizes(request) == before and local.calls == asked


class Uncountable(LimitedProvider):
    """A plugin's driver whose own count of a request fails once it is ``closed``."""

    closed = False

    def request_chars(self, model, messages, tools=None, options=None) -> int:
        if self.closed:
            raise RuntimeError("renderer closed")
        return rendered_chars(messages, tools)


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["run", "compact"])
async def test_a_driver_that_is_gone_at_the_end(tmp_path, monkeypatch, last):
    """Baseline regression (R10): a driver that counted every request cannot any more when the
    session closes. All that was kept is saved, also what has another driver, and after a resume
    the size has the agent's tools, as that of its sibling with the same messages."""
    local, remote = Uncountable([chunk("an answer")]), LimitedProvider([chunk("an answer")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local, remote)
    role(folder, KEPT + '\nprovider="remote"', name="b")
    keys = {}
    for number, name in enumerate("ab", 1):
        keys[name] = await kept_call(request, LONG, name=name)
        await collect(request, number, "an answer")
        if last == "compact":
            assert set(await compact(registry, name)) == {"contexts"}
    registry.catalog.create(AgentDefinition(name="c", description="Reviewer", system_prompt="ROLE_C"))
    before = await sizes(request)
    texts = [snapshot(registry, key).messages() for key in keys.values()]

    local.closed = True
    assert await sizes(request) == before
    contexts, agents = await registry.finish_session()
    saved = {"schema_version": 2, "agent_contexts": [one.to_record() for one in contexts]}
    kept = load_contexts(json.loads(json.dumps(saved)))
    assert [one.conversation.snapshot.messages() for one in kept] == texts
    assert [one.name for one in agents] == ["c"]
    _, request = resumed(registry, (kept, agents))
    after = await sizes(request)
    assert after["a", keys["a"]] == after["b", keys["b"]]
    if last == "compact":
        assert after == before
    else:  # as long as what the server counted, and the reply
        assert int(after["a", keys["a"]].strip("~").replace(",", "")) > local.sizes[0]


@pytest.mark.asyncio
async def test_a_failing_count_keeps_the_session(tmp_path, monkeypatch):
    """Preservation: a driver that never could count a request does not stop the session from
    being saved either."""
    local = Uncountable([chunk("an answer")])
    local.closed = True
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await kept_call(request, LONG)
    await registry._runs[1].finalized.wait()
    [kept], _ = await registry.finish_session()
    assert (kept.id, kept.conversation.snapshot.messages()[1]["content"]) == (key, LONG)


def reopened(tmp_path, contexts, agents):
    """What the next start reads from the file that this one writes as it ends."""
    talk = conversation([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
    sid = persist_and_announce(
        talk, root=tmp_path, session_id="aaaa-bbbb", agent_contexts=contexts, session_agents=agents
    )
    data = load_session(sid, tmp_path)
    assert data.conversation.snapshot.messages() == talk.snapshot.messages()
    return data


class Terse(Uncountable):
    """Sends the text of the messages alone, where a tab is one character and in JSON two."""

    def request_chars(self, model, messages, tools=None, options=None) -> int:
        super().request_chars(model, messages, tools)
        return sum(len(message["content"]) for message in messages) + rendered_chars([], tools)


TABS = "x\t" * 50_000 + "task one"  # half as long again in JSON


@pytest.mark.asyncio
async def test_the_size_between_two_pieces(tmp_path, monkeypatch):
    """Baseline regression (R10): the first piece is in place and the second on its way. What the
    driver saved on the long text that is gone is not taken off what is left. When all is done, the
    size is the driver's again."""
    held = Stall()
    local = Terse([chunk("an answer")], summaries=("THE FIRST PIECE", [held, chunk("THE SECOND")]))
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await two_long_tasks(request, local, TABS)
    turn = asyncio.create_task(compact(registry, key=key))
    try:
        await until_set(held.entered, turn)
        now, shown = snapshot(registry, key), (await sizes(request))["a", key]
    finally:
        held.release.set()
    assert (now.covered, shown) == (2, f"~{round(rendered_chars(now.view()) / local.per):,}")
    assert set(await turn) == {"contexts"}
    size = local.request_chars("L", snapshot(registry, key).view(), local.schemas[-1])
    assert (await sizes(request))["a", key] == f"~{round(size / local.per):,}"


@pytest.mark.asyncio
async def test_a_driver_that_is_gone_between_two_pieces(tmp_path, monkeypatch):
    """Baseline regression (R10): the provider fails at the second piece, and the driver cannot
    count any more either. The session opens again with all there was: the main conversation, the
    context with its first piece, its sibling and the session's agent."""
    held = Stall()
    local = Terse(
        [chunk("an answer")], summaries=("THE FIRST PIECE", [held, RuntimeError("quota 429")])
    )
    folder, registry, request = staffed(
        tmp_path, monkeypatch, local, LimitedProvider([chunk("an answer")])
    )
    role(folder, KEPT + '\nprovider="remote"', name="b")
    key = await two_long_tasks(request, local, TABS)
    sibling = await kept_call(request, LONG, name="b")
    await collect(request, 3, "an answer")
    registry.catalog.create(AgentDefinition(name="c", description="Reviewer", system_prompt="ROLE_C"))
    turn = asyncio.create_task(compact(registry, key=key))
    try:
        await until_set(held.entered, turn)
        local.closed = True
    finally:
        held.release.set()
    assert "first 2 of 4 messages" in (await turn)["failures"][key]
    left, shown = snapshot(registry, key).view(), (await sizes(request))["a", key]

    data = reopened(tmp_path, *await registry.finish_session())
    covered = {one.id: one.conversation.snapshot.covered for one in data.agent_contexts}
    assert covered == {key: 2, sibling: 0} and [one.name for one in data.session_agents] == ["c"]
    _, request = resumed(registry, (data.agent_contexts, data.session_agents))
    assert (await sizes(request))["a", key] == shown == f"~{round(rendered_chars(left) / local.per):,}"


@pytest.mark.asyncio
@pytest.mark.parametrize("said", [12.5, -1_000_000, "long", True, None])
async def test_a_count_that_is_no_length(tmp_path, monkeypatch, said):
    """Baseline regression (R10): a plugin's driver says something else than a length. The next
    run, whose size goes by what the server counted for the first, is sent and done all the same.
    The session opens again, and the size has the agent's tools, as for a driver that says nothing."""
    local = LimitedProvider([chunk("an answer")])
    local.request_chars = lambda *args, **options: said
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    assert snapshot(registry, key).measured
    await kept_call(request, "go on", key=key)
    await collect(request, 2, "an answer")
    view, tools = snapshot(registry, key).view(), local.schemas[-1]
    assert local.kinds == ["request"] * 2 and tools

    data = reopened(tmp_path, *await registry.finish_session())
    [kept] = data.agent_contexts
    assert (kept.id, kept.conversation.snapshot.view()) == (key, view)
    assert kept.added_chars == rendered_chars([], tools)
    _, request = resumed(registry, (data.agent_contexts, data.session_agents))
    size = round(rendered_chars(view, tools) / local.per)
    assert (await sizes(request))["a", key] == f"~{size:,}"


@needs_git
@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["checkout", "branch", "resumed-branch"])
async def test_agent_checkout_required(tmp_path, monkeypatch, lost):
    """Baseline regression (R9): after a resume the branch has no checkout until a run makes one.
    Until then, and again once the checkout or the branch is gone, the context stays as it is. A
    compaction makes neither, and never takes the project's own folder and tools instead."""
    local = LimitedProvider([chunk("an answer")])
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    repo = tmp_path / "project"
    _init_repo(repo)
    key = await kept_call(request, LONG, branch_name="agent/x")
    await collect(request, 1, "an answer")
    registry, request = resumed(registry, await registry.finish_session())
    trees = _git(repo, "worktree", "list")

    async def is_left_alone(*causes):
        before, asked = snapshot(registry, key), local.calls
        reply = await compact(registry)
        why = reply.get("failures", {}).get(key, "")
        assert all(cause in why for cause in ("agent/x", *causes)), reply
        assert (snapshot(registry, key), local.calls) == (before, asked)
        assert _git(repo, "worktree", "list") == trees
        assert registry._contexts[key].lock.locked() is False

    await is_left_alone("no checkout")
    if lost == "resumed-branch":
        _git(repo, "branch", "-D", "agent/x")
        await is_left_alone("no checkout")
        assert _git(repo, "branch", "--list", "agent/x") == ""
        reply = await request("call", name="a", task="again", context_id=key)
        assert isinstance(reply, ToolError) and "branch not found" in reply
        return

    await kept_call(request, "again", key=key)
    await collect(request, 1, "an answer")
    reply = await compact(registry)
    assert re.fullmatch(DONE, reply["contexts"][key])
    run, summary = local.requests[-2:]
    path = str(repo / registry._contexts[key].checkout.relative)
    assert path in run[0]["content"] and summary[0] == run[0]
    assert local.schemas[-1] == local.schemas[-2]

    await kept_call(request, "and again", key=key)
    await collect(request, 2, "an answer")
    if lost == "branch":
        _git(repo, "update-ref", "-d", "refs/heads/agent/x")
        trees = _git(repo, "worktree", "list")
        await is_left_alone("branch not found")
        assert _git(repo, "branch", "--list", "agent/x") == ""
    else:
        _git(repo, "worktree", "remove", path)
        trees = _git(repo, "worktree", "list")
        await is_left_alone("missing directory")
        assert not Path(path).exists()


@pytest.fixture
def held_git(tmp_path, monkeypatch):
    """Git whose look at the checkouts waits inside the block, until the block is over. The block
    gets the event that says that one waits."""
    asked, answer = tmp_path / "asked", tmp_path / "answer"
    for pipe in (asked, answer):
        os.mkfifo(pipe)
    wrapper = tmp_path / "bin/git"
    wrapper.parent.mkdir()
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1 $2" = "worktree list" ]; then echo > "{asked}"; read x < "{answer}"; fi\n'
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    wrapper.chmod(0o755)

    @contextmanager
    def held():
        loop, checking = asyncio.get_running_loop(), asyncio.Event()
        loop.add_reader(reader, checking.set)
        try:
            with monkeypatch.context() as patched:
                patched.setenv("PATH", f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}")
                yield checking
        finally:
            loop.remove_reader(reader)
            writer.write(b"go on\n")

    with asked.open("r+b", buffering=0) as reader, answer.open("r+b", buffering=0) as writer:
        yield held


@needs_git
@pytest.mark.asyncio
async def test_cleared_while_git_checks_the_checkout(tmp_path, monkeypatch, held_git):
    """Baseline regression (R9): the session lets go of the branch while git still looks at it.
    Nothing is built or sent then, and the checkout goes only after git is done with it."""
    local = LimitedProvider([chunk("an answer")])
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    repo = tmp_path / "project"
    _init_repo(repo)
    key = await kept_call(request, LONG, branch_name="agent/x")
    await collect(request, 1, "an answer")
    checkout = Path(registry._contexts[key].checkout.path)

    with held_git() as checking:
        turn = asyncio.create_task(compact(registry))
        await until_set(checking, turn)
        clearing = asyncio.create_task(registry.clear_session())
        await asyncio.sleep(0)
        assert not clearing.done() and checkout.is_dir()
    assert await clearing is None
    assert "interrupted" in (await turn)["refused"]
    assert local.kinds == ["request"] and not checkout.exists() and not registry._contexts


@needs_git
@pytest.mark.asyncio
async def test_cancelled_while_git_checks_before_an_attempt(tmp_path, monkeypatch, held_git):
    """Baseline regression (R9, A43): the summary request has its slot, and git looks at the
    checkout once more. The turn ends when git is done with it, the slot is free then, and the
    provider got nothing."""
    slots = Pool()
    server = LimitedProvider([chunk("an answer")])
    local = RetryingProvider(server, RetryConfig(), slots=slots)
    _, registry, request = staffed(tmp_path, monkeypatch, local)
    _init_repo(tmp_path / "project")
    key = await kept_call(request, LONG, branch_name="agent/x")
    await collect(request, 1, "an answer")
    async with AsyncExitStack() as others:
        await others.enter_async_context(slots.hold())
        turn = asyncio.create_task(compact(registry))
        await until_set(slots.parked, turn)
        with held_git() as checking:
            await others.aclose()
            await until_set(checking, turn)
            assert (server.kinds, slots.in_use) == (["request"], 1)
            turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert (server.kinds, slots.in_use, snapshot(registry, key).covered) == (["request"], 0, 0)
    assert set(await compact(registry)) == {"contexts"}
    await registry.clear_session()


# -- One at a time -------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["queued", "working", "destroy"])
async def test_owner_exclusion_until_finalized(tmp_path, monkeypatch, held_by):
    """Baseline regression (A43): a context that a run waits for or works on, or that is about to
    go, is refused with what holds it, whichever owner is named. Nothing is sent. Once that has
    ended it is compacted at once."""
    busy = Stall()
    hold = busy.release = HoldCancellation()
    local = LimitedProvider([chunk("an answer")], [busy, chunk("busy")], [chunk("the rest")])
    folder, registry, request = staffed(tmp_path, monkeypatch, local, slots=1)
    role(folder, KEPT, name="b")
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    await kept_call(request, "second", name="b", key=None if held_by == "queued" else key)
    await until_set(busy.entered)
    draining = None
    try:
        if held_by == "queued":
            await kept_call(request, "third", name="b", key=key)
        if held_by == "destroy":
            draining = asyncio.create_task(destroy(request, "b", context_id=key))
            await until_set(hold.stopping, draining)
        asked = local.calls
        reply = await compact(registry, key=key)
        cause = {"queued": "run #3", "working": "run #2", "destroy": "destroy"}[held_by]
        assert cause in reply.get("failures", {}).get(key, ""), reply
        assert local.calls == asked
    finally:
        hold.set()
        hold.finish.set()
    if draining:
        assert (await draining)["shared"] == [{"id": key, "agents": ["a"]}]
    for run in registry._runs.values():
        await run.finalized.wait()
    assert set(await compact(registry, key=key)) == {"contexts"}


@pytest.mark.asyncio
async def test_a_stopped_run_whose_tool_goes_on(tmp_path, monkeypatch, restore_tool_tables):
    """Baseline regression (A43): the run is over for whoever asked for it, but its last tool can
    still write. The context is free only once that has ended."""
    key, control, summary, provider, request, registry = await held_tool(tmp_path, monkeypatch, False)
    summary.release.set()
    try:
        reply = await compact(registry, key=key)
        assert "run #1" in reply.get("failures", {}).get(key, ""), reply
        assert "cancelled" in reply["failures"][key] and provider.calls == 1
    finally:
        control.release.set()
    await registry._runs[1].finalized.wait()
    assert set(await compact(registry, key=key)) == {"contexts"} and provider.calls == 2


@pytest.mark.asyncio
async def test_a_compaction_excludes_other_work(tmp_path, monkeypatch):
    """Baseline regression (A43): while the summary is written, neither owner can start a run on
    the context, release it or compact it. Other contexts of the same agent are free, and so is
    this one as soon as the summary is in place."""
    held = Stall()
    local = LimitedProvider([chunk("an answer")], summaries=([held, chunk("They read the files.")],))
    folder, registry, request = staffed(tmp_path, monkeypatch, local)
    role(folder, KEPT, name="b")
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    await kept_call(request, "review", name="b", key=key)
    await collect(request, 2, "an answer")

    turn = asyncio.create_task(compact(registry, key=key))
    try:
        await until_set(held.entered, turn)
        asked = local.calls
        for name in ("a", "b"):
            reply = await request("call", name=name, task="again", context_id=key)
            assert isinstance(reply, ToolError) and "compact in progress" in reply
            for options in ({}, {"context_id": key}):
                reply = await request("destroy", name=name, raw=True, **options)
                assert isinstance(reply, ToolError) and "compact in progress" in reply
            assert "compact in progress" in (await compact(registry, name, key))["failures"][key]
        assert local.calls == asked and set(snapshot(registry, key).requests) == {0, 2}
        await kept_call(request, "elsewhere")
        await collect(request, 3, "an answer")
    finally:
        held.release.set()
    assert set(await turn) == {"contexts"}
    await kept_call(request, "go on", name="b", key=key)
    await collect(request, 4, "an answer")
    assert "They read the files." in local.requests[-1][1]["content"]
    assert (await destroy(request, "b", context_id=key))["shared"][0]["agents"] == ["a"]


@pytest.mark.asyncio
async def test_a_compaction_takes_no_run_slot(tmp_path, monkeypatch):
    """Baseline regression: it is no run, so it does not wait for one to end where the user allows
    one at a time."""
    busy = Stall()
    local = LimitedProvider([chunk("an answer")], [busy, chunk("busy")])
    _, registry, request = staffed(tmp_path, monkeypatch, local, slots=1)
    key = await kept_call(request, LONG)
    await collect(request, 1, "an answer")
    await kept_call(request, "elsewhere")
    await until_set(busy.entered)
    try:
        reply = await compact(registry, key=key)
        assert list(reply.get("contexts", ())) == [key], reply
        assert (await request("read_result", run_id=2))["status"] == "working"
    finally:
        busy.release.set()
    await collect(request, 2, "busy")
