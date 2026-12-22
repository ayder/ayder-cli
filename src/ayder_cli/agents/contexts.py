"""Preserved agent conversations owned by one session registry."""

import asyncio
import json
import re
import shutil
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from ayder_cli.agents.definition import AGENT_NAME, AgentDefinition
from ayder_cli.agents.worktree import Checkout
from ayder_cli.context.budget import Budget
from ayder_cli.context.conversation import Conversation, Message
from ayder_cli.core.context import _owned_private_dir, new_scratch_dir
from ayder_cli.core.skills import conversation_of
from ayder_cli.providers.base import rendered_chars


@dataclass
class AgentContext:
    id: str
    names: set[str]
    branch: str | None
    scratch_dir: Path | None
    conversation: Conversation = field(default_factory=Conversation)
    last_agent: str | None = None
    # The view that the agent's driver counted last, and what it came to beside the JSON of the
    # messages. See ``count``.
    counted: tuple[list[Message], int] = field(default_factory=lambda: ([], 0))

    def count(self, view: list[Message], chars: object) -> None:
        """Take in how long the driver at work says a request with ``view`` is. The sizes shown
        and the session file go by it later, so they need no driver. A plugin's may say anything,
        and None where it fails: only a length counts."""
        if type(chars) is int and chars >= 0:
            self.counted = view, chars - rendered_chars(view)
        else:
            self.counted = [], 0

    @property
    def added_chars(self) -> int:
        """What a request has beside the JSON of the messages, such as the agent's tools: less
        than nothing where its driver needs fewer characters. It holds for the view that was
        counted. For any other, which a compaction or a message makes, nothing is known: 0."""
        view, added = self.counted
        return added if view == self.conversation.snapshot.view() else 0

    def copy(self) -> "AgentContext":
        """What there is now, for the session file."""
        return replace(self, names=set(self.names), conversation=self.conversation.copy())

    def to_record(self) -> dict:
        """Keep the session schema independent of filesystem and runner state."""
        return {
            "id": self.id,
            "names": sorted(self.names),
            "branch": self.branch,
            **self.conversation.capture(),
            **({"last_agent": self.last_agent} if self.last_agent else {}),
            **({"added_chars": added} if (added := self.added_chars) else {}),
        }

    def restore_scratch(self, parent: Path | None) -> None:
        """Derive a child from a validated id and the runtime's resolved parent."""
        self.scratch_dir = None
        if parent is None or not re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", self.id):
            return
        child = parent / self.id
        try:
            if not _owned_private_dir(parent):
                return
            try:
                child.mkdir(mode=0o700)
            except FileExistsError:
                if not _owned_private_dir(child):
                    # Leave an obstruction untouched and isolate this session.
                    self.scratch_dir = new_scratch_dir(parent, parent=parent, label=self.id)
                    return
            self.scratch_dir = child
        except OSError:
            pass  # Scratch is optional, as on a fresh dispatch.

    def remove_scratch(self, parent: Path | None) -> None:
        """Only remove our real, direct child of the session scratch directory."""
        path = self.scratch_dir
        if (
            parent is None or path is None or path.parent != parent
            or not re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", self.id)
            or not re.fullmatch(rf"{self.id}(?:-[0-9a-f]{{6}})?", path.name)
        ):
            return
        try:
            if (
                _owned_private_dir(parent)
                and parent.resolve() == parent
                and _owned_private_dir(path)
            ):
                shutil.rmtree(path)
        except FileNotFoundError:
            pass  # A tool may already have removed the directory.

    def summary(self, run_id: int | None) -> dict:
        """Measure the full history, folded or not."""
        messages = self.conversation.snapshot.messages()
        encoded = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        return {
            "id": self.id,
            "branch": self.branch,
            "message_count": len(messages),
            "characters": len(encoded),
            "run_id": run_id,
        }


@dataclass
class LiveContext:
    """Loop-local coordination and prompt comparison, never session data."""

    history: AgentContext
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    prompt_inputs: tuple | None = None
    identity: object = field(default_factory=object)
    creation_commit: str | None = None
    setting_up: str | None = None
    restored_branch: bool = False
    checkout: Checkout | None = None

    @property
    def tokens(self) -> str:
        """The size of the conversation for the model it was last used with, as the status bar
        shows it: ``~`` before an estimate, and a dash before the first count."""

        added = self.history.added_chars
        used, estimated = Budget(
            self.history.conversation, lambda view: rendered_chars(view) + added
        ).used()
        return "—" if used is None else f"{'~' if estimated else ''}{used:,}"


