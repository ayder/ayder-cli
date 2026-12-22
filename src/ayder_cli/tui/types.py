"""Shared types for the TUI package."""

from dataclasses import dataclass
from enum import Enum, auto


class MessageType(Enum):
    """Types of chat messages."""

    USER = "user"
    ASSISTANT = "assistant"
    THINKING = "thinking"
    TOOL_CALL = "tool_call"
    SYSTEM = "system"


class RequestKind(Enum):
    """What a request in the queue is about."""

    PROMPT = auto()  # a turn for a prompt of the user
    OTHER = auto()  # anything else that belongs to the conversation
    SWITCH = auto()  # another provider or model
    SETTING = auto()  # nothing in the conversation, so that it outlives a /clear
    CLEAR = auto()


@dataclass
class ConfirmResult:
    """Result from a tool confirmation screen."""

    action: str  # "approve", "deny", "instruct"
    instructions: str | None = None
