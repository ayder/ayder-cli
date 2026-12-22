"""A kept conversation that two agents share, across a quit and a resume (Context 2, step 15, A40,
R10). Environment: local-faked servers, a real git repository, command line and session file.
Layer: agent.
"""

from __future__ import annotations

import json

import pytest

from ayder_cli.context.facts import Limits
from tests.agents.test_integration import KEPT, role
from tests.agents.test_worktree_isolation import _init_repo
from tests.conversations import history
from tests.loops.turn_fakes import LimitedProvider, chunk
from tests.tui.test_agent_contexts import dispatch, exit_project, headless, needs_git, saved
from tests.tui.test_agent_visibility import wait_for_child

PROFILES = """
[llm.first]
driver = "openai"
model = "M"
api_key = "sk-the-first-key"
[llm.second]
driver = "openai"
model = "N"
api_key = "sk-the-second-key"
"""
LARGE = Limits(1_048_576, None, None, {"window": "model list"})


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


@needs_git
def test_shared_target_survives_save(tmp_path, monkeypatch):
    """Baseline regression (R10): the file says nothing about the model of the conversation, so
    each agent starts anew. Now the one that uses the same model goes on where it was, and only
    the other one resets what was decided for it. Both keep the branch, and no key is saved."""
    env = exit_project(tmp_path, monkeypatch)
    env.cfg.write_text(env.cfg.read_text() + PROFILES)
    role(env.work / ".ayder/agents", f'{KEPT}\nprovider="first"')
    role(env.work / ".ayder/agents", f'{KEPT}\nprovider="second"', name="b")
    _init_repo(env.work)
    servers = {
        "first": LimitedProvider([chunk("By a.")], limits=LARGE),
        "second": LimitedProvider([chunk("By b.")], limits=LARGE, counts_from=1),
    }
    keys = []

    async def ask(app, pilot, name: str, task: str, **where):
        """Returns the conversation after the run."""
        keys.append(await dispatch(app, name=name, task=task, **where))
        await wait_for_child(app, pilot, len(app._agent_registry.snapshot()))
        return app._agent_registry._contexts[keys[0]].history.conversation.snapshot

    async def share(app, pilot):
        await ask(app, pilot, "a", "first", branch_name="agent/x")
        now = await ask(app, pilot, "b", "second", context_id=keys[0])
        assert (now.target, now.measured.target) == (("second", "N"), ("first", "M"))

    path = saved(env, headless(monkeypatch, lambda cfg: servers[cfg.provider], share))
    record, = json.loads(path.read_text())["agent_contexts"]
    assert (record["names"], record["branch"], record["last_agent"]) == (["a", "b"], "agent/x", "b")
    assert "-key" not in path.read_text()
    after = []

    async def resume(app, pilot):
        for name in ("b", "a"):
            now = await ask(app, pilot, name, f"again {name}", context_id=keys[0])
            after.append((name, now.target, now.progress.requests_since_compaction))
        context = app._agent_registry._contexts[keys[0]].history
        after.append((sorted(context.names), context.branch))
        assert [m["content"] for m in history(context) if m["role"] == "assistant"] == [
            "By a.", "By b.", "By b.", "By a."
        ]

    headless(monkeypatch, lambda cfg: servers[cfg.provider], resume, resume=path.stem)
    assert after == [
        ("b", ("second", "N"), 2), ("a", ("first", "M"), 1), (["a", "b"], "agent/x"),
    ]
    same, other = servers["second"].requests[-1], servers["first"].requests[-1]
    assert same[1:-1] == [*servers["second"].requests[0][1:], {"role": "assistant", "content": "By b."}]
    assert "again b" in same[-1]["content"] and "written by" not in same[-1]["content"]
    assert "written by b" in other[-1]["content"] and other[1:-2] == same[1:]
    measured = (record.get("target"), (record.get("measurement") or {}).get("target"))
    assert measured == (["second", "N"], ["first", "M"])
