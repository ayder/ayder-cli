"""Tests for session save/load/resolve (core/session.py)."""

import json
import re

import pytest

from ayder_cli.core.session import (
    SessionAmbiguous,
    SessionNotFound,
    load_session,
    new_session_id,
    resolve_session_id,
    save_session,
    sessions_dir,
)
from tests.conversations import conversation, history


def _msgs():
    return [
        {"role": "system", "content": "SYS PROMPT"},
        {"role": "user", "content": "fix the bug"},
        {
            "role": "assistant",
            "content": "on it",
            "tool_calls": [{"id": "c1", "function": {"name": "bash"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "done"},
    ]


def test_sessions_dir(tmp_path):
    assert sessions_dir(tmp_path) == tmp_path / ".ayder" / "sessions"


def test_new_session_id_format(tmp_path):
    sid = new_session_id(tmp_path)
    assert re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", sid)


def test_new_session_id_unique_vs_existing(tmp_path):
    sid1 = save_session(conversation(_msgs()), root=tmp_path)
    sid2 = new_session_id(tmp_path)
    assert sid2 != sid1


def test_save_load_roundtrip(tmp_path):
    sid = save_session(
        conversation(_msgs()), root=tmp_path, model="qwen",
        safe_mode=False, permissions={"r", "w", "x", "http"},
    )
    data = load_session(sid, root=tmp_path)
    assert data.session_id == sid
    assert history(data) == _msgs()              # verbatim, incl. system + tool_calls
    assert data.model == "qwen"
    raw = json.loads(data.path.read_text())
    assert raw["schema_version"] == 2 and "agent_mode" not in raw
    assert data.permissions == {"r", "w", "x", "http"}


def test_version_1_loads_as_messages(tmp_path):
    """New interface (A4): nothing is known of a version 1 file but its messages, so each user
    message counts as a request."""
    data = load_session(session_file(tmp_path, messages=_msgs()).stem, tmp_path)
    now = data.conversation.snapshot
    assert history(data) == _msgs()
    assert (list(now.requests), now.latest, now.request_text(0)) == ([0], 0, "fix the bug")
    assert (now.checkpoint, now.measured, now.target, now.excluded) == (None, None, None, frozenset())


def test_resolve_exact_and_prefix(tmp_path):
    sid = save_session(conversation(_msgs()), root=tmp_path)
    assert resolve_session_id(sid, root=tmp_path) == sid
    assert resolve_session_id(sid[:4], root=tmp_path) == sid          # prefix
    assert resolve_session_id(sid.replace("-", ""), root=tmp_path) == sid  # dash-insensitive


def test_resolve_not_found(tmp_path):
    save_session(conversation(_msgs()), root=tmp_path)
    with pytest.raises(SessionNotFound):
        resolve_session_id("zzzz", root=tmp_path)


def test_resolve_ambiguous(tmp_path):
    # Two ids sharing a prefix -> ambiguous on that prefix.
    save_session(conversation(_msgs()), root=tmp_path, session_id="abcd-0001")
    save_session(conversation(_msgs()), root=tmp_path, session_id="abcd-0002")
    with pytest.raises(SessionAmbiguous):
        resolve_session_id("abcd", root=tmp_path)


def test_resave_preserves_created_at(tmp_path):
    sid = save_session(conversation(_msgs()), root=tmp_path)
    created = json.loads((sessions_dir(tmp_path) / f"{sid}.json").read_text())["created_at"]
    save_session(conversation(_msgs() + [{"role": "user", "content": "more"}]),
                 root=tmp_path, session_id=sid)
    reread = json.loads((sessions_dir(tmp_path) / f"{sid}.json").read_text())
    assert reread["created_at"] == created
    assert reread["message_count"] == 4  # the system prompt is not one of them


from ayder_cli.core.session import (
    messages_to_replay_items,
    persist_and_announce,
    resume_hint,
    should_save_session,
)


def test_should_save_session():
    assert should_save_session(conversation([{"role": "system", "content": "s"}])) is False
    assert should_save_session(
        conversation([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}])
    ) is True


def test_resume_hint_mentions_id_and_command():
    text = resume_hint("a1b2-c3d4")
    assert "a1b2-c3d4" in text
    assert "ayder --resume a1b2-c3d4" in text


def test_persist_and_announce_notes_when_nothing_to_save(tmp_path):
    printed = []
    result = persist_and_announce(
        conversation([{"role": "system", "content": "s"}]), root=tmp_path, out=printed.append
    )
    assert result is None
    # No file created for an empty conversation...
    assert list((tmp_path / ".ayder" / "sessions").glob("*.json")) == []
    # ...but the exit is not silent — the user gets feedback.
    assert any("no conversation" in line.lower() for line in printed)


def test_persist_and_announce_saves_and_prints(tmp_path):
    printed = []
    result = persist_and_announce(
        conversation([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]),
        root=tmp_path, out=printed.append,
    )
    assert result is not None
    assert (tmp_path / ".ayder" / "sessions" / f"{result}.json").exists()
    assert any("ayder --resume" in line for line in printed)


def test_persist_and_announce_reuses_id(tmp_path):
    result = persist_and_announce(
        conversation([{"role": "user", "content": "hi"}]),
        root=tmp_path, session_id="a1b2-c3d4", out=lambda _x: None,
    )
    assert result == "a1b2-c3d4"
    assert (tmp_path / ".ayder" / "sessions" / "a1b2-c3d4.json").exists()


def test_messages_to_replay_items():
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
        {"role": "user", "content": "thanks"},
    ]
    assert messages_to_replay_items(msgs) == [
        ("user", "hi"),
        ("assistant", "hello"),
        ("user", "thanks"),
    ]


def test_custom_system_prompt_roundtrip(tmp_path):
    """Baseline regression (review): resume rebuilt a --system-prompt session with the built-in prompt."""
    sid = save_session(conversation(_msgs()), root=tmp_path, system_prompt_override="CUSTOM")
    assert load_session(sid, root=tmp_path).system_prompt_override == "CUSTOM"


def test_legacy_session_has_no_custom_prompt(tmp_path):
    """Preservation: files saved before the field load with None."""
    sid = save_session(conversation(_msgs()), root=tmp_path)
    path = sessions_dir(tmp_path) / f"{sid}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("system_prompt_override", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_session(sid, root=tmp_path).system_prompt_override is None


def test_provider_roundtrip(tmp_path):
    """Baseline regression (live test): resume started the default provider."""
    sid = save_session(conversation(_msgs()), root=tmp_path, provider="anthropic")
    assert load_session(sid, root=tmp_path).provider == "anthropic"


def test_legacy_session_has_no_provider(tmp_path):
    """Preservation: files saved before the field load with None."""
    sid = save_session(conversation(_msgs()), root=tmp_path)
    path = sessions_dir(tmp_path) / f"{sid}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("provider", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_session(sid, root=tmp_path).provider is None


def test_scratch_dir_roundtrip(tmp_path):
    """Baseline regression (live session): a resumed session got a new scratch directory,
    and the file tools refused the one its history kept using."""
    scratch = tmp_path / "scratch" / "20261125-151818-271ec0"
    sid = save_session(conversation(_msgs()), root=tmp_path, scratch_dir=scratch)
    assert load_session(sid, root=tmp_path).scratch_dir == str(scratch)


def test_persist_and_announce_saves_the_scratch_dir(tmp_path):
    """Baseline regression: the exit-time save is what a resume reads."""
    scratch = tmp_path / "scratch" / "20261125-151818-271ec0"
    sid = persist_and_announce(conversation(_msgs()), root=tmp_path, scratch_dir=scratch, out=lambda *_: None)
    assert load_session(sid, root=tmp_path).scratch_dir == str(scratch)


def test_legacy_session_has_no_scratch_dir(tmp_path):
    """Preservation: files saved before the field load with None."""
    sid = save_session(conversation(_msgs()), root=tmp_path)
    path = sessions_dir(tmp_path) / f"{sid}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("scratch_dir", None)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_session(sid, root=tmp_path).scratch_dir is None


AGENT_RECORD = {
    "id": "1234-abcd",
    "branch": "agent/x",
    "names": ["a", "b"],
    "messages": [
        {"role": "system", "content": "OLD"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "réponse"},
    ],
}
DEFINITION = {
    "name": "a",
    "description": "Reviewer",
    "context": "preserved",
    "system_prompt": "ROLE_A",
}


def session_file(root, version=1, **extra):
    path = sessions_dir(root) / "aaaa-bbbb.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": version, "session_id": path.stem,
        **in_version(version, {"messages": _msgs()[:1]}), **extra,
    }))
    return path


