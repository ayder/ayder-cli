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
from fractions import Fraction
from types import MappingProxyType
from typing import Any, NamedTuple, TypeGuard

from .facts import ContextOverflow, Limits, Stop, Usage

Message = dict[str, Any]
Span = tuple[int, int]  # of a message's content
Target = tuple[str, str]  # a profile's name and its model
Limited = tuple[int | None, int | None]  # the window and the ceiling at the last decision

LOADED = "loaded by the server"  # the source of a window the server loaded the model with

# What the model reads in the checkpoint message.
_SUMMARY = "[Summary of the conversation up to here]\n\n{}"
_SKILLS = "[Skills loaded before the summary, still active]"
_REQUEST = "[The user's current request, word for word]\n\n{}"
_INACTIVE = "Skill '{}' is not active: its text does not fit in the context."
_QUOTED_SKILL = "[Skill '{}']"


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
    number: int = 1  # of the compaction it is from


@dataclass(frozen=True)
class Measurement:
    """The tokens the server counted for a request of so many rendered characters."""

    prompt_tokens: int
    request_chars: int
    target: Target | None  # who counted
    estimated: bool = False  # it is not the model in use, or not this session


@dataclass(frozen=True)
class Served:
    """The limits named for the model in use, each kept apart from the others."""

    refusal: int | None = None  # the window a refusal named
    loaded: int | None = None  # the window the server loaded the model with
    reported: int | None = None  # any other window it reports
    reported_by: str | None = None
    max_input: int | None = None


