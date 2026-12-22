"""What a provider's server says about one request and about one model.

The contract between the provider drivers, which fill these records, and whatever
reads them. It imports the standard library only: nothing from the rest of ayder.

"Not reported" is None, never 0. A 0 the server reported stays 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType


class Stop(Enum):
    """Why a reply ended. A provider's value that is none of these is ``OTHER``."""

    END = "end"  # the model finished, a stop sequence included
    TOOL_CALLS = "tool_calls"  # it stopped to call tools
    OUTPUT_CAP = "output_cap"  # the provider names the reply cap as the cause
    WINDOW = "window"  # the provider names the context window as the cause
    LENGTH = "length"  # stopped for length; the provider does not say which limit
    OTHER = "other"  # a filter, a refusal, a pause


@dataclass(frozen=True)
class Usage:
    """One request as the server counted it. None means the server did not say."""

    prompt_tokens: int | None  # the whole request, cached part included
    completion_tokens: int | None  # everything the model wrote, reasoning included
    reasoning_tokens: int | None  # the reasoning part of it, where reported
    cached_tokens: int | None  # the part of the prompt read from cache
    stop: Stop | None
    request_chars: int | None = None  # rendered characters of the attempt that produced this reply


@dataclass(frozen=True)
class Limits:
    """A model's limits as served. None means unknown."""

    window: int | None  # one limit that prompt and reply share
    max_input: int | None  # a limit on the prompt alone
    max_output: int | None  # a limit on the reply alone
    source: Mapping[str, str]  # for each known figure, where it came from

    def __post_init__(self) -> None:
        # A read-only copy: the record never changes after it is handed out.
        object.__setattr__(self, "source", MappingProxyType(dict(self.source)))


UNKNOWN_LIMITS = Limits(None, None, None, {})


class ContextOverflow(Exception):
    """The server refused the request for its length.

    ``str()`` is the server's own wording. ``window`` and ``request`` hold only
    figures the server named. ``request_is_prompt_only`` is False where ``request``
    includes the requested output tokens.
    """

    def __init__(
        self,
        message: str,
        *,
        window: int | None = None,
        request: int | None = None,
        request_chars: int | None = None,
        request_is_prompt_only: bool = True,
    ) -> None:
        super().__init__(message)
        self.window = window
        self.request = request
        self.request_chars = request_chars
        self.request_is_prompt_only = request_is_prompt_only

    @property
    def line(self) -> str:
        """On one line: the figures, or the server's own words where one is missing."""
        if self.request is None or self.window is None:
            return " ".join(str(self).split()) or type(self).__name__
        what = (
            f"the prompt has {self.request} tokens" if self.request_is_prompt_only
            else f"the prompt and the requested reply come to {self.request} tokens"
        )
        return f"{what}, and the limit is {self.window}"
