"""Conversations for the tests that start from messages, or read them."""

from __future__ import annotations

from typing import Any

from ayder_cli.context.conversation import Conversation
from ayder_cli.core.skills import conversation_of


def conversation(messages: list[dict]) -> Conversation:
    """These messages. A user message that ends them is the request of the turn to come."""
    if not messages or messages[-1]["role"] != "user":
        return conversation_of(messages)
    *earlier, prompt = messages
    owner = conversation_of(earlier)
    owner.append(prompt, request=(0, len(prompt["content"])))
    return owner


def history(owner: Any) -> list[dict]:
    """Every message of a loop's or an app's conversation, the system prompt first."""
    return owner.conversation.snapshot.messages()