@dataclass(frozen=True)
class Progress:
    """What the automatic folds go by. A refused turn gets back the one from before it.

    Whether a fold brought anything is told by rendered characters where it can be: a new count
    of the same text by the server is no progress.
    """

    largest_reply: int = 0  # in tokens, since the last fold
    requests_since_compaction: int = 0
    last_compacted_size: Fraction | None = None  # in tokens, when the last fold was complete
    last_compacted_fixed_chars: int | None = None
    room_suppressed: bool = False  # no fold for the room of a reply
    room_suppressed_fixed_chars: int | None = None
    hard_failed_key: tuple[int, int] | None = None  # covered messages and fixed characters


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
    measured: Measurement | None = None
    # The prompt of the last reply, as long as the next request goes on from it.
    counted: int | None = None
    served: Served = Served()
    progress: Progress = Progress()
    limits_seen: Limited = (None, None)
    # What a fold replaced that took in the pending request: a refusal brings it back.
    replaced: tuple[Checkpoint | None, Progress] | None = None

    def __len__(self) -> int:
        return len(self._raw)

    def follows(self, earlier: Snapshot) -> bool:
        """Whether this is the conversation of ``earlier``, with or without more messages. A
        conversation loses its messages only all at once."""
        last = len(earlier) - 1
        return last < 0 or (last < len(self) and self._raw[last] is earlier._raw[last])

    @property
    def covered(self) -> int:
        return self.checkpoint.covered if self.checkpoint else 0

    @property
    def compactions(self) -> int:
        """How many there were."""
        return self.checkpoint.number if self.checkpoint else 0

    @property
    def open_request(self) -> int | None:
        """The index of the request whose turn goes on."""
        return None if self.stage is Stage.CLOSED else self.latest

    @property
    def pending(self) -> int | None:
        """The index of the request the server has not accepted yet."""
        return self.latest if self.stage is Stage.PENDING else None

    def read(self, start: int = 0) -> list[tuple[int, Message]]:
        """The raw messages from ``start`` on, each with its index."""
        return [(i, _copy(self._raw[i])) for i in range(start, len(self._raw))]

    def messages(self) -> list[Message]:
        """The whole conversation, the system prompt first."""
        return [*self._system(), *(message for _, message in self.read())]

    def view(self, end: int | None = None) -> list[Message]:
        """What the model is sent, up to the message before ``end``."""
        end = len(self._raw) if end is None else end
        return [*self._system(), *self._covering(), *self._between(self.covered, end)]

    def alone(self, start: int, end: int) -> list[Message]:
        """The messages from ``start`` to before ``end`` with what they cannot be without: the
        system prompt and the skills loaded before them, and no checkpoint."""
        before = [skill.text for skill in self.skills() if skill.index < start]
        return [*self._system(), *_joined(before), *self._between(start, end)]

    def quoted(self, end: int) -> list[Message]:
        """The messages between the checkpoint and ``end``, for one that covers them and holds
        them word for word. It carries the text of the active skills anyway, so that is left
        out."""
        messages = {i: self._shown(i) for i in range(self.covered, end) if i not in self.excluded}
        for skill in self.skills():
            if message := messages.get(skill.index):
                before, _, after = message["content"].partition(skill.text)
                message["content"] = before + _QUOTED_SKILL.format(skill.name) + after
        return list(messages.values())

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

    def fixed(self) -> list[Message]:
        """What no fold takes out of the next request: the system prompt, the active skills and
        the open request, each once."""
        texts = [skill.text for skill in self.skills()]
        if self.open_request is not None:
            texts.append(self.request_text(self.open_request))
        return self._system() + _joined(texts)

    def prefix(self, *more: str, request: bool = True) -> list[Message]:
        """What every request from here on carries: the system prompt, the checkpoint, the skills
        loaded after it and, with ``request``, the one being worked on, with ``more`` beside
        them. A request the server has not accepted yet is not part of it, nor is a skill in the
        same message."""
        texts = [
            skill.text
            for skill in self.skills()
            if skill.index >= self.covered and skill.index != self.pending
        ]
        asked = self.latest if request and self.stage is Stage.ACCEPTED else None
        if asked is not None and asked >= self.covered:
            texts.append(self.request_text(asked))
        return self._system() + self._covering() + _joined([*texts, *more])

    def units(self) -> list[Unit]:
        """The settled units after the checkpoint. The list ends before a batch that still waits
        for a result. What stands between a call and its result is part of their unit, and a
        result without a call goes with the message beside it."""
        units: list[Unit] = []
        waiting: list[str] = []
        start, begun = self.covered, False
        for i in range(self.covered, len(self._raw)):
            message = self._raw[i]
            if message["role"] == "tool":
                waiting = [call for call in waiting if call != message.get("tool_call_id")]
                continue
            if begun and not waiting:
                units.append(Unit(start, i))
                start = i
            begun = True
            waiting += _ids(message.get("tool_calls"))
        if begun and not waiting:
            units.append(Unit(start, len(self._raw)))
        return [unit for unit in units if unit.start not in self.excluded]

    def exchange_start(self, keep: int) -> int:
        """The index at which the newest ``keep`` exchanges after the checkpoint begin. An
        exchange begins with a user message."""
        units = self.units()
        if keep <= 0:
            return units[-1].end if units else self.covered
        starts = [unit.start for unit in units if self._raw[unit.start]["role"] == "user"]
        return starts[-keep] if keep <= len(starts) else self.covered

    def folded(
        self, covered: int, summary: str, usage: Usage | None = None, *, further: bool = False,
        quoted: int | None = None,
    ) -> Snapshot:
        """This conversation with ``summary`` in place of the messages before ``covered``.
        ``further``: by the compaction that wrote the checkpoint there is. ``quoted``: the summary
        there is goes on in this one, with the messages before ``quoted`` word for word."""
        request, held = self.open_request, self.checkpoint
        pinned = request if request is not None and request < covered else None
        if pinned is not None and quoted is not None:
            # A checkpoint pins the open request unless its summary quotes it.
            before = held is not None and pinned < held.covered and held.pinned is None
            if before or self.covered <= pinned < quoted:
                pinned = None
        number = self.compactions + (not further)
        return self._frozen(Checkpoint("", covered, summary, usage, pinned, number))

    def without(self, loads: Iterable[int]) -> Snapshot:
        """This conversation with the skills that these messages loaded inactive."""
        fewer = replace(self, deactivated=self.deactivated | frozenset(loads))
        return fewer._frozen(fewer.checkpoint) if fewer.checkpoint else fewer

    def unstaged(self) -> Snapshot:
        """This conversation without a fold that holds the pending request."""
        if self.replaced is None:
            return self
        held, progress = self.replaced
        before = replace(self, checkpoint=held, progress=progress, replaced=None)
        # A skill may have been unloaded since.
        return before._frozen(held) if held else before

    def _frozen(self, checkpoint: Checkpoint) -> Snapshot:
        """This conversation with ``checkpoint``, its text written anew from what it holds."""
        parts = [_SUMMARY.format(checkpoint.summary)]
        skills = [skill.text for skill in self.skills() if skill.index < checkpoint.covered]
        if skills:
            parts += [_SKILLS, *skills]
        if checkpoint.pinned is not None:
            parts.append(_REQUEST.format(self.request_text(checkpoint.pinned)))
        return replace(self, checkpoint=replace(checkpoint, text="\n\n".join(parts)))

    def _system(self) -> list[Message]:
        return [{"role": "system", "content": self.system}] if self.system else []

    def _covering(self) -> list[Message]:
        return _joined([self.checkpoint.text] if self.checkpoint else [])

    def _between(self, start: int, end: int) -> list[Message]:
        return [self._shown(i) for i in range(start, end) if i not in self.excluded]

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
            changes |= {"latest": index, "stage": Stage.PENDING, "replaced": None}
            changes["progress"] = replace(now.progress, hard_failed_key=None)
        if load:
            changes["loads"] = MappingProxyType({**now.loads, index: load})
        self._set(**changes)
        self.unload(unloads, index)
        return index

    def ask(self, text: str) -> int:
        """Add a prompt that is a request as a whole."""
        return self.append({"role": "user", "content": text}, request=(0, len(text)))

    def note(self, text: str, **changes: Any) -> int:
        """Add a user message that asks for nothing. ``changes`` as for ``append``."""
        return self.append({"role": "user", "content": text}, **changes)

    def copy(self) -> Conversation:
        """Another owner of what there is now."""
        other = Conversation()
        other._now = self._now
        return other

    def set_system(self, text: str | None) -> None:
        self._set(system=text)

    def unload(self, names: Iterable[str], index: int | None = None) -> None:
        """End these skills. One that the checkpoint carries leaves it at once."""
        at = len(self._now) if index is None else index
        if gone := tuple((at, name) for name in names):
            self._set(unloads=(*self._now.unloads, *gone))
            if self._now.checkpoint:
                self._now = self._now._frozen(self._now.checkpoint)

    def deactivate(self, indices: Iterable[int]) -> None:
        """Take the skills these messages loaded out of the view: their text does not fit."""
        self._now = self._now.without(indices)

    def sent(self) -> None:
        """An ordinary request goes out."""
        progress = self._now.progress
        count = progress.requests_since_compaction + 1
        self._set(progress=replace(progress, requests_since_compaction=count))

    def decided(self, progress: Progress, limits: Limited) -> None:
        """Keep what the automatic folds go by next, and the limits they were decided for."""
        self._set(progress=progress, limits_seen=limits)

    def accept_request(self) -> None:
        """The server answered the open turn."""
        if self._now.stage is Stage.PENDING:
            self._set(stage=Stage.ACCEPTED, replaced=None)

    def close_request(self) -> None:
        self._set(stage=Stage.CLOSED, replaced=None)

    def exclude_request(self) -> None:
        """Leave the pending request out of the view, a skill in the same message included. A
        fold that holds it is undone, here and in the next two."""
        self._drop_request(whole=True)

    def abandon_request(self) -> None:
        """The user took the pending request back. A skill in the same message stays."""
        self._drop_request(whole=self._now.latest not in self._now.loads)

    def unstage(self) -> None:
        """Undo a fold that holds the pending request, which the server refused."""
        self._now = self._now.unstaged()

    def install(self, checkpoint: Checkpoint) -> None:
        """Put the checkpoint in place. How long the replies were belongs to the time before."""
        now = self._now
        replaced = now.replaced
        if now.pending is not None and checkpoint.covered > now.pending and replaced is None:
            replaced = (now.checkpoint, now.progress)
        progress = replace(now.progress, largest_reply=0)
        self._set(checkpoint=checkpoint, progress=progress, replaced=replaced, counted=None)

    def refresh(self) -> None:
        """Drop a request the checkpoint still carries although its turn is over. Only a fold
        does this: until then the text stays as the server has it cached."""
        held = self._now.checkpoint
        if held and held.pinned is not None and held.pinned != self._now.open_request:
            self._now = self._now._frozen(replace(held, pinned=None))

    def measure(
        self, usage: Usage, sent_chars: int, revision: int, *, summary: bool = False
    ) -> bool:
        """Take in what the server counted for a request that was sent at ``revision``. False,
        and nothing kept, when the conversation was cleared or changed its model since.

        ``sent_chars`` stands in where the driver does not say what it rendered. The reply to a
        summary request says nothing about how long the model's replies are.
        """
        if revision != self._revision:
            return False
        now = self._now
        chars = sent_chars if usage.request_chars is None else usage.request_chars
        if measured := _measurement(usage.prompt_tokens, chars, now.target):
            self._set(measured=measured)
        if not summary:
            tokens = usage.prompt_tokens
            self._set(counted=tokens if tokens == 0 or _counted(tokens) else None)
        if _counted(usage.completion_tokens) and not summary:
            largest = max(now.progress.largest_reply, usage.completion_tokens)
            self._set(progress=replace(now.progress, largest_reply=largest))
        return True

    def learn(self, limits: Limits) -> None:
        """Take in the newest lookup's answer. The window a model was loaded with counts only
        while the newest answer names it; any other figure stays until the next one."""
        served, window = self._now.served, limits.window
        by = limits.source.get("window")
        reported = by != LOADED and window is not None
        self._set(served=replace(
            served,
            loaded=window if by == LOADED else None,
            reported=window if reported else served.reported,
            reported_by=by if reported else served.reported_by,
            max_input=served.max_input if limits.max_input is None else limits.max_input,
        ))

    def refused(self, refusal: ContextOverflow, revision: int) -> bool:
        """Take in what the server said when it refused a request for its length: its window,
        and its count of the request where that is the prompt alone. False as for ``measure``."""
        if revision != self._revision:
            return False
        if refusal.window is not None:
            self._set(served=replace(self._now.served, refusal=refusal.window))
        counted = _measurement(refusal.request, refusal.request_chars, self._now.target)
        if counted and refusal.request_is_prompt_only:
            self._set(measured=counted)
        self._set(progress=replace(self._now.progress, hard_failed_key=None))
        return True

    def invalidate(self) -> int:
        """Everything still on its way for this conversation comes too late from now on. The
        conversation itself stays, so that it can be saved before it is cleared."""
        self._revision += 1
        return self._revision

    def clear(self, system: str | None = None) -> None:
        """Start anew, for the same model."""
        now = self._now
        self._now = Snapshot(
            system=system, target=now.target, served=replace(now.served, refusal=None)
        )
        self.invalidate()

    def retarget(self, target: Target) -> bool:
        """Go on with another model. False, and nothing changes, when it is the one in use.

        What the model that is left counted stays as an estimate; the rest was about that model.
        """
        if target == self._now.target:
            return False
        measured, replaced = self._now.measured, self._now.replaced
        self._set(
            target=target,
            measured=measured and replace(measured, estimated=True),
            counted=None,
            served=Served(),
            progress=Progress(),
            limits_seen=(None, None),
            replaced=replaced and (replaced[0], Progress()),
        )
        self.invalidate()
        return True

    def capture(self) -> dict[str, Any]:
        """Everything a session file has to keep, as JSON values."""
        now = self._now
        held, measured, size = now.checkpoint, now.measured, now.progress.last_compacted_size
        return {
            "system_prompt": now.system,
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
            "measurement": measured and asdict(measured),
            "progress": {
                **asdict(now.progress),
                "last_compacted_size": None if size is None else [size.numerator, size.denominator],
            },
        }

    @classmethod
    def restore(cls, saved: Mapping[str, Any]) -> Conversation:
        """The conversation ``capture`` described. No turn of it is open, and what was counted is
        an estimate until the server counts again."""
        held, measured = saved["checkpoint"], saved["measurement"]
        progress = {**saved["progress"]}
        if key := progress["hard_failed_key"]:
            progress["hard_failed_key"] = (key[0], key[1])
        size = progress["last_compacted_size"]
        if size is not None:
            exact = Fraction(*size) if isinstance(size, list) else Fraction(size)
            progress["last_compacted_size"] = exact
        conversation = cls(saved["system_prompt"])
        conversation._set(
            _raw=tuple(_copy(message) for message in saved["messages"]),
            target=_target_in(saved["target"]),
            requests=MappingProxyType({i: (start, end) for i, start, end in saved["requests"]}),
            latest=saved["latest_request"],
            loads=MappingProxyType({i: SkillText(*load) for i, *load in saved["skill_loads"]}),
            unloads=tuple((i, name) for i, name in saved["skill_unloads"]),
            excluded=frozenset(saved["excluded_indices"]),
            deactivated=frozenset(saved["deactivated_skill_indices"]),
            cancelled=frozenset(saved["cancelled_command_indices"]),
            checkpoint=held
            and Checkpoint(**{**held, "summary_usage": _usage_in(held["summary_usage"])}),
            measured=measured
            and _measurement(
                measured["prompt_tokens"],
                measured["request_chars"],
                _target_in(measured["target"]),
                estimated=True,
            ),
            progress=Progress(**progress),
        )
        return conversation

    def _set(self, **changes: Any) -> None:
        self._now = replace(self._now, **changes)

    def _drop_request(self, *, whole: bool) -> None:
        if self._now.pending is None:
            return
        self.unstage()
        now = self._now
        gone = "excluded" if whole else "cancelled"
        self._set(
            **{gone: getattr(now, gone) | {now.pending}}, latest=None, stage=Stage.CLOSED
        )


