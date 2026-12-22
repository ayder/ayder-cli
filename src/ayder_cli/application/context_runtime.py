"""The context engine in a running session.

The engine in ``ayder_cli/context`` knows no provider and no user. A ``ContextRuntime`` gives one
conversation both: how long a request is, who writes a summary, what the lookups of the model's
limits say, and where the outcome of a fold is told.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

from ayder_cli.context.budget import Budget, Caps, Reading
from ayder_cli.context.compaction import Compaction, Compactor, Status, Summary
from ayder_cli.context.conversation import Conversation, Message
from ayder_cli.context.facts import ContextOverflow
from ayder_cli.context.recovery import Requests
from ayder_cli.log import emit_event
from ayder_cli.parser import content_processor
from ayder_cli.providers.base import (
    NormalizedStreamChunk,
    closing,
    prepared_provider,
    provider_limits,
    provider_request_chars,
)
from ayder_cli.providers.facts_session import FactsSession


@dataclass(frozen=True)
class Target:
    """The model in use, and what a request to it carries beside the messages."""

    provider: Any
    model: str
    tools: list[dict[str, Any]]
    options: dict[str, Any]

    def chars(self, view: list[Message]) -> int:
        return provider_request_chars(
            self.provider, self.model, view, self.tools, self.options
        )

    async def ready(self) -> Target:
        """This target with its driver ready for one request, which may wait for the limits."""
        driver = await prepared_provider(
            self.provider, self.model, lambda model: provider_limits(self.provider, model),
            self.options,
        )
        return replace(self, provider=driver)

    def stream(
        self, view: list[Message], *, verbose: bool = False
    ) -> AsyncIterator[NormalizedStreamChunk]:
        return self.provider.stream_with_tools(
            view, self.model, tools=self.tools, options=self.options, verbose=verbose
        )


class OutOfCalls(Exception):
    """The turn has made all the model calls it may make."""


class Allowance:
    """The model calls of one turn: its requests, the summaries on the way and the request sent
    again after a refusal. A driver's own retries do not count. 0: any number."""

    def __init__(self, limit: int = 0) -> None:
        self.limit = limit
        self.made = 0

    def check(self) -> None:
        if self.limit and self.made >= self.limit:
            raise OutOfCalls

    def charge(self) -> None:
        self.check()
        self.made += 1


class ContextRuntime:
    """One conversation and the model in use. ``target`` is asked for every request and every
    length, so that a switch or another set of tools counts from then on. ``tell`` gets the lines
    for the user."""

    def __init__(
        self,
        conversation: Conversation,
        facts: FactsSession,
        target: Callable[[], Target],
        *,
        tell: Callable[[str], None],
        stopped: Callable[[], bool] = lambda: False,
        session_id: str | None = None,
        run_id: int | None = None,
    ) -> None:
        self.conversation = conversation
        self.facts = facts
        self.target = target
        self.tell = tell
        self.session_id = session_id
        self.run_id = run_id  # of an agent's run
        # Held where the facts and the conversation change together, so that a reading has both.
        self.changing = threading.Lock()
        # Called when a compaction, a switch, a refusal or a lookup may have changed the figures.
        self.changed: Callable[[], object] = lambda: None
        facts.published = lambda: self.changed()
        self.allowance = Allowance()
        self.summarizing = False  # the model is writing a summary, or was just asked for one
        self.budget = Budget(conversation, lambda view: self.target().chars(view))
        self.compactor = Compactor(
            self.budget, self.summarize, emit=self._report, stopped=stopped
        )
        self.requests = Requests(
            self.compactor, tell, self.known, lambda: self.allowance.check()
        )

    def sync(self) -> None:
        """Go by the caps of the model in use and by what is known of its limits now."""
        options = self.target().options
        self.budget.caps = Caps(
            options.get("max_context_tokens"), options.get("max_output_tokens")
        )
        self.conversation.learn(self.facts.snapshot.limits)

    def reading(self) -> Reading:
        """The figures of one moment. It can be asked for on any thread."""
        with self.changing:
            facts, caps, now = self.facts.snapshot, self.budget.caps, self.conversation.copy()
        now.learn(facts.limits)
        return Budget(now, self.budget.render, caps).reading(facts.reply, facts.limits)

    async def known(self, counted: bool = False) -> None:
        """Wait for a lookup on its way, then go by it. Before the first count there is no size
        to hold against a limit, and nothing waits. ``counted``: one has just come."""
        counted = counted or self.conversation.snapshot.measured is not None
        while counted and self.facts.snapshot.pending:
            await self.facts.wait(self.facts.snapshot.epoch)
        self.sync()

    def sent(self) -> None:
        """An ordinary request goes out."""
        self.allowance.charge()
        self.conversation.sent()

    async def compact(self) -> Compaction:
        """Fold between two turns. It is no part of either, and as many calls as it takes."""
        self.allowance = Allowance()
        return await self.requests.compact()

    async def summarize(self, request: list[Message]) -> Summary:
        """Ask the model in use, with the tools and options of any other request. Its calls are
        not run."""
        self.allowance.charge()
        self.summarizing = True
        try:
            return await self._summary(request)
        finally:
            self.summarizing = False

    async def _summary(self, request: list[Message]) -> Summary:
        target, epoch = self.target(), self.facts.snapshot.epoch
        text, usage, answered = "", None, False
        stream = target.stream(request)
        try:
            with self.facts.bound():
                async with closing(stream):
                    async for chunk in stream:
                        text += chunk.content
                        # A plugin's own chunk type may be older than the facts.
                        usage = getattr(chunk, "facts", None) or usage
                        answered = answered or bool(
                            chunk.content or chunk.reasoning or chunk.tool_calls
                        )
        except ContextOverflow as refusal:
            self.facts.request_ended(epoch)
            await self.known(counted=refusal.request is not None)
            raise
        if answered:
            self.facts.request_ended(epoch)
        await self.known(counted=usage is not None and usage.prompt_tokens is not None)
        return Summary(content_processor.strip_for_display(text), usage)

    def _report(self, outcome: Compaction) -> None:
        fields: dict[str, Any] = {
            "before": _rounded(outcome.before),
            "after": _rounded(outcome.after),
            "covered": outcome.folded,
            "status": outcome.status.value,
            "session_id": self.session_id,
        }
        if self.run_id is not None:
            fields["run_id"] = self.run_id
        emit_event("context", "context_compaction", **fields)
        if outcome.trigger and outcome.status in (Status.STOPPED, Status.FULL):
            outcome = replace(outcome, reason="")  # the turn stops for it, and says so
        self.changed()
        self.tell(outcome.line)


def _rounded(tokens: Fraction | None) -> int | None:
    return None if tokens is None else round(tokens)
