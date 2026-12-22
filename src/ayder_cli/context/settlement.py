"""What of a batch's results goes into the conversation, and which skills stay active.

A result has to fit beside what every later request carries. The results of one batch share that
space in the order of their calls. Where the space cannot be calculated, or there is none to
share, the caller's own rules for a long result apply, as before the first reply.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from math import floor

from .budget import Budget
from .conversation import Message, Skill, SkillText


class Outcome(Enum):
    """What is known of a call, as the model reads it."""

    RAN = "This call ran, and what it did stands."
    DENIED = "This call did not run: the user denied it."
    INVALID = "This call did not run: its arguments were not valid."
    SKIPPED = "This call did not run: it was skipped."
    UNKNOWN = "This call was interrupted while it ran, and may have taken effect in part."


@dataclass(frozen=True)
class ToolResult:
    """One call of a batch that has ended, with everything it returned."""

    call_id: str
    name: str
    content: str
    outcome: Outcome
    load: SkillText | None = None  # the part of ``content`` that is a skill's text
    unloads: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settled:
    """What the conversation holds for a call."""

    call_id: str
    content: str
    withheld: bool  # a notice stands in for what the call returned
    loaded: str | None  # the skill that is active from here on
    unloaded: tuple[str, ...]


def settle(
    budget: Budget, batch: Iterable[ToolResult], cold: Callable[[ToolResult], str]
) -> list[Settled]:
    """Append a result for every call of the batch whose assistant message came last.

    ``cold`` gives a result as the caller cuts it without figures. An unload counts whatever
    becomes of its result; a load counts only when its text is in the conversation.

    A batch that was interrupted is settled like any other. One whose conversation was cleared
    on the way is not: what is returned then ends with the last result that was stored before.
    """
    conversation = budget.conversation
    now = conversation.snapshot
    view = [*now.prefix(), *(message for _, message in now.read(len(now) - 1))]
    space, ceiling = _space(budget, view), budget.ceiling
    shared = space is not None and space > 0
    settled: list[Settled] = []
    for call in batch:
        notice = None
        if shared and not _fits(budget, view, _message(call, call.content)):
            notice = _withheld(budget, ceiling, call, view)
        elif call.load:
            notice = load_refusal(budget, call.load.name, _skill_text(call))
        content = notice or (call.content if shared else cold(call))
        load = None if notice else call.load
        # What measures or cuts a result belongs to the application, which may have cleared it.
        if not conversation.snapshot.follows(now):
            break
        view.append(_message(call, content))
        conversation.append(view[-1], load=load, unloads=call.unloads)
        loaded = load.name if load else None
        settled.append(Settled(call.call_id, content, notice is not None, loaded, call.unloads))
    return settled


def load_refusal(budget: Budget, name: str, text: str) -> str | None:
    """Why this skill cannot become active, or None when it can.

    Its text is part of every request from then on, so the shortest prompt has to fit beside it.
    The room for a reply is a forecast and does not count.
    """
    now = budget.conversation.snapshot
    if budget.admits_prompt(now.prefix(text)) is not False:
        return None
    ceiling = budget.ceiling
    return (
        f"Skill '{name}' was not loaded: beside its text ({_length(budget, text)}) no prompt "
        f"would fit in the {_left(ceiling, budget.left(now.prefix()))}."
    )


def drop_unfitting(
    budget: Budget, too_late: Callable[[], bool] = lambda: False
) -> list[Skill]:
    """Deactivate the newest skills until a prompt fits again, and return them. Where a prompt
    would not fit without any of them either, all stay. A skill in the pending request is left
    alone: what does not fit then is that request. None goes once it is ``too_late`` for that."""
    conversation = budget.conversation
    now = conversation.snapshot.unstaged()
    if budget.admits_prompt(now.prefix()) is not False:
        return []
    dropped: list[Skill] = []
    for skill in reversed(now.skills()):
        if skill.index == now.pending:
            continue
        dropped.append(skill)
        loads = [gone.index for gone in dropped]
        if budget.admits_prompt(now.without(loads).prefix()):
            if too_late():
                break
            conversation.deactivate(loads)
            return dropped
    return []


def _space(budget: Budget, view: list[Message]) -> Fraction | None:
    left = budget.left(view)
    return None if left is None else left - budget.room


def _fits(budget: Budget, view: list[Message], message: Message) -> bool:
    """Whether the message still fits. Once the space is used up nothing does, however short."""
    before, after = _space(budget, view), _space(budget, [*view, message])
    return before is not None and before > 0 and after is not None and after >= 0


def _message(call: ToolResult, content: str) -> Message:
    return {"role": "tool", "tool_call_id": call.call_id, "name": call.name, "content": content}


def _skill_text(call: ToolResult) -> str:
    return call.content[call.load.start : call.load.end] if call.load else ""


def _withheld(
    budget: Budget, ceiling: int | None, call: ToolResult, view: list[Message]
) -> str:
    left = _left(ceiling, _space(budget, view))
    if call.load:
        length = _length(budget, _skill_text(call))
        return f"Skill '{call.load.name}' was not loaded: its text ({length}) does not fit in the {left}."
    part = " A part of a file, such as a line range, takes less." if call.outcome is Outcome.RAN else ""
    return (
        f"{call.outcome.value} Its result ({_length(budget, call.content)}) does not fit in the "
        f"{left}.{part}"
    )


def _length(budget: Budget, text: str) -> str:
    return f"{len(text):,} characters, ~{round(budget.tokens(len(text)) or 0):,} tokens"


def _left(ceiling: int | None, left: Fraction | None) -> str:
    return f"{max(0, floor(left or 0)):,} of {ceiling:,} tokens left in the context"