def _counted(figure: int | None) -> TypeGuard[int]:
    """Whether a server's figure is a count: a whole number above zero."""
    return type(figure) is int and figure > 0


def _measurement(
    tokens: int | None, chars: int | None, target: Target | None, *, estimated: bool = False
) -> Measurement | None:
    if _counted(tokens) and _counted(chars):
        return Measurement(tokens, chars, target, estimated)
    return None


def _ids(calls: Any) -> list[str]:
    """The ids that results can name. A file may hold calls without one, which wait for none."""
    calls = calls if isinstance(calls, list) else []
    ids = [call.get("id") for call in calls if isinstance(call, dict)]
    return [name for name in ids if isinstance(name, str)]


def _copy(value: Any) -> Any:
    """A copy of JSON-like data that shares no container with it."""
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def _joined(texts: list[str]) -> list[Message]:
    """One user message that holds ``texts``, or none."""
    return [{"role": "user", "content": "\n\n".join(texts)}] if texts else []


def _target_in(saved: list[str] | None) -> Target | None:
    return (saved[0], saved[1]) if saved else None


def _usage_out(usage: Usage | None) -> dict[str, Any] | None:
    return {**asdict(usage), "stop": usage.stop and usage.stop.value} if usage else None


def _usage_in(saved: Mapping[str, Any] | None) -> Usage | None:
    return Usage(**{**saved, "stop": saved["stop"] and Stop(saved["stop"])}) if saved else None
