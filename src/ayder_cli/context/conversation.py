"""One conversation: every message since it began, and the part of them the model is sent.

Messages are only ever appended, so a message keeps its index for good. What the model is sent,
the view, is derived from them: the system prompt, the checkpoint that stands for the messages it
covers, and the messages after those. The caller says which part of a message is a request or a
skill's text; this module knows no format of either.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, NamedTuple

from .facts import Stop, Usage

Message = dict[str, Any]
Span = tuple[int, int]  # of a message's content
Target = tuple[str, str]  # a profile's name and its model

# What the model reads in the checkpoint message.
_SUMMARY = "[Summary of the conversation up to here]\n\n{}"
_SKILLS = "[Skills loaded before the summary, still active]"
_REQUEST = "[The user's current request, word for word]\n\n{}"
_INACTIVE = "Skill '{}' is not active: its text does not fit in the context."


class Stage(Enum):
    """How far the turn of the latest request is."""

    PENDING = "pending"  # the server has not accepted it yet
    ACCEPTED = "accepted"  # answered at least once, and the turn goes on
    CLOSED = "closed"


@dataclass(frozen=True)
class SkillText:
    """The part of a message that is the text of the skill it loads."""

    name: str
    start: int
    end: int


@dataclass(frozen=True)
class Skill:
    """An active skill: the message that loaded it and its text as it was then."""

    index: int
    name: str
    text: str


class Unit(NamedTuple):
    """Raw messages that are folded together: one, or a batch of calls with its results."""

    start: int
    end: int


@dataclass(frozen=True)
class Checkpoint:
    """The one message that stands for the first ``covered`` messages. Its text stays as it is
    between two folds, unless a skill in it is unloaded."""

    text: str
    covered: int
    summary: str
    summary_usage: Usage | None = None  # None: no model wrote it
    pinned: int | None = None  # the request it carries word for word


def _nothing() -> Mapping[int, Any]:
    return MappingProxyType({})


@dataclass(frozen=True)
class Snapshot:
    """A conversation at one moment. It never changes, and hands out copies of its messages."""

    _raw: tuple[Message, ...] = ()
    system: str | None = None
    target: Target | None = None
    requests: Mapping[int, Span] = field(default_factory=_nothing)
    latest: int | None = None
    stage: Stage = Stage.CLOSED
    loads: Mapping[int, SkillText] = field(default_factory=_nothing)
    unloads: tuple[tuple[int, str], ...] = ()  # each reaches the loads before its index
    excluded: frozenset[int] = frozenset()  # requests the server refused, or the user took back
    deactivated: frozenset[int] = frozenset()  # loads whose text does not fit
    cancelled: frozenset[int] = frozenset()  # loads whose command the user took back
    checkpoint: Checkpoint | None = None

    def __len__(self) -> int:
        return len(self._raw)

    @property
    def covered(self) -> int:
        return self.checkpoint.covered if self.checkpoint else 0

    @property
    def open_request(self) -> int | None:
        """The index of the request whose turn goes on."""
        return None if self.stage is Stage.CLOSED else self.latest

    def read(self, start: int = 0) -> list[tuple[int, Message]]:
        """The raw messages from ``start`` on, each with its index."""
        return [(i, _copy(self._raw[i])) for i in range(start, len(self._raw))]

    def view(self, end: int | None = None) -> list[Message]:
        """What the model is sent, up to the message before ``end``."""
        end = len(self._raw) if end is None else end
        tail = (self._shown(i) for i in range(self.covered, end) if i not in self.excluded)
        return [*self._head(), *tail]

    def skills(self) -> list[Skill]:
        """The active skills, in the order they were loaded."""
        newest = {
            load.name: i
            for i, load in sorted(self.loads.items())
            if i not in self.excluded and i not in self.deactivated
        }
        return [
            Skill(i, name, self._text(i, self.loads[i].start, self.loads[i].end))
            for name, i in sorted(newest.items(), key=lambda item: item[1])
            if not any(gone == name and at > i for at, gone in self.unloads)
        ]

    def request_text(self, index: int) -> str:
        return self._text(index, *self.requests[index])

    def units(self) -> list[Unit]:
        """The settled units after the checkpoint. The list ends before a batch that still waits
        for a result."""
        units: list[Unit] = []
        i = self.covered
        while i < len(self._raw):
            end = i + 1
            waiting = {call["id"] for call in self._raw[i].get("tool_calls") or ()}
            while waiting and end < len(self._raw) and self._raw[end]["role"] == "tool":
                waiting.discard(self._raw[end]["tool_call_id"])
                end += 1
            if waiting and end == len(self._raw):
                break
            if i not in self.excluded:
                units.append(Unit(i, end))
            i = end
        return units

    def folded(self, covered: int, summary: str, usage: Usage | None = None) -> Snapshot:
        """This conversation with ``summary`` in place of the messages before ``covered``."""
        request = self.open_request
        pinned = request if request is not None and request < covered else None
        return self._frozen(Checkpoint("", covered, summary, usage, pinned))

    def _frozen(self, checkpoint: Checkpoint) -> Snapshot:
        """This conversation with ``checkpoint``, its text written anew from what it holds."""
        parts = [_SUMMARY.format(checkpoint.summary)]
        skills = [skill.text for skill in self.skills() if skill.index < checkpoint.covered]
        if skills:
            parts += [_SKILLS, *skills]
        if checkpoint.pinned is not None:
            parts.append(_REQUEST.format(self.request_text(checkpoint.pinned)))
        return replace(self, checkpoint=replace(checkpoint, text="\n\n".join(parts)))

    def _head(self) -> list[Message]:
        head = [{"role": "system", "content": self.system}] if self.system else []
        if self.checkpoint:
            head.append({"role": "user", "content": self.checkpoint.text})
        return head

    def _shown(self, index: int) -> Message:
        """A message as the model sees it. Its role and its call's id stay."""
        message = _copy(self._raw[index])
        if index in self.deactivated:
            keeps_command = index in self.requests and index not in self.cancelled
            message["content"] = (
                self.request_text(index)
                if keeps_command
                else _INACTIVE.format(self.loads[index].name)
            )
        elif index in self.cancelled:
            message["content"] = self._text(index, self.loads[index].start, self.loads[index].end)
        return message

    def _text(self, index: int, start: int, end: int) -> str:
        return self._raw[index]["content"][start:end]