def in_version(version, record):
    """The record as that version of the file keeps its messages."""
    if version == 1 or not isinstance(record, dict) or not isinstance(record.get("messages"), list):
        return record
    if not all(isinstance(message, dict) for message in record["messages"]):
        return record
    return {**record, **conversation(record["messages"]).capture()}


@pytest.mark.parametrize("history,definition", [(True, False), (False, True), (True, True)])
def test_agent_only_save_round_trip(tmp_path, history, definition):
    from ayder_cli.agents.contexts import AgentContext
    from ayder_cli.agents.definition import AgentDefinition
    from ayder_cli.core.session import persist_and_announce
    from ayder_cli.core.skills import conversation_of

    contexts = [
        AgentContext("1234-abcd", {"b", "a"}, "agent/x", tmp_path, conversation_of(AGENT_RECORD["messages"])),
        AgentContext("2345-bcde", {"a"}, None, None),
    ] if history else []
    agents = [AgentDefinition(**DEFINITION)] if definition else []
    sid = persist_and_announce(
        conversation(_msgs()[:1]), root=tmp_path, session_id="aaaa-bbbb",
        agent_contexts=contexts, session_agents=agents,
    )
    assert sid == "aaaa-bbbb"
    data = load_session(sid, tmp_path)
    raw = json.loads(data.path.read_text())
    assert raw["schema_version"] == 2
    expected = [in_version(2, record) for record in (
        AGENT_RECORD, {"id": "2345-bcde", "names": ["a"], "branch": None, "messages": []}
    )] if history else []
    assert raw.get("agent_contexts", []) == expected
    assert raw.get("session_agents", []) == ([DEFINITION] if definition else [])
    assert data.session_agents == agents
    assert [(c.to_record(), c.scratch_dir) for c in data.agent_contexts] == [
        (record, None) for record in expected
    ]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("field,bad", [
    *((section, value) for section in ("agent_contexts", "session_agents")
      for value in ({}, None, [1])),
    ("agent_contexts", [dict(AGENT_RECORD, id="../bad")]),
    ("agent_contexts", [AGENT_RECORD, AGENT_RECORD]),
    ("agent_contexts", [dict(AGENT_RECORD, names=["stop"])]),
    ("agent_contexts", [dict(AGENT_RECORD, names=[])]),
    ("agent_contexts", [dict(AGENT_RECORD, messages="no")]),
    ("agent_contexts", [dict(AGENT_RECORD, messages=[False])]),
    ("agent_contexts", [dict(AGENT_RECORD, branch=7)]),
    ("agent_contexts", [dict(AGENT_RECORD, added_chars="7")]),
    ("session_agents", [dict(DEFINITION, name="destroy")]),
    ("session_agents", [DEFINITION, DEFINITION]),
    ("session_agents", [dict(DEFINITION, tools="broken")]),
    ("session_agents", [{"name": "a"}]),
])
def test_invalid_agent_sections(tmp_path, field, bad, version):
    from ayder_cli.core.session import SessionError

    if isinstance(bad, list) and field == "agent_contexts":
        bad = [in_version(version, record) for record in bad]
    path = session_file(tmp_path, version, **{field: bad})
    original = path.read_bytes()
    with pytest.raises(SessionError, match=field):
        load_session(path.stem, tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("beyond", [None, 0, 1, 1_000_000])
def test_a_size_below_nothing_refuses_resume(tmp_path, beyond):
    """What a request has beside its messages can be less than nothing, for a driver that needs
    fewer characters than their JSON, but not less than the messages have (R10). ``beyond`` is by
    how much, and None a driver that saves 20. Baseline regression: ``[1]`` and ``[1000000]``,
    which are refused. Preservation: ``[None]`` and ``[0]``, which load."""
    from ayder_cli.agents.contexts import LiveContext
    from ayder_cli.context.facts import Usage
    from ayder_cli.core.session import SessionError
    from ayder_cli.providers.base import rendered_chars

    talk = conversation(AGENT_RECORD["messages"])
    plain = rendered_chars(talk.snapshot.view())
    assert talk.measure(Usage(100, 5, None, None, None, request_chars=100), 100, talk.revision)
    added = -20 if beyond is None else -plain - beyond
    path = session_file(tmp_path, 2, agent_contexts=[
        {**talk.capture(), "id": "1234-abcd", "names": ["a"], "branch": None, "added_chars": added}
    ])
    original = path.read_bytes()
    if beyond:
        with pytest.raises(SessionError, match=r"agent_contexts\[0\]\.added_chars"):
            load_session(path.stem, tmp_path)
    else:
        [kept] = load_session(path.stem, tmp_path).agent_contexts
        assert LiveContext(kept).tokens == f"~{plain + added}"
    assert path.read_bytes() == original


@pytest.mark.parametrize("damage", [
    {"checkpoint": 7}, {"requests": [[0]]}, {"measurement": {"prompt_tokens": 1}}, {"skill_loads": [[9, "a", 0, 1]]},
    {"progress": None}, {"target": 7},
], ids=lambda damage: next(iter(damage)))
@pytest.mark.parametrize("whose", ["main", "agent"])
def test_damaged_conversation_refuses_resume(tmp_path, damage, whose):
    """New interface: it is named when the file is read, and the file stays as it is."""
    from ayder_cli.core.session import SessionError

    record = in_version(2, {**AGENT_RECORD, "names": ["a"]}) | damage
    extra = {"agent_contexts": [record]} if whose == "agent" else {
        key: value for key, value in record.items() if key not in ("id", "names", "branch")
    }
    path = session_file(tmp_path, 2, **extra)
    original = path.read_bytes()
    with pytest.raises(SessionError, match="messages cannot be restored"):
        load_session(path.stem, tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("version", [1, 2])
def test_unknown_agent_record_key(tmp_path, version):
    record = in_version(version, dict(AGENT_RECORD, future=1, scratch_dir="/bad"))
    path = session_file(
        tmp_path, version, agent_contexts=[record],
        session_agents=[dict(DEFINITION, provider="gone", future=1)],
    )
    data = load_session(path.stem, tmp_path)
    assert getattr(data, "session_agents", [])
    assert data.session_agents[0].provider == "gone"
    assert data.agent_contexts[0].names == {"a", "b"}
    assert data.agent_contexts[0].scratch_dir is None


def test_empty_resume_does_not_overwrite(tmp_path):
    from ayder_cli.core.session import persist_and_announce

    path = session_file(tmp_path, agent_contexts=[AGENT_RECORD])
    original = path.read_bytes()
    assert persist_and_announce(conversation(_msgs()[:1]), root=tmp_path, session_id=path.stem) is None
    assert path.read_bytes() == original


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("bad", [7, "bad/name"])
def test_invalid_last_agent_refuses_resume(tmp_path, bad, version):
    from ayder_cli.core.session import SessionError

    record = in_version(version, dict(AGENT_RECORD, last_agent=bad))
    path = session_file(tmp_path, version, agent_contexts=[record])
    original = path.read_bytes()
    with pytest.raises(SessionError, match="last_agent"):
        load_session(path.stem, tmp_path)
    assert path.read_bytes() == original
