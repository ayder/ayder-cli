"""An agent's run near the context's end (Context 2, step 13, A23, A26, A28, A40, R5).

A run is a turn like any other, and a kept context goes on after its folds. The server counts four
characters a token and 500 for each reply, see ``LimitedProvider``. Environment: local-faked.
Layer: unit.
"""

from __future__ import annotations

import asyncio

import pytest

from ayder_cli.cli_runner import _run_loop
from ayder_cli.core import config
from ayder_cli.core.result import ToolError
from ayder_cli.providers import provider_orchestrator
from ayder_cli.providers.orchestrator import ProviderOrchestrator
from tests.agents.test_catalog import setup_project
from tests.agents.test_integration import (
    KEPT,
    ClaudeServer,
    calls,
    collect,
    dispatch,
    kept_call,
    report,
    result_of,
    role,
    session,
)
from tests.loops.turn_fakes import PARK_TIMEOUT, LimitedProvider, Stall, chunk
from tests.providers.llm_http_fakes import patch_anthropic, stream_ok


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def _agent(tmp_path, monkeypatch, provider, *files: int, header: str = ""):
    """An agent that reads, and a file for each number of tokens. What is known of the server is
    set by ``_first`` when the first request is there."""
    roles, agents, _, request = session(tmp_path, monkeypatch, [chunk("unused")])
    monkeypatch.setattr(provider_orchestrator, "create", lambda cfg: provider)
    role(roles, f'{KEPT}\ntools=["read_file"]\n{header}')
    for i, tokens in enumerate(files):
        lines = "\n".join(["x" * 99] * (tokens // 25))
        (tmp_path / "project" / f"{i}.txt").write_text(lines)
    return agents, request


def _reads(*numbers: int):
    return [calls(*(("read_file", {"file_path": f"{i}.txt"}) for i in numbers))]


async def _first(provider, held: Stall) -> int:
    """The tokens of the first request, whose reply is ``held``."""
    await asyncio.wait_for(held.entered.wait(), PARK_TIMEOUT)
    return provider.sizes[0]


@pytest.mark.asyncio
async def test_kept_task_continues_after_fold(tmp_path, monkeypatch):
    """Baseline regression (A40): the fourth request holds all three files. Now the run goes on
    from a summary, its deliverable is its own last reply, and the next run starts from both."""
    held = Stall()
    provider = LimitedProvider(
        [held, *_reads(0)], _reads(1), _reads(2), [chunk("first answer")], [chunk("second answer")],
        limits=None,
    )
    agents, request = _agent(tmp_path, monkeypatch, provider, 1500, 1500, 1500)
    key = await kept_call(request)
    provider.serve(await _first(provider, held) + 4000)
    held.release.set()

    assert (await result_of(request))["result"] == "first answer"
    asked = [kind for kind in provider.kinds if kind == "request"]
    assert len(asked) == 4 and "summary" in provider.kinds[3:-1]
    system, folded = provider.requests[-1]
    assert "They read the files." in folded["content"] and folded["content"].endswith("first")

    await kept_call(request, "again", key=key)
    await collect(request, 2, "second answer")
    assert provider.requests[-1] == [
        system, folded,
        {"role": "assistant", "content": "first answer"}, {"role": "user", "content": "again"},
    ]
    assert len(agents._contexts[key].history.conversation.snapshot.messages()) == 1 + 8 + 2


@pytest.mark.asyncio
async def test_a_batch_that_no_fold_can_shorten(tmp_path, monkeypatch):
    """Baseline regression (A23i): the batch stays, so the next task is refused like the first.
    Now a note takes its place: the first run says why it ended, and the next one is answered."""
    held = Stall()
    provider = LimitedProvider([held, *_reads(0)], [chunk("an answer")])
    _, request = _agent(tmp_path, monkeypatch, provider, 8000)
    key = await kept_call(request)
    provider.holds = await _first(provider, held) + 3000
    held.release.set()

    payload = await result_of(request)
    assert provider.kinds == ["request", "refused request"]
    assert (payload["status"], payload["error_kind"]) == ("error", "run")
    assert "read_file" in payload["error"] and "tokens" in payload["error"]

    await kept_call(request, "again", key=key)
    await collect(request, 2, "an answer")
    assert provider.kinds[2:] == ["request"]
    _, folded, task = provider.requests[-1]
    assert "read_file" in folded["content"] and "xxx" not in folded["content"]
    assert task == {"role": "user", "content": "again"}


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [False, True], ids=["plain", "reported"])
@pytest.mark.parametrize("fails", ["refused-again", "provider"])
async def test_failure_scope_and_readmission(tmp_path, monkeypatch, fails, reported):
    """Baseline regression: a refusal ends the run without a fold. Now only a provider that fails
    while it writes a summary blocks the agent, unless the agent had reported before; a refusal of
    the request that comes again does not, and the first piece stays either way."""
    held = Stall()
    first = calls(("read_file", {"file_path": "0.txt"}), *([report()] if reported else []))
    second = [chunk("They"), RuntimeError("auth 401")]
    provider = LimitedProvider(
        [held, first], _reads(1), _reads(2), [chunk("an answer")], numbered=False,
        summaries=("They read the files.", second if fails == "provider" else "They read more."),
    )
    agents, request = _agent(tmp_path, monkeypatch, provider, 1500, 1500, 1500)
    key = await kept_call(request)
    room = provider.holds = await _first(provider, held) + 4000
    refuse = LimitedProvider.answer

    def answer(messages, tools):
        if fails == "refused-again" and provider.kinds.count("summary") == 2:
            provider.holds = 1  # another client took the room
        return refuse(provider, messages, tools)

    provider.answer = answer
    held.release.set()

    payload = await result_of(request)
    fold = ["refused request", "summary", "summary"]
    assert provider.kinds[:6] == ["request"] * 3 + fold
    assert provider.kinds[6:] == ["refused request"] * (fails == "refused-again")
    blocks = fails == "provider" and not reported
    assert payload["status"] == ("refused" if reported else "error")
    assert payload["error_kind"] == ("provider" if blocks else "run")
    assert payload["error"].startswith("needs edits\n" if reported else "Error: ")
    assert ("auth 401" if fails == "provider" else "prompt is too long") in payload["error"]
    view = agents._contexts[key].history.conversation.snapshot.view()
    assert "They read the files." in view[1]["content"] or "They read more." in view[1]["content"]

    del provider.answer
    provider.holds = room
    if blocks:
        reply = await request("call", name="a", task="again", context_id=key)
        assert isinstance(reply, ToolError) and "auth 401" in reply
        assert len(provider.kinds) == 6
    else:
        await kept_call(request, "again", key=key)
        await collect(request, 2, "an answer")
        assert provider.requests[-1][: len(view)] == view


@pytest.mark.parametrize("host", ["one-shot", "agent"])
@pytest.mark.parametrize("maximum", [64000, None])
def test_cold_agent_and_cli_caps(tmp_path, monkeypatch, capsys, host, maximum):
    """Preservation: without a cap in the profile the first request waits for the model's own
    maximum, and without that either it is not sent. What to set is said."""
    server = ClaudeServer(maximum, lambda body: stream_ok("anthropic"))
    entry = server._entry

    async def listing():
        asyncio.get_running_loop().call_soon(server.release.set)
        assert server.chats == []
        return await entry()

    server._listing = listing
    build = ProviderOrchestrator().create

    def connected(cfg):
        with pytest.MonkeyPatch.context() as patched:
            patch_anthropic(patched, server)
            return build(cfg)

    monkeypatch.setattr(provider_orchestrator, "create", connected)
    profile = '\n[llm.claude]\ndriver="anthropic"\nmodel="m"\napi_key="k"\n'

    async def as_agent() -> str:
        roles, _, _, request = session(tmp_path, monkeypatch, [chunk("unused")])
        monkeypatch.setattr(provider_orchestrator, "create", connected)
        with config.CONFIG_PATH.open("a") as file:
            file.write(profile)
        role(roles, 'provider="claude"')
        await dispatch(request)
        payload = await result_of(request)
        return payload["error"] if maximum is None else payload["result"]

    if host == "agent":
        said = asyncio.run(as_agent())
    else:
        setup_project(tmp_path, monkeypatch)
        config.CONFIG_PATH.write_text(
            'config_version="2.0"\n[app]\nprovider="claude"\n' + profile
        )
        assert _run_loop("hello", permissions={"r"}) == (maximum is None)
        said = "".join(capsys.readouterr())

    if maximum is None:
        assert server.chats == [] and "Set max_output_tokens" in said
    else:
        assert [body["max_tokens"] for body in server.chats] == [64000] and "ok" in said
