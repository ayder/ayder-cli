"""A fold: the model in use writes a summary, and it takes the place of the messages before it.

The caller hands in how a summary is asked for. The messages themselves are never touched: a fold
installs a checkpoint, or leaves the one that is there.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction

from .budget import Budget, Trigger
from .conversation import Message, Unit
from .facts import ContextOverflow, Stop, Usage

_INSTRUCTION: Message = {
    "role": "user",
    "content": (
        "A summary is about to take the place of the messages above, and the work goes on from "
        "it alone. The text of the next reply is that summary; tool calls in it do not run. It "
        "holds the task, the user's requests in their own words, what was done, the decisions, "
        "the errors and their fixes, the files in use, what the last tool calls returned that "
        "the next step needs, and the next steps."
    ),
}
_CUT = frozenset({Stop.LENGTH, Stop.WINDOW, Stop.OUTPUT_CAP})


@dataclass(frozen=True)
class Summary:
    """The reply to a summary request: its visible text and what the server counted."""

    text: str
    usage: Usage | None = None


# Sends the request with the model, tools and options in use. Raises ``ContextOverflow`` when the
# server refuses it for its length, and the provider's own failure for anything else.
Summarize = Callable[[list[Message]], Awaitable[Summary]]


class Status(Enum):
    DONE = "done"
    NOTHING = "nothing"  # there was nothing to fold
    FAILED = "failed"  # no summary that could be used
    INTERRUPTED = "interrupted"  # cancelled, failed by the provider, or overtaken by a reset


@dataclass(frozen=True)
class Compaction:
    """How one compaction ended. The sizes are tokens, None where nothing was counted."""

    status: Status
    before: Fraction | None
    after: Fraction | None
    folded: int  # messages that went behind the checkpoint
    reason: str = ""

    @property
    def line(self) -> str:
        """What the user reads about it."""
        match self.status:
            case Status.DONE:
                return f"Context compacted: {_figure(self.before)} → {_figure(self.after)} tokens."
            case Status.NOTHING:
                return "There is nothing to compact."
            case Status.FAILED:
                return f"The context was not compacted: {self.reason}."
            case Status.INTERRUPTED:
                return "The compaction was interrupted."


class Compactor:
    """Folds one conversation. ``emit`` gets the outcome of every compaction, once. ``stopped``
    says that whoever asked for it no longer wants what a late reply brings."""

    def __init__(
        self,
        budget: Budget,
        summarize: Summarize,
        *,
        emit: Callable[[Compaction], None] = lambda outcome: None,
        stopped: Callable[[], bool] = lambda: False,
    ) -> None:
        self.budget = budget
        self.summarize = summarize
        self.emit = emit
        self.stopped = stopped

    async def automatic(self) -> Compaction | None:
        """Fold if the next request is over the line and something can be folded, else None."""
        trigger = self.budget.trigger()
        if trigger is None or not self._units():
            return None
        return await self._fold(trigger)

    async def manual(self) -> Compaction:
        """Fold because the user, or another agent, asked for it."""
        return await self._fold()

    def supply(self, summary: str, keep: int = 0) -> Compaction:
        """Fold with a summary that is there already, without the newest ``keep`` exchanges."""
        ended, room = self._started(), self.budget.room
        now = self.budget.conversation.snapshot
        end = now.exchange_start(keep) if self._units() else now.covered
        if end == now.covered:
            outcome = ended(Status.NOTHING)
        elif reason := self._install(end, summary):
            outcome = ended(Status.FAILED, reason)
        else:
            self.budget.completed(None, room)
            outcome = ended(Status.DONE)
        self.emit(outcome)
        return outcome

    async def _fold(self, trigger: Trigger | None = None) -> Compaction:
        # The room that was missing: an installed summary sets the longest reply back.
        ended, room = self._started(), self.budget.room
        outcome = None
        try:
            status, reason = await self._folded()
            if status is Status.DONE:
                self.budget.completed(trigger, room)
            elif status is Status.FAILED and trigger:
                self.budget.failed(trigger)
            outcome = ended(status, reason)
            return outcome
        finally:
            # A cancelled task and a provider's failure pass through here.
            self.emit(outcome or ended(Status.INTERRUPTED))

    def _started(self) -> Callable[..., Compaction]:
        """Take the size before, and return what reports how the compaction ended."""
        budget, conversation = self.budget, self.budget.conversation
        chars, covered = budget.render(conversation.snapshot.view()), conversation.snapshot.covered
        size = budget.tokens(chars)
        conversation.refresh()

        def ended(status: Status, reason: str = "") -> Compaction:
            now = conversation.snapshot
            # The first count may have come with the summary.
            before = budget.tokens(chars) if size is None else size
            folded = max(0, now.covered - covered)
            return Compaction(status, before, budget.size(now.view()), folded, reason)

        return ended

    async def _folded(self) -> tuple[Status, str]:
        units = self._units()
        if not units:
            return Status.NOTHING, ""
        budget, conversation = self.budget, self.budget.conversation
        end, revision = units[-1].end, conversation.revision
        request = [*conversation.snapshot.view(end), _INSTRUCTION]
        chars = budget.render(request)
        try:
            reply = await self.summarize(request)
        except ContextOverflow as refusal:
            if self.stopped() or not conversation.refused(refusal, revision):
                return Status.INTERRUPTED, ""
            return Status.FAILED, f"the server refused the summary request ({refusal})"
        # From here to the installation nothing waits: what is checked now still holds then.
        if self.stopped() or conversation.revision != revision:
            return Status.INTERRUPTED, ""
        if reply.usage:
            conversation.measure(reply.usage, chars, revision, summary=True)
            if reply.usage.stop in _CUT:
                return Status.FAILED, "the summary was cut off"
        reason = self._install(end, reply.text, reply.usage, written=True)
        return (Status.FAILED, reason) if reason else (Status.DONE, "")

    def _units(self) -> list[Unit]:
        """What can be folded. An open request alone cannot: it stays word for word."""
        now = self.budget.conversation.snapshot
        units = now.units()
        return [] if [unit.start for unit in units] == [now.open_request] else units

    def _install(
        self, end: int, summary: str, usage: Usage | None = None, *, written: bool = False
    ) -> str | None:
        """Put ``summary`` in the place of the messages before ``end``, or say why not.

        The system prompt and the tools may have changed since the summary was asked for, so both
        views are rendered as they are now. A ``written`` summary has to be shorter than what it
        replaces.
        """
        if not summary.strip():
            return "the model wrote no summary"
        budget, conversation = self.budget, self.budget.conversation
        now = conversation.snapshot
        new = now.folded(end, summary.strip(), usage)
        if written and budget.render(new.view(end)) >= budget.render(now.view(end)):
            return "the summary is not shorter than what it would replace"
        if new.checkpoint is None or budget.admits_prompt(new.prefix(request=False)) is False:
            return "no prompt would fit beside the summary"
        conversation.install(new.checkpoint)
        return None


def _figure(tokens: Fraction | None) -> str:
    return "—" if tokens is None else f"~{round(tokens):,}"
