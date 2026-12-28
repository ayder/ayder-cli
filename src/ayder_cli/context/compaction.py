"""A fold: the model in use writes a summary, and it takes the place of the messages before it.

The caller hands in how a summary is asked for. The messages themselves are never touched: a fold
installs a checkpoint, or leaves the one that is there.

A summary request can be too long itself. It then goes out for the first half of the messages, and
so on. What is left in the end is one message, or a batch of calls with its results, that cannot
be made shorter. Only when the figures prove that it does not fit does a note take its place.

A half can also be so short that no summary is shorter. What does not fit may then be further on,
and the messages before it stay word for word, in the checkpoint that holds the note. Where nothing
is too long by itself, a size between that half and the ones that were too long is looked for.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction
from math import floor
from typing import Any

from .budget import Budget, Trigger
from .conversation import Message, Progress, SkillText, Snapshot, Unit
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
_NOTE = "not summarized, for its length: {}"
_NOT_SHORTER = "the summary is not shorter than what it would replace"
_QUOTED = "[Messages kept word for word]\n\n{}"
_LINE = 80  # characters of a text that a note quotes; a longer one is named by its length
# What a quote shows of a message, or leaves out because it is no part of what was said.
_KNOWN = frozenset({"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"})

# Why a summary request did not do: the server refused it, the reply was cut off after so much, or
# it was not sent at all, being this many tokens long.
Cause = ContextOverflow | Usage | Fraction


@dataclass(frozen=True)
class Summary:
    """The reply to a summary request: its visible text and what the server counted."""

    text: str
    usage: Usage | None = None


# Sends the request with the model, tools and options in use. Raises ``ContextOverflow`` when the
# server refuses it for its length, and the provider's own failure for anything else.
Summarize = Callable[[list[Message]], Awaitable[Summary | None]]


class Status(Enum):
    DONE = "done"
    NOTHING = "nothing"  # there was nothing to fold
    FAILED = "failed"  # no summary that could be used; a request goes out as it is
    STOPPED = "stopped"  # a turn cannot go on: something in the conversation does not fit
    FULL = "full"  # no request can go out: what every one carries leaves no room for a prompt
    INTERRUPTED = "interrupted"  # cancelled, failed by the provider, or overtaken by a reset


Ended = tuple[Status, str]  # with the reason


@dataclass(frozen=True)
class Compaction:
    """How one compaction ended. The sizes are tokens, None where nothing was counted."""

    status: Status
    before: Fraction | None
    after: Fraction | None
    folded: int  # messages that went behind the checkpoint
    reason: str = ""
    trigger: Trigger | None = None  # None: somebody asked for it

    @property
    def line(self) -> str:
        """What the user reads about it."""
        match self.status:
            case Status.DONE:
                return f"Context compacted: {self._sizes}.{self._sentence}"
            case Status.NOTHING:
                return "There is nothing to compact."
            case Status.FAILED | Status.STOPPED | Status.FULL:
                done = f"compacted only in part: {self._sizes}" if self.folded else "not compacted"
                return f"The context was {done}.{self._sentence}"
            case Status.INTERRUPTED:
                return "The compaction was interrupted."

    @property
    def _sizes(self) -> str:
        return f"{_figure(self.before)} → {_figure(self.after)} tokens"

    @property
    def _sentence(self) -> str:
        return f" {self.reason[0].upper()}{self.reason[1:]}." if self.reason else ""


@dataclass(frozen=True)
class _Run:
    """One compaction, and what there was when it began."""

    trigger: Trigger | None  # None: somebody asked for it
    refusal: ContextOverflow | None  # the server just refused all that is there to fold
    revision: int
    covered: int
    room: int  # what was missing for a reply: an installed summary sets the longest one back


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
        run = self._run()
        if self.stopped():
            return await self._fold(run)
        trigger = self.budget.trigger()
        if trigger is None or not self._units():
            return None
        return await self._fold(replace(run, trigger=trigger))

    async def recover(self, refusal: ContextOverflow | None) -> Compaction | None:
        """Fold because the server refused a request, or None where a fold cannot help.
        ``refusal`` is None where that was not the request there is now."""
        run = self._run(Trigger.REFUSED, refusal)
        fixed = self.budget.size(self.budget.conversation.snapshot.fixed())
        if not self._units() or (fixed is not None and not self.budget.foldable(fixed)):
            return None
        return await self._fold(run)

    async def manual(self, revision: int | None = None) -> Compaction:
        """Fold because the user, or another agent, asked for it, at ``revision`` if not now."""
        run = self._run()
        return await self._fold(run if revision is None else replace(run, revision=revision))

    def supply(self, summary: str, keep: int = 0) -> Compaction:
        """Fold with a summary that is there already, without the newest ``keep`` exchanges."""
        run = self._run()
        ended = self._started(run)
        outcome = ended(*self._supplied(run, summary, keep))
        self.emit(outcome)
        return outcome

    def _supplied(self, run: _Run, summary: str, keep: int) -> Ended:
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        self.budget.conversation.refresh()
        now = self.budget.conversation.snapshot
        end = now.exchange_start(keep) if self._units() else now.covered
        if end == now.covered:
            return Status.NOTHING, ""
        status, reason = self._install(run, end, summary)
        return self._completed(run) if status is Status.DONE else (status, reason)

    def no_room(self) -> str | None:
        """Why no prompt fits in any request from here on, or None when one does. A fold that
        holds a request the server has not accepted does not count yet."""
        budget, now = self.budget, self.budget.conversation.snapshot.unstaged()
        if budget.admits_prompt(now.prefix(request=False)) is not False:
            return None
        return self._what_fills_it(now, budget.ceiling)

    def _run(
        self, trigger: Trigger | None = None, refusal: ContextOverflow | None = None
    ) -> _Run:
        revision, now = self.budget.conversation.revision, self.budget.conversation.snapshot
        return _Run(trigger, refusal, revision, now.covered, self.budget.room)

    async def _fold(self, run: _Run) -> Compaction:
        ended, outcome = self._started(run), None
        try:
            outcome = ended(*await self._folded(run))
            return outcome
        finally:
            # A cancelled task and a provider's failure pass through here.
            self.emit(outcome or ended(Status.INTERRUPTED))

    def _started(self, run: _Run) -> Callable[..., Compaction]:
        """Take the size before, and return what reports how the compaction ended."""
        budget, conversation = self.budget, self.budget.conversation
        chars, covered = budget.render(conversation.snapshot.view()), conversation.snapshot.covered
        size = budget.tokens(chars)

        def ended(status: Status, reason: str = "") -> Compaction:
            now = conversation.snapshot
            # The first count may have come with the summary.
            before = budget.tokens(chars) if size is None else size
            folded = max(0, now.covered - covered)
            after = budget.size(now.view())
            return Compaction(status, before, after, folded, reason, run.trigger)

        return ended

    async def _folded(self, run: _Run) -> Ended:
        """Fold everything there is now, in as many pieces as it takes."""
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        self.budget.conversation.refresh()
        if reason := self.no_room():
            return self._given_up(run, reason, Status.FULL)
        units = self._units()
        if not units:
            return Status.NOTHING, ""
        end, noted = units[-1].end, []
        while units := self._units(end):
            status, reason = await self._piece(units, run)
            run = replace(run, refusal=None)
            if status is not Status.DONE:
                return status, reason
            if reason:
                noted.append(reason)
        return self._completed(run, "; ".join(noted))

    def _too_late(self, run: _Run) -> bool:
        """Whether nothing may come of this compaction any more. Asked last before anything is
        sent or changed: also what measures a request may have ended it."""
        return self.stopped() or self.budget.conversation.revision != run.revision

    async def _piece(self, units: list[Unit], run: _Run) -> Ended:
        """Fold as many of the ``units`` as one summary request can hold, from the first on."""
        now = self.budget.conversation.snapshot
        count, least = len(units), _least(units, now)
        sent = count  # the fewest that were sent in vain
        cut: Usage | None = None
        came: Cause | Ended | None = run.refusal
        refused = came is not None
        if came is None:
            came = await self._tried(units, count, run)
        while not isinstance(came, tuple):
            if count == least:
                return self._unsummarized(units[:count], came, run)
            if not isinstance(came, Fraction):
                sent = count
            refused = refused or isinstance(came, ContextOverflow)
            cut = self._cut_otherwise(came) or cut
            count = max(least, count // 2)
            came = await self._tried(units, count, run)
        if came != (Status.FAILED, _NOT_SHORTER) or count == len(units):
            return self._given_up(run, came[1]) if came[0] is Status.FAILED else came
        now = self.budget.conversation.snapshot
        if self._oversized(now, units) or not self._none_goes_out(run, refused):
            return self._passed_over(units, run)
        return await self._searched(units, count, sent, run, refused, cut)

    async def _searched(
        self, units: list[Unit], low: int, sent: int, run: _Run, refused: bool, cut: Usage | None
    ) -> Ended:
        """Fold a number of the ``units`` between ``low``, which no summary was shorter than, and
        ``sent``, the fewest that were sent in vain. No number is sent twice, and every try leaves
        fewer between the two.

        ``high`` is only too many by the figures, which each try may change. It holds until then.
        ``cut``: the last summary that something else than the window cut off.
        """
        high = sent
        while high - low > 1 and self._none_goes_out(run, refused):
            count = (low + high + 1) // 2
            came = await self._tried(units, count, run)
            if isinstance(came, Fraction):
                high = count
                continue
            if came == (Status.FAILED, _NOT_SHORTER):
                low = count
            elif isinstance(came, tuple):
                return self._given_up(run, came[1]) if came[0] is Status.FAILED else came
            else:
                sent = count
                refused = refused or isinstance(came, ContextOverflow)
                cut = self._cut_otherwise(came) or cut
            high = sent
        return self._passed_over(units, run, cut)

    def _none_goes_out(self, run: _Run, refused: bool) -> bool:
        """Whether a request with all there is is too long, by the figures or, where they say
        nothing, because the server ``refused`` one."""
        left = self.budget.left(self.budget.conversation.snapshot.view())
        if left is None or self.budget.estimated:
            return refused
        return left < 0 or run.refusal is not None

    async def _tried(self, units: list[Unit], count: int, run: _Run) -> Cause | Ended:
        """Fold the first ``count`` of the ``units``: how it ended, or why they are too many for
        one summary request."""
        budget, conversation = self.budget, self.budget.conversation
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        least, end = _least(units, conversation.snapshot), units[count - 1].end
        request = [*conversation.snapshot.view(end), _INSTRUCTION]
        chars = budget.render(request)
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        size = budget.tokens(chars)
        # The least there is goes out once if only another model's count says it is too long.
        if size and budget.over_input(size) and not (count == least and budget.estimated):
            return size
        try:
            reply = await self.summarize(request)
        except ContextOverflow as refused:
            if self._too_late(run):
                return Status.INTERRUPTED, ""
            conversation.refused(refused, run.revision)
            return refused
        if reply is None or self._too_late(run):
            return Status.INTERRUPTED, ""
        if reply.usage:
            conversation.measure(reply.usage, chars, run.revision, summary=True)
            if reply.usage.stop in _CUT:
                return reply.usage
        return self._install(run, end, reply.text, reply.usage, shorter=True)

    def _unsummarized(self, units: list[Unit], cause: Cause, run: _Run) -> Ended:
        """What becomes of the last of ``units``, which no smaller request can hold.

        It stays as it is unless the figures prove that the context has no room for it. A
        checkpoint that leaves no room itself is not the fault of what comes after it.
        """
        budget, now = self.budget, self.budget.conversation.snapshot
        ceiling = budget.ceiling  # a refusal's is gone once the conversation is cleared
        held, end = now.checkpoint, units[-1].end
        summary = held.summary if held else ""
        without_it = now.folded(end, summary, quoted=now.covered).prefix(request=False)
        fits = budget.admits_prompt(without_it) is not False
        if self._cut_by_cap(now, units, cause) or (
            fits and not self._proven(now, units, cause, run)
        ):
            return self._left_whole(run, cause, ceiling)
        if fits:
            refused = isinstance(cause, ContextOverflow)
            status, note = self._noted(run, now, units, summary, now.covered, refused=refused)
            if status is not Status.FAILED:
                return status, note
        # The next request may be fine all the same, if only the room for a reply was missing.
        sends = run.trigger is Trigger.ROOM and not self.beyond(now.view())
        status = Status.FAILED if sends else Status.FULL
        return self._given_up(run, self._what_fills_it(now, ceiling), status)

    def _left_whole(self, run: _Run, cause: Cause, ceiling: int | None) -> Ended:
        """Nothing is folded, for a ``cause`` that says nothing about how long the messages are."""
        sends = run.trigger in (Trigger.HARD, Trigger.ROOM)
        status = Status.FAILED if sends else Status.STOPPED
        return self._given_up(run, self._said(cause, ceiling), status)

    def _passed_over(self, units: list[Unit], run: _Run, cut: Usage | None = None) -> Ended:
        """What becomes of ``units`` whose first ones are shorter than a summary of them.

        A note takes the place of the first one that provably does not fit, and what comes before
        it stays word for word. Where the figures prove nothing, all stays as it is, also if a
        summary of more of them was ``cut`` off.
        """
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        now, ceiling = self.budget.conversation.snapshot, self.budget.ceiling
        excess = self._oversized(now, units)
        if not excess:
            return self._left_whole(run, cut, ceiling) if cut else self._given_up(run, _NOT_SHORTER)
        if reason := self.no_room():
            return self._given_up(run, reason, Status.FULL)
        before, start = [now.checkpoint.summary] if now.checkpoint else [], excess[0].start
        quote = _word_for_word(now.quoted(start))
        if quote is None and (notes := self._notes(now, excess)):
            reason = f"{_NOTE.format(notes[0])}; some messages before it cannot be quoted"
            return self._given_up(run, reason, Status.STOPPED)
        if quote:
            before.append(_QUOTED.format(quote))
        status, note = self._noted(run, now, excess, "\n\n".join(before), start, shorter=True)
        if status is Status.FAILED:
            reason = f"{note}; beside the messages before it, no prompt would fit"
            return self._given_up(run, reason, Status.STOPPED)
        return status, note

    def _oversized(self, now: Snapshot, units: list[Unit]) -> list[Unit]:
        """The first of ``units``, with the request before it, that the count of the model in use
        shows to be too long whatever goes with it. What the server has not accepted yet is not
        looked at."""
        if not self.beyond(now.view()):
            return []
        while units:
            least = _least(units, now)
            group, units = units[:least], units[least:]
            if now.pending in [unit.start for unit in group]:
                break
            if self.beyond(now.alone(group[0].start, group[-1].end)):
                return group
        return []

    def _noted(
        self, run: _Run, now: Snapshot, units: list[Unit], before: str, quoted: int, *,
        shorter: bool = False, refused: bool = False,
    ) -> Ended:
        """Put ``before`` and a note about the last of ``units`` in the place of all messages up to
        there. ``before`` is the summary there is, with the messages before ``quoted`` word for
        word. FAILED, with the shortest note, where not even that leaves room for a prompt.
        STOPPED, with everything as it is, where no note can say what they are."""
        note, notes = "", self._notes(now, units, refused)
        if not notes:
            what = f"some messages, {self._taken(now, units[-1])}"
            reason = f"{_NOTE.format(what)}; no note can say what they are"
            return self._given_up(run, reason, Status.STOPPED)
        for unit in notes:
            note = _NOTE.format(unit)
            text = f"{before}\n\n[{note[0].upper()}{note[1:]}.]"
            status, _ = self._install(run, units[-1].end, text, shorter=shorter, quoted=quoted)
            if status is Status.INTERRUPTED:
                return status, ""
            if status is Status.DONE:
                return (Status.STOPPED if run.trigger else Status.DONE), note
        return Status.FAILED, note

    def _cut_by_cap(self, now: Snapshot, units: list[Unit], cause: Cause) -> bool:
        """Whether the summary was cut off by a limit on the reply, not by the window."""
        if not isinstance(cause, Usage) or cause.stop is Stop.WINDOW:
            return False
        if cause.stop is Stop.OUTPUT_CAP:
            return True
        left = self.budget.left(now.alone(units[0].start, units[-1].end))
        if left is None or left < 0 or cause.completion_tokens is None:
            return False
        cap = self.budget.caps.output
        if cap is not None and cause.completion_tokens >= cap:
            return True
        return self._filled_window(cause) is False

    def _proven(self, now: Snapshot, units: list[Unit], cause: Cause, run: _Run) -> bool:
        """Whether the figures show that the context has no room for ``units``."""
        if self.beyond(now.alone(units[0].start, units[-1].end)):
            return True
        match cause:
            case Usage():
                return self._cut_by_window(cause)
            case ContextOverflow():
                return now.checkpoint is None or self.beyond(now.view(units[-1].end))
            case _:
                return run.refusal is not None or self.beyond(now.view())

    def _cut_otherwise(self, cause: Cause) -> Usage | None:
        """The ``cause``, if it is a reply that was not cut off for want of room, as far as is
        known."""
        return cause if isinstance(cause, Usage) and not self._cut_by_window(cause) else None

    def _cut_by_window(self, usage: Usage) -> bool:
        """Whether a reply that was cut off had no more room."""
        if usage.stop is Stop.OUTPUT_CAP:
            return False
        return usage.stop is Stop.WINDOW or bool(self._filled_window(usage))

    def _filled_window(self, usage: Usage) -> bool | None:
        """Whether request and reply reached the window. None where a figure is missing."""
        asked, wrote, window = usage.prompt_tokens, usage.completion_tokens, self.budget.window
        if asked is None or wrote is None or window is None:
            return None
        return asked + wrote >= window

    def beyond(self, view: list[Message]) -> bool:
        """Whether the count of the model in use shows that ``view`` does not fit."""
        left = self.budget.left(view)
        return left is not None and left < 0 and not self.budget.estimated

    def _given_up(
        self, run: _Run, reason: str, status: Status = Status.FAILED
    ) -> Ended:
        progress = self.budget.failed(run.trigger, run.covered) if run.trigger else None
        return self._recorded(run, progress, status, reason)

    def _completed(self, run: _Run, reason: str = "") -> Ended:
        progress = self.budget.completed(run.trigger, run.room)
        return self._recorded(run, progress, Status.DONE, reason)

    def _recorded(
        self, run: _Run, progress: Progress | None, status: Status, reason: str
    ) -> Ended:
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        if progress:
            conversation = self.budget.conversation
            conversation.decided(progress, conversation.snapshot.limits_seen)
        return status, reason

    def _units(self, end: int | None = None) -> list[Unit]:
        """What can be folded before ``end``. An open request alone cannot: it stays word for
        word."""
        now = self.budget.conversation.snapshot
        units = [unit for unit in now.units() if end is None or unit.end <= end]
        return [] if [unit.start for unit in units] == [now.open_request] else units

    def _install(
        self,
        run: _Run,
        end: int,
        summary: str,
        usage: Usage | None = None,
        *,
        shorter: bool = False,
        quoted: int | None = None,
    ) -> Ended:
        """Put ``summary`` in the place of the messages before ``end``, or say why not.

        The system prompt and the tools may have changed since the summary was asked for, so both
        views are rendered as they are now. ``shorter``: it has to be, than what it replaces.
        ``quoted``: see ``Snapshot.folded``.
        """
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        budget, now = self.budget, self.budget.conversation.snapshot
        further = now.covered > run.covered
        new = now.folded(end, summary.strip(), usage, further=further, quoted=quoted)
        reason = ""
        if not summary.strip():
            reason = "the model wrote no summary"
        elif budget.admits_prompt(new.prefix(request=False)) is False:
            reason = "no prompt would fit beside the summary"
        elif shorter and budget.render(new.view(end)) >= budget.render(now.view(end)):
            reason = _NOT_SHORTER
        if self._too_late(run):
            return Status.INTERRUPTED, ""
        if reason or new.checkpoint is None:
            return Status.FAILED, reason
        budget.conversation.install(new.checkpoint)
        return Status.DONE, ""

    def _said(self, cause: Cause, ceiling: int | None) -> str:
        """Why there is no summary, with the figures that are known."""
        budget = self.budget
        match cause:
            case ContextOverflow():
                return f"the server refused the summary request ({cause.line})"
            case Usage():
                figures = [f"stop: {cause.stop.value if cause.stop else 'unknown'}"]
                if cause.prompt_tokens is not None:
                    figures.append(f"{cause.prompt_tokens:,} tokens in")
                if cause.completion_tokens is not None:
                    figures.append(f"{cause.completion_tokens:,} out")
                if budget.caps.output is not None:
                    figures.append(f"max_output_tokens {budget.caps.output:,}")
                return f"the summary was cut off ({', '.join(figures)})"
            case _:
                return (
                    f"the summary request, {_figure(cause)} tokens, does not fit in the "
                    f"{ceiling:,}-token context"
                )

    def _what_fills_it(self, now: Snapshot, ceiling: int | None) -> str:
        """That what every request carries leaves no room, with the checkpoint named."""
        budget = self.budget
        chars = budget.render(now.prefix(request=False))
        context = f"{ceiling:,}-token context"
        if now.checkpoint is None:
            return f"what every request carries, {_figure(budget.tokens(chars))} tokens, fills the {context}"
        bare = budget.render(replace(now, checkpoint=None).prefix(request=False))
        return (
            f"the summary so far, {_figure(budget.tokens(chars - bare))} tokens, leaves no room "
            f"in the {context}"
        )

    def _notes(self, now: Snapshot, units: list[Unit], refused: bool = False) -> list[str]:
        """What can stand for the last of ``units``, and for a closed request before it, from the
        fullest to the shortest. None of it where the calls or the content of these are not what
        a message has. Where the server ``refused`` a summary request that fits by the figures,
        they say nothing about the room there was for one."""
        budget = self.budget
        start, end = units[-1]
        raw = dict(now.read(units[0].start))
        described = _described(raw[start], now.loads.get(start))
        held = [message.get("content") for i, message in raw.items() if i < end]
        if described is None or not all(isinstance(one, str | list | None) for one in held):
            return []
        size = self._taken(now, units[-1])
        left = budget.left([*now.view(end), _INSTRUCTION])
        room = ""
        if left is not None and not (refused and left > 0):
            free = f"~{max(0, floor(left)):,} of {budget.ceiling:,} tokens"
            room = f", with {free} left for a summary"
        full, short = described
        asked = quoted = ""
        if len(units) > 1 and (first := units[0].start) != now.open_request:
            asked = quoted = f"a request of the user, {self._taken(now, units[0])}, and "
            if isinstance(raw[first].get("content"), str) and _is_line(now.request_text(first)):
                quoted = f'the request "{now.request_text(first)}" and '
        return [
            f"{quoted}{full}, {size}{room}",
            f"{asked}{short}, {size}{room}",
            f"{'a request and ' if asked else ''}{short}, {size}",
        ]

    def _taken(self, now: Snapshot, unit: Unit) -> str:
        """How long the unit is in a request."""
        budget = self.budget
        chars = budget.render(now.view(unit.end)) - budget.render(now.view(unit.start))
        tokens = budget.tokens(chars)
        return f"{chars:,} characters" + ("" if tokens is None else f", {_figure(tokens)} tokens")


def _least(units: list[Unit], now: Snapshot) -> int:
    """How many units a summary request holds at least. A request goes with what came of it: the
    open one stays word for word, so that a summary of it alone makes nothing shorter. The last
    of these units is therefore never the open request: it is the first of two, or comes after
    them, or is alone and not folded at all."""
    first, second = units[0].start, units[1].start if len(units) > 1 else None
    if second is None or first not in now.requests or first in now.cancelled:
        return 1
    return 2 if first == now.open_request or second != now.open_request else 1


def _figure(tokens: Fraction | None) -> str:
    return "—" if tokens is None else f"~{round(tokens):,}"


def _word_for_word(messages: list[Message]) -> str | None:
    """The messages as one text: who said it, and the ids that join the calls and their results.
    None where one of them holds anything but text."""
    texts = []
    for message in messages:
        said, called = _plain(message.get("content")), _called(message)
        who, answered = message["role"], message.get("tool_call_id")
        if (
            said is None
            or called is None
            or not isinstance(answered, str if who == "tool" else str | None)
            or any(message[key] for key in message.keys() - _KNOWN)
        ):
            return None
        who = f"{who} ({answered})" if answered else who
        calls = [f"{name}: {tool}({arguments})" for name, tool, arguments in called]
        texts.append("\n".join([f"{who}:", *([said] if said else []), *calls]))
    return "\n\n".join(texts)


def _called(message: Message) -> list[tuple[str, str, str]] | None:
    """The calls of a message: the id, the tool and the arguments as they were written. None where
    one of them is not that: a file may hold anything."""
    called = message.get("tool_calls")
    if called is None:
        return []
    if not isinstance(called, list):
        return None
    calls = []
    for call in called:
        match call:
            case {"id": str(name), "function": {"name": str(tool), "arguments": str(arguments)}}:
                calls.append((name, tool, arguments))
            case _:
                return None
    return calls


def _plain(content: Any) -> str | None:
    """The text of a message, be it in parts. None where there is anything else in it."""
    if content is None or isinstance(content, str):
        return content or ""
    if not isinstance(content, list):
        return None
    texts = [
        part["text"]
        for part in content
        if isinstance(part, dict) and part.keys() == {"type", "text"}
        and part["type"] == "text" and isinstance(part["text"], str)
    ]
    return "\n".join(texts) if len(texts) == len(content) else None


def _is_line(text: str) -> bool:
    return len(text) <= _LINE and "\n" not in text


def _described(first: Message, load: SkillText | None) -> tuple[str, str] | None:
    """What a unit is by its ``first`` message, with the arguments of its calls and without."""
    calls = _called(first)
    if calls is None:
        return None
    if calls:
        names = ", ".join(dict.fromkeys(tool for _, tool, _ in calls))
        full = ", ".join(f"{tool}({_arguments(arguments)})" for _, tool, arguments in calls)
        return f"{full} with what came back", f"{names} with what came back"
    if load:
        what = f"the skill '{load.name}'"
    else:
        what = "a reply" if first["role"] == "assistant" else f"a message ({first['role']})"
    return what, what


def _arguments(written: str) -> str:
    """The arguments of a call, the long ones by their length."""
    try:
        given = json.loads(written)
    except ValueError:
        given = None
    if not isinstance(given, dict):
        return written if _is_line(written) else f"{len(written):,} characters"
    texts = {name: json.dumps(value, ensure_ascii=False) for name, value in given.items()}
    return ", ".join(
        f"{name}={text if _is_line(text) else f'{len(text):,} characters'}"
        for name, text in texts.items()
    )
