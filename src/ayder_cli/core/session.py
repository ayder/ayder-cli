"""Save and restore TUI chat sessions under .ayder/sessions/.

A session file stores the conversation verbatim (including the system prompt
and all tool calls/results), what the model is sent of it (its checkpoint, what
is left out) and the settings needed to resume it without any CLI flags. A
version 1 file has the messages alone. Ids are short `xxxx-xxxx` hex strings;
resume matches by exact id or unique prefix.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ayder_cli.agents.contexts import (
    AgentContext,
    definition_record,
    load_contexts,
    load_conversation,
    load_definitions,
)
from ayder_cli.agents.definition import AgentDefinition
from ayder_cli.context.conversation import Conversation


class SessionError(Exception):
    """Base error for session save/load problems."""


class SessionNotFound(SessionError):
    """No saved session matches the given id or prefix."""


class SessionAmbiguous(SessionError):
    """More than one saved session matches the given prefix."""


@dataclass(frozen=True)
class SessionData:
    session_id: str
    conversation: Conversation
    model: str | None
    safe_mode: bool
    permissions: set[str]
    created_at: str
    updated_at: str
    path: Path
    system_prompt_override: str | None = None
    provider: str | None = None
    scratch_dir: str | None = None
    agent_contexts: list[AgentContext] = field(default_factory=list)
    session_agents: list[AgentDefinition] = field(default_factory=list)
    added_directories: tuple[Path, ...] = ()


def sessions_dir(root: Path | None = None) -> Path:
    """Return <root>/.ayder/sessions (root defaults to cwd)."""
    base = root if root is not None else Path.cwd()
    return base / ".ayder" / "sessions"


def new_session_id(root: Path | None = None) -> str:
    """Generate a collision-free 'xxxx-xxxx' id within the sessions dir."""
    directory = sessions_dir(root)
    while True:
        raw = uuid.uuid4().hex[:8]
        sid = f"{raw[:4]}-{raw[4:]}"
        if not (directory / f"{sid}.json").exists():
            return sid


def list_sessions(root: Path | None = None) -> list[str]:
    """Return saved session ids (filename stems), sorted."""
    directory = sessions_dir(root)
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.json"))


def save_session(
    conversation: Conversation,
    *,
    root: Path | None = None,
    session_id: str | None = None,
    model: str | None = None,
    safe_mode: bool = False,
    permissions: set[str] | None = None,
    system_prompt_override: str | None = None,
    provider: str | None = None,
    scratch_dir: Path | str | None = None,
    agent_contexts: list[AgentContext] | None = None,
    session_agents: list[AgentDefinition] | None = None,
    added_directories: tuple[Path, ...] = (),
) -> str:
    """Write *conversation* + settings to .ayder/sessions/<id>.json; return the id.

    Reusing an existing *session_id* updates that file in place, preserving its
    original ``created_at`` and bumping ``updated_at``.
    """
    directory = sessions_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    if session_id is None:
        session_id = new_session_id(root)
    path = directory / f"{session_id}.json"

    now = datetime.now().isoformat()
    created_at = now
    if path.exists():
        try:
            created_at = json.loads(path.read_text(encoding="utf-8")).get(
                "created_at", now
            )
        except (OSError, json.JSONDecodeError):
            created_at = now

    base = root if root is not None else Path.cwd()
    payload = {
        "schema_version": 2,
        "session_id": session_id,
        "created_at": created_at,
        "updated_at": now,
        "provider": provider,
        "model": model,
        "safe_mode": bool(safe_mode),
        "permissions": sorted(permissions) if permissions else [],
        "system_prompt_override": system_prompt_override,
        "cwd": str(base.resolve()),
        "scratch_dir": str(scratch_dir) if scratch_dir else None,
        "message_count": len(conversation.snapshot),
        **conversation.capture(),
    }
    if added_directories:
        payload["added_directories"] = [str(path) for path in added_directories]
    if agent_contexts:
        payload["agent_contexts"] = [ctx.to_record() for ctx in agent_contexts]
    if session_agents:
        payload["session_agents"] = [definition_record(item) for item in session_agents]
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return session_id


def resolve_session_id(token: str, root: Path | None = None) -> str:
    """Resolve *token* to a full session id by exact match or unique prefix.

    Matching ignores dashes and case. Raises SessionNotFound / SessionAmbiguous.
    """
    norm = token.strip().lower().replace("-", "")
    ids = list_sessions(root)
    for sid in ids:
        if sid.lower().replace("-", "") == norm:
            return sid
    matches = [sid for sid in ids if sid.lower().replace("-", "").startswith(norm)]
    if len(matches) == 1:
        return matches[0]
    available = ", ".join(ids) if ids else "(none)"
    if not matches:
        raise SessionNotFound(
            f"no session matching '{token}'. Available: {available}"
        )
    raise SessionAmbiguous(
        f"'{token}' matches multiple sessions: {', '.join(matches)}"
    )


def load_session(token: str, root: Path | None = None) -> SessionData:
    """Resolve *token* and load the session file into a SessionData."""
    sid = resolve_session_id(token, root)
    path = sessions_dir(root) / f"{sid}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionError(f"could not read session {sid}: {exc}") from exc
    if not isinstance(data, dict):
        raise SessionError(f"session {sid} must be an object")
    directories = data.get("added_directories", [])
    if not isinstance(directories, list) or not all(
        isinstance(item, str) and "\0" not in item and Path(item).is_absolute()
        for item in directories
    ):
        raise SessionError(
            f"invalid session {sid}: added_directories must be a list of absolute paths"
        )
    try:
        conversation = load_conversation(data, data.get("schema_version", 1))
        contexts = load_contexts(data)
        agents = load_definitions(data)
    except ValueError as exc:
        raise SessionError(f"invalid session {sid}: {exc}") from exc
    return SessionData(
        agent_contexts=contexts,
        session_agents=agents,
        session_id=data.get("session_id", sid),
        conversation=conversation,
        model=data.get("model"),
        safe_mode=bool(data.get("safe_mode", False)),
        permissions=set(data.get("permissions", [])),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
        path=path,
        system_prompt_override=data.get("system_prompt_override"),
        provider=data.get("provider"),
        scratch_dir=data.get("scratch_dir"),
        added_directories=tuple(Path(item) for item in directories),
    )


def should_save_session(
    conversation: Conversation,
    *,
    agent_contexts: list[AgentContext] | None = None,
    session_agents: list[AgentDefinition] | None = None,
) -> bool:
    """Keep sessions with a user turn, a conversation or a session agent."""
    return bool(agent_contexts or session_agents) or any(
        m.get("role") == "user" for m in conversation.snapshot.messages()
    )


def resume_hint(session_id: str) -> str:
    """The exit message telling the user how to resume the saved session."""
    return f"Session saved. Resume with:\n  ayder --resume {session_id}"


def persist_and_announce(
    conversation: Conversation,
    *,
    root: Path | None = None,
    session_id: str | None = None,
    model: str | None = None,
    safe_mode: bool = False,
    permissions: set[str] | None = None,
    system_prompt_override: str | None = None,
    provider: str | None = None,
    scratch_dir: Path | str | None = None,
    agent_contexts: list[AgentContext] | None = None,
    session_agents: list[AgentDefinition] | None = None,
    added_directories: tuple[Path, ...] = (),
    out=print,
) -> str | None:
    """Save the session on exit and print the resume hint.

    Returns the session id, or None when there is nothing worth saving.
    """
    if not should_save_session(
        conversation, agent_contexts=agent_contexts, session_agents=session_agents
    ):
        # Nothing to resume from an empty conversation — don't write a useless
        # file, but don't exit silently either (the user expects feedback).
        out("No conversation to save this session.")
        return None
    sid = save_session(
        conversation,
        root=root,
        session_id=session_id,
        model=model,
        safe_mode=safe_mode,
        permissions=permissions,
        system_prompt_override=system_prompt_override,
        provider=provider,
        scratch_dir=scratch_dir,
        added_directories=added_directories,
        agent_contexts=agent_contexts,
        session_agents=session_agents,
    )
    out(resume_hint(sid))
    return sid


def messages_to_replay_items(messages: list[dict]) -> list[tuple[str, str]]:
    """Map saved messages to ('user'|'assistant', text) pairs for replay.

    Skips the system prompt, tool messages, and empty (tool-call-only) turns.
    """
    items: list[tuple[str, str]] = []
    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, str) and content.strip():
            items.append((role, content))
    return items