def new_context(
    existing: dict[str, LiveContext], name: str, branch: str | None, parent: Path | None
) -> AgentContext:
    """Reserve a fresh short id and a private child of the session scratch."""
    while True:
        raw = uuid.uuid4().hex[:8]
        key = f"{raw[:4]}-{raw[4:]}"
        if key in existing:
            continue
        scratch = None
        try:
            if parent is not None and _owned_private_dir(parent):
                (parent / key).mkdir(mode=0o700)
                scratch = parent / key
        except FileExistsError:
            continue
        except OSError:
            pass  # As for a temp run, scratch is optional.
        return AgentContext(key, {name}, branch, scratch)


def _records(data: dict, section: str) -> list[dict]:
    records = data.get(section, [])
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ValueError(f"{section} must be an array of records")
    return records


def _valid_name(name: object) -> bool:
    return isinstance(name, str) and AGENT_NAME.fullmatch(name) is not None


def load_conversation(record: dict, version: object, label: str = "") -> Conversation:
    """A saved conversation, the main one or an agent's. Version 1 kept its messages alone."""
    messages = record.get("messages")
    if not isinstance(messages, list) or not all(
        isinstance(message, dict)
        and message.get("role") in ("system", "assistant", "user", "tool")
        for message in messages
    ):
        raise ValueError(f"{label}messages must be an array of messages")
    if version == 1:
        return conversation_of(messages)
    try:
        conversation = Conversation.restore(record)
        now = conversation.snapshot
        now.view(), now.skills()  # a damaged file fails here and not in every turn
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as exc:
        raise ValueError(f"{label}messages cannot be restored: {exc!r}") from exc
    return conversation


def load_contexts(data: dict) -> list[AgentContext]:
    """Read known fields only. Scratch is derived later from a trusted parent."""
    contexts: dict[str, AgentContext] = {}
    branches: dict[str, str] = {}
    for index, record in enumerate(_records(data, "agent_contexts")):
        label = f"agent_contexts[{index}]"
        key = record.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", key):
            raise ValueError(f"{label}.id is invalid")
        if key in contexts:
            raise ValueError(f"{label}.id is duplicated")
        names = record.get("names")
        if (
            not isinstance(names, list) or not names
            or not all(_valid_name(name) for name in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError(f"{label}.names must contain distinct agent names")
        branch = record.get("branch")
        if branch is not None and (not isinstance(branch, str) or not branch.strip()):
            raise ValueError(f"{label}.branch must be a branch name or null")
        if branch is not None:
            branch = branch.strip()
            if branch in branches:
                raise ValueError(
                    f"{label}.branch {branch} is shared by {branches[branch]} and {key}"
                )
            branches[branch] = key
        conversation = load_conversation(record, data.get("schema_version", 1), f"{label}.")
        last_agent = record.get("last_agent")
        if "last_agent" in record and not _valid_name(last_agent):
            raise ValueError(f"{label}.last_agent is invalid")
        added = record.get("added_chars", 0)
        if type(added) is not int:
            raise ValueError(f"{label}.added_chars must be a whole number")
        view = conversation.snapshot.view()
        if rendered_chars(view) + added < 0:
            raise ValueError(f"{label}.added_chars takes away more than the messages have")
        contexts[key] = AgentContext(
            key, set(names), branch, None, conversation, last_agent, (view, added)
        )
    return list(contexts.values())


def definition_record(item: AgentDefinition) -> dict:
    """Omitted overrides inherit from the profile, even after a resume."""
    fields = item.model_dump(mode="json", exclude_unset=True)
    fields["system_prompt"] = item.system_prompt
    return fields


def load_definitions(data: dict) -> list[AgentDefinition]:
    """A missing profile is a live catalog problem, not a corrupt record."""
    items: dict[str, AgentDefinition] = {}
    for index, record in enumerate(_records(data, "session_agents")):
        label = f"session_agents[{index}]"
        name = record.get("name")
        if not _valid_name(name) or name in items:
            raise ValueError(f"{label}.name is invalid or duplicated")
        if "system_prompt" not in record:
            raise ValueError(f"{label}.system_prompt is missing")
        fields = {k: v for k, v in record.items() if k in AgentDefinition.model_fields}
        item = AgentDefinition.from_fields(label, **fields)
        items[item.name] = item
    return list(items.values())