class Conversation:
    """The owner of one conversation. Whoever changes it does so here, on one thread; a snapshot
    can be read on any."""

    def __init__(self, system: str | None = None, target: Target | None = None) -> None:
        self._now = Snapshot(system=system, target=target)
        self._revision = 0

    @property
    def snapshot(self) -> Snapshot:
        return self._now

    @property
    def revision(self) -> int:
        """Rises when the conversation is cleared or changes its model: what was measured or
        summarized before that no longer belongs to it."""
        return self._revision

    def append(
        self,
        message: Message,
        *,
        request: Span | None = None,
        load: SkillText | None = None,
        unloads: Iterable[str] = (),
    ) -> int:
        """Add a message and return its index. ``request`` is the part of it that the user asks
        for, which opens a turn; ``load`` the text of a skill it loads; ``unloads`` the skills
        that end with it, whatever it says about them."""
        now, index = self._now, len(self._now)
        changes: dict[str, Any] = {"_raw": (*now._raw, _copy(message))}
        if request:
            changes["requests"] = MappingProxyType({**now.requests, index: request})
            changes |= {"latest": index, "stage": Stage.PENDING}
        if load:
            changes["loads"] = MappingProxyType({**now.loads, index: load})
        self._set(**changes)
        self.unload(unloads, index)
        return index

    def set_system(self, text: str | None) -> None:
        self._set(system=text)

    def unload(self, names: Iterable[str], index: int | None = None) -> None:
        """End these skills. One that the checkpoint carries leaves it at once."""
        at = len(self._now) if index is None else index
        if gone := tuple((at, name) for name in names):
            self._set(unloads=(*self._now.unloads, *gone))
            self._refreeze()

    def deactivate(self, indices: Iterable[int]) -> None:
        """Take the skills these messages loaded out of the view: their text does not fit."""
        self._set(deactivated=self._now.deactivated | frozenset(indices))
        self._refreeze()

    def accept_request(self) -> None:
        """The server answered the open turn."""
        if self._now.stage is Stage.PENDING:
            self._set(stage=Stage.ACCEPTED)

    def close_request(self) -> None:
        self._set(stage=Stage.CLOSED)

    def exclude_request(self) -> None:
        """Leave the pending request out of the view, a skill in the same message included."""
        self._drop_request(whole=True)

    def abandon_request(self) -> None:
        """The user took the pending request back. A skill in the same message stays."""
        self._drop_request(whole=self._now.latest not in self._now.loads)

    def install(self, checkpoint: Checkpoint) -> None:
        self._set(checkpoint=checkpoint)

    def refresh(self) -> None:
        """Drop a request the checkpoint still carries although its turn is over. Only a fold
        does this: until then the text stays as the server has it cached."""
        held = self._now.checkpoint
        if held and held.pinned is not None and held.pinned != self._now.open_request:
            self._now = self._now._frozen(replace(held, pinned=None))

    def clear(self, system: str | None = None) -> None:
        """Start anew, for the same model."""
        self._now = Snapshot(system=system, target=self._now.target)
        self._revision += 1

    def retarget(self, target: Target) -> bool:
        """Go on with another model. False when it is the one in use."""
        if target == self._now.target:
            return False
        self._set(target=target)
        self._revision += 1
        return True

    def capture(self) -> dict[str, Any]:
        """Everything a session file has to keep, as JSON values. The system prompt is not part
        of it: a resumed session builds its own."""
        now = self._now
        held = now.checkpoint
        return {
            "messages": [message for _, message in now.read()],
            "requests": [[i, *span] for i, span in now.requests.items()],
            "latest_request": now.latest,
            "skill_loads": [[i, s.name, s.start, s.end] for i, s in now.loads.items()],
            "skill_unloads": [list(unload) for unload in now.unloads],
            "excluded_indices": sorted(now.excluded),
            "deactivated_skill_indices": sorted(now.deactivated),
            "cancelled_command_indices": sorted(now.cancelled),
            "checkpoint": held
            and {**asdict(held), "summary_usage": _usage_out(held.summary_usage)},
            "target": now.target and list(now.target),
        }

    @classmethod
    def restore(cls, saved: Mapping[str, Any], system: str | None = None) -> Conversation:
        """The conversation ``capture`` described. No turn of it is open."""
        held, target = saved["checkpoint"], saved["target"]
        conversation = cls(system)
        conversation._set(
            _raw=tuple(_copy(message) for message in saved["messages"]),
            target=target and (target[0], target[1]),
            requests=MappingProxyType({i: (start, end) for i, start, end in saved["requests"]}),
            latest=saved["latest_request"],
            loads=MappingProxyType({i: SkillText(*load) for i, *load in saved["skill_loads"]}),
            unloads=tuple((i, name) for i, name in saved["skill_unloads"]),
            excluded=frozenset(saved["excluded_indices"]),
            deactivated=frozenset(saved["deactivated_skill_indices"]),
            cancelled=frozenset(saved["cancelled_command_indices"]),
            checkpoint=held
            and Checkpoint(**{**held, "summary_usage": _usage_in(held["summary_usage"])}),
        )
        return conversation

    def _set(self, **changes: Any) -> None:
        self._now = replace(self._now, **changes)

    def _refreeze(self) -> None:
        if self._now.checkpoint:
            self._now = self._now._frozen(self._now.checkpoint)

    def _drop_request(self, *, whole: bool) -> None:
        now = self._now
        if now.stage is not Stage.PENDING or now.latest is None:
            return
        gone = "excluded" if whole else "cancelled"
        self._set(
            **{gone: getattr(now, gone) | {now.latest}}, latest=None, stage=Stage.CLOSED
        )


def _copy(value: Any) -> Any:
    """A copy of JSON-like data that shares no container with it."""
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def _usage_out(usage: Usage | None) -> dict[str, Any] | None:
    return {**asdict(usage), "stop": usage.stop and usage.stop.value} if usage else None


def _usage_in(saved: Mapping[str, Any] | None) -> Usage | None:
    return Usage(**{**saved, "stop": saved["stop"] and Stop(saved["stop"])}) if saved else None
