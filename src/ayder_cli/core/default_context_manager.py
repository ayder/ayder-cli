"""DefaultContextManager — concrete implementation for non-Ollama providers.

Extracted from the old context_manager.py monolith. Satisfies the
ContextManager Protocol defined in context_manager.py.

Import note: ContextStats is imported lazily inside get_stats() to avoid
a circular import with context_manager.py (which re-exports this class).
"""
from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from ayder_cli.core.skills import active_skills, is_skill_block, resupply_message
from ayder_cli.log import emit_event, get_logger

if TYPE_CHECKING:
    from ayder_cli.core.context_manager import ContextStats

logger = get_logger("context")

# Fallback context budget used only when neither an explicit max_context_tokens
# nor a model num_ctx is available (e.g. a bare config section in tests).
DEFAULT_MAX_CONTEXT_TOKENS = 65536

# The user message that stands in for trimmed history.
TRUNCATION_MARKER = "[... history truncated for context efficiency ...]"


class MessageTier(Enum):
    """Importance tiers for messages."""

    SYSTEM = "system"
    RECENT_USER = "recent_user"
    RECENT_ASSISTANT = "recent_assistant"
    TOOL_RESULT_CRITICAL = "tool_result_critical"
    RECENT_TOOL_RESULT = "recent_tool_result"
    OLD_ASSISTANT = "old_assistant"
    OLD_TOOL_RESULT = "old_tool_result"
    COMPRESSED = "compressed"


class TokenCounter:
    """Estimates token counts with provider-specific optimizations."""

    CHARS_PER_TOKEN = {
        "en": 4.0,
        "code": 3.5,
        "default": 4.0,
    }

    def __init__(self, model: str = "unknown", provider: str = "openai") -> None:
        self.model = model
        self.provider = provider
        self._encoder: Optional[Any] = None
        self._init_encoder()

    def _init_encoder(self) -> None:
        if self.provider not in ("openai", "anthropic"):
            return

        try:
            import tiktoken

            encoding_map = {
                "gpt-4": "cl100k_base",
                "gpt-4o": "o200k_base",
                "gpt-3.5": "cl100k_base",
                "claude": "cl100k_base",
            }

            encoding_name = None
            for prefix, enc in encoding_map.items():
                if prefix in self.model.lower():
                    encoding_name = enc
                    break

            if not encoding_name:
                encoding_name = "cl100k_base"

            self._encoder = tiktoken.get_encoding(encoding_name)
        except ImportError:
            pass

    def estimate(self, obj: Any) -> int:
        if obj is None:
            return 0

        if isinstance(obj, str):
            return self._estimate_string(obj)

        if isinstance(obj, dict):
            if "content" in obj:
                tokens = self._estimate_string(str(obj.get("content", "")))
                tokens += 4  # Role field overhead
                if "tool_calls" in obj:
                    tokens += self._estimate_string(json.dumps(obj["tool_calls"]))
                if "name" in obj:
                    tokens += 2
                return tokens
            return self._estimate_string(json.dumps(obj))

        if isinstance(obj, list):
            return sum(self.estimate(item) for item in obj) + len(obj)

        return self._estimate_string(str(obj))

    def count_messages(self, messages: list[dict]) -> int:
        total = 0
        for msg in messages:
            total += self.estimate(msg)
            total += 3
        return total

    def _estimate_string(self, text: str) -> int:
        if not text:
            return 0

        if self._encoder is not None:
            try:
                return len(self._encoder.encode(text))
            except ValueError:
                # Anticipated: tiktoken rejects content containing special-token
                # markers (e.g. "<|endoftext|>"), which ordinary LLM traffic can
                # legitimately contain. Fall back for this string only — the
                # encoder is fine and stays available for the next one.
                pass
            except Exception:  # noqa: BLE001 - residual encoder boundary: anticipated ValueError is handled above, any other tiktoken defect disables the encoder
                # Unexpected encoder failure. Log once with a stack, then disable
                # the encoder so a persistent defect can't emit a traceback per
                # message per turn for the rest of the session.
                logger.opt(exception=True).debug(
                    "Encoder failed unexpectedly on a string of length {}; "
                    "disabling it for the rest of this session",
                    len(text),
                )
                self._encoder = None

        is_code = any(c in text for c in "{}[]();=<>+-*/%&|^~!")
        chars_per_token = (
            self.CHARS_PER_TOKEN["code"] if is_code else self.CHARS_PER_TOKEN["default"]
        )

        return int(len(text) / chars_per_token) + 1

    def count_schema_tokens(self, schemas: list[dict]) -> int:
        return self.estimate(schemas)

    def count_tokens(self, text: str) -> int:
        return self._estimate_string(text)

    def count_message_tokens(self, messages: list[dict]) -> int:
        return self.count_messages(messages)


class DefaultContextManager:
    """Concrete context manager for standard OpenAI-compatible providers.

    Satisfies the ContextManager Protocol. Extracted from the original
    monolithic ContextManager class.
    """

    def __init__(self, config: Any, model: str = "unknown") -> None:
        from ayder_cli.core.config import ContextManagerConfigSection

        if hasattr(config, "context_manager"):
            self._config = config.context_manager
        elif isinstance(config, ContextManagerConfigSection):
            self._config = config
        else:
            self._config = ContextManagerConfigSection()

        # Resolve the effective context budget. An explicit max_context_tokens
        # wins; otherwise derive it from the model's num_ctx so the budget tracks
        # the real window instead of the legacy fixed default.
        configured = self._config.max_context_tokens
        num_ctx = getattr(config, "num_ctx", None)
        if isinstance(configured, int) and configured > 0:
            self._max_context_tokens = configured
            logger.info(
                "Context budget: {} tokens (explicit max_context_tokens; num_ctx={})",
                configured, num_ctx,
            )
        elif isinstance(num_ctx, int) and num_ctx > 0:
            self._max_context_tokens = num_ctx
            logger.info(
                "Context budget: {} tokens (derived from num_ctx; "
                "max_context_tokens unset)",
                num_ctx,
            )
        else:
            self._max_context_tokens = DEFAULT_MAX_CONTEXT_TOKENS
            logger.warning(
                "Context budget: could not read num_ctx or max_context_tokens; "
                "falling back to default {} tokens. Recommend setting num_ctx "
                "(or [context_manager] max_context_tokens) in your config.",
                DEFAULT_MAX_CONTEXT_TOKENS,
            )

        provider = getattr(config, "provider", "openai")
        self._counter = TokenCounter(model=model, provider=provider)

        self._messages: List[Dict[str, Any]] = []
        self._message_meta: List[Dict[str, Any]] = []

        self._compressed_count = 0
        self._pruned_count = 0
        self._last_summarization = datetime.now()
        self._cache_valid = False
        self._stats_cache: "ContextStats | None" = None

        # Frozen system prompt data (set via freeze_system_prompt)
        self._frozen_system: str = ""
        self._frozen_schemas: list[dict] = []
        self._system_tokens: int = 0
        self._schema_tokens: int = 0

        # Provider-reported token usage from update_from_response
        self._last_prompt_tokens: int = 0
        self._last_completion_tokens: int = 0
        self._compaction_count: int = 0
        self._messages_compacted: int = 0

        # Event-correlation ids. The factory that builds this manager knows
        # nothing about sessions, so ChatLoop.__init__ assigns them (C11b).
        self.session_id: str | None = None
        self.run_id: int | None = None

    # -- Protocol methods ----------------------------------------------------

    @classmethod
    def from_config(cls, cfg: Any) -> "DefaultContextManager":
        """Create a DefaultContextManager from a full app config object."""
        model = getattr(cfg, "model", "unknown")
        return cls(config=cfg, model=model)

    def freeze_system_prompt(
        self, system_content: str, tool_schemas: list[dict]
    ) -> None:
        """Lock the system prefix. Called once at session start."""
        self._frozen_system = system_content
        self._frozen_schemas = tool_schemas
        self._system_tokens = self._counter.estimate(system_content)
        self._schema_tokens = self._counter.count_schema_tokens(tool_schemas)
        self._cache_valid = False

    def update_from_response(self, usage: dict[str, int]) -> None:
        """Ingest provider-reported metrics after each LLM response.

        Unknown keys (e.g. Ollama's ``prompt_eval_ns``) are silently ignored.
        """
        self._last_prompt_tokens = usage.get("prompt_tokens", self._last_prompt_tokens)
        self._last_completion_tokens = usage.get(
            "completion_tokens", self._last_completion_tokens
        )
        self._cache_valid = False

    def should_compact(self) -> bool:
        """Whether compaction/trimming should be triggered.

        Prefers provider-reported prompt tokens (from update_from_response)
        over the TokenCounter estimator, which systematically under-counts
        JSON and tool payloads. Falls back to the estimator before the first
        response arrives. See opus47.md finding #6.
        """
        if self._last_prompt_tokens:
            ceiling = self._max_context_tokens
            return self._last_prompt_tokens >= ceiling * self._config.compaction_threshold
        return self.should_trigger_summarization()

    @property
    def budget_tokens(self) -> int:
        """The whole context budget, for display; nothing is held back from it here."""
        return self._max_context_tokens

    @property
    def estimated_prompt_tokens(self) -> int:
        """The estimate of the messages sent last, for display."""
        return self.get_stats().total_tokens

    def get_stats(self) -> "ContextStats":
        """Return current context utilization metrics (base Protocol type)."""
        # Lazy import to avoid circular dependency with context_manager.py
        from ayder_cli.core.context_manager import ContextStats

        if self._cache_valid and self._stats_cache is not None:
            return self._stats_cache

        total = self._calculate_total_tokens()
        available = max(0, self._max_context_tokens - total)
        utilization = (total / self._max_context_tokens) * 100

        self._stats_cache = ContextStats(
            total_tokens=total,
            available_tokens=available,
            utilization_percent=utilization,
            message_count=len(self._messages),
            compaction_count=self._compaction_count,
            messages_compacted=self._messages_compacted,
        )
        self._cache_valid = True
        return self._stats_cache

    # -- Core logic ----------------------------------------------------------

    def _emit_trim(self, before: int, after: int, strategy: str) -> None:
        """One `context_trim` event per real trimming operation (C11).

        An operation that drops nothing says nothing. `run_id` is present only
        inside an agent run; a parent loop omits the key rather than nulling it.
        """
        dropped = before - after
        if dropped <= 0:
            return
        fields: Dict[str, Any] = {
            "before": before,
            "after": after,
            "dropped": dropped,
            "strategy": strategy,
            "session_id": self.session_id,
        }
        if self.run_id is not None:
            fields["run_id"] = self.run_id
        emit_event("context", "context_trim", **fields)

    @property
    def reserve(self) -> int:
        return int(self._max_context_tokens * self._config.reserve_ratio)

    def count_tokens(self, text: str) -> int:
        """Legacy support."""
        return self._counter.estimate(text)

    def count_message_tokens(self, messages: List[Dict[str, Any]]) -> int:
        """Legacy support."""
        return self._counter.count_messages(messages)

    def count_schema_tokens(self, schemas: List[Dict[str, Any]]) -> int:
        """Legacy support."""
        return self._counter.estimate(schemas)

    def prepare_messages(
        self,
        messages: List[Dict[str, Any]],
        system_tokens: int = 0,
        schema_tokens: int = 0,
        max_history: int = 0,
    ) -> List[Dict[str, Any]]:
        """Return a trimmed message list that fits the context budget.

        If freeze_system_prompt() has been called, uses frozen token counts
        instead of the legacy ``system_tokens``/``schema_tokens`` params.
        """
        # Re-sync external list to internal state
        self._messages = []
        self._message_meta = []
        self._cache_valid = False

        for msg in messages:
            self.add_message(msg)

        if not self._messages:
            return []

        # Perform auto compression
        self._auto_compress()

        system_msg = (
            self._messages[0]
            if self._messages and self._messages[0].get("role") == "system"
            else None
        )

        # Use frozen data if available, otherwise fall back to params
        if self._system_tokens or self._schema_tokens:
            effective_system_tokens = self._system_tokens
            effective_schema_tokens = self._schema_tokens
        else:
            system_content = system_msg.get("content", "") if system_msg else ""
            effective_system_tokens = self._calculate_overhead(system_content, None)
            effective_schema_tokens = schema_tokens

        overhead = effective_system_tokens + effective_schema_tokens
        available = self._available_budget(overhead)

        start_idx = 1 if system_msg else 0
        history_msgs = self._messages[start_idx:]

        units = self._group_into_units(history_msgs)

        resupply: str | None = None
        if available <= 0:
            # Overhead ate the whole budget: every history message is dropped
            # except the newest unit, the request the model must see (F8).
            result = list(units[-1]) if units else []
            kept = (1 if system_msg else 0) + len(result)
            self._emit_trim(len(self._messages), kept, "budget_exhausted")
            dropped = self._dropped_skills(history_msgs, len(result))
            if dropped:
                resupply = resupply_message(dropped, names_only=True)
        else:
            result, reason = self._select_units(units, available, max_history)
            if reason is not None and self._dropped_skills(history_msgs, len(result)):
                # Trimming already changes the prefix this turn, and it removed an
                # active skill. Reserve room for every active skill's block (a
                # superset of what can be dropped) and select again, so the
                # re-supply never pushes the request over the budget. When the
                # blocks alone do not fit, only the names are re-supplied.
                every = active_skills(history_msgs)
                # The newest unit is kept whatever it costs (F8), so the blocks
                # must fit beside it; otherwise only the names are re-supplied.
                newest = self._counter.count_messages(units[-1])
                names_only = self._text_cost(resupply_message(every)) + newest > available
                reserve = self._text_cost(resupply_message(every, names_only=names_only))
                result, reason = self._select_units(units, max(available - reserve, 0), max_history)
                dropped = self._dropped_skills(history_msgs, len(result))
                if dropped:
                    resupply = resupply_message(dropped, names_only=names_only)
            # Emitted BEFORE any marker or re-supply below: those ADD a message,
            # and counting after them would under-report `dropped` by one.
            if reason is not None:
                self._emit_trim(len(history_msgs), len(result), reason)

        if resupply is not None:
            first = result[0] if result else None
            if first is not None and first.get("role") == "user" and isinstance(first.get("content"), str):
                # Merge into a copy of the first kept user message: no two user
                # messages become adjacent, and the caller's history is untouched.
                result = [{**first, "content": f"{resupply}\n\n{first['content']}"}] + result[1:]
            else:
                result.insert(0, {"role": "user", "content": f"{resupply}\n\n{TRUNCATION_MARKER}"})
        elif result and result[0].get("role") != "user":
            result.insert(0, {"role": "user", "content": TRUNCATION_MARKER})

        return ([system_msg] if system_msg else []) + result

    def _select_units(
        self,
        units: list[list[dict]],
        available: int,
        max_history: int,
    ) -> tuple[list[dict], str | None]:
        """The newest units that fit, and why selection stopped (None: all fit).

        The newest unit is always kept, even when it alone exceeds the budget
        or max_history (F8).
        """
        result: list[dict] = []
        used = 0
        messages_count = 0
        for unit in reversed(units):
            if result and max_history > 0 and messages_count + len(unit) > max_history:
                return result, "max_history"
            cost = self._counter.count_messages(unit)
            if result and used + cost > available:
                return result, "token_budget"
            result = unit + result
            used += cost
            messages_count += len(unit)
        return result, None

    def _dropped_skills(self, history: list[dict], kept: int) -> list:
        """Active skills whose block lies before the kept suffix of ``history``."""
        first_kept = len(history) - kept
        return [load for load in active_skills(history) if load.index < first_kept]

    def _text_cost(self, text: str) -> int:
        return self._counter.count_messages([{"role": "user", "content": text}])

    def truncate_tool_result(self, content: str, max_tokens: int = 2048) -> str:
        """Truncate a tool result. Delegates to module-level utility."""
        from ayder_cli.core.context_manager import truncate_tool_result

        return truncate_tool_result(content, max_chars=max_tokens * 4)

    def add_message(self, message: dict) -> None:
        self._messages.append(dict(message))

        tier = self._assign_tier(message, len(self._messages))
        token_count = self._counter.estimate(message)

        self._message_meta.append(
            {
                "tier": tier,
                "timestamp": datetime.now(),
                "original_length": len(str(message.get("content", ""))),
                "compressed": False,
                "token_count": token_count,
            }
        )
        self._cache_valid = False

    def should_trigger_summarization(self) -> bool:
        if not self._config.enabled:
            return False

        total = self._calculate_total_tokens()
        utilization = total / self._max_context_tokens
        return utilization >= self._config.compaction_threshold

    def should_trigger_compression(self) -> bool:
        if not getattr(self._config, "enable_compression", False):
            return False
        if not self._config.enabled or not self._config.compress_tool_results:
            return False

        total = self._calculate_total_tokens()
        utilization = total / self._max_context_tokens
        return utilization >= self._config.compaction_threshold

    def compress_old_results(self, age_threshold: int | None = None) -> int:
        # Compression is opt-in. Disabled by default because it destructively
        # summarizes old tool results in place and thrashes the KV cache.
        if not getattr(self._config, "enable_compression", False):
            return 0
        threshold = (
            age_threshold
            if age_threshold is not None
            else self._config.tool_result_compress_age
        )
        compressed = 0

        for i, (msg, meta) in enumerate(zip(self._messages, self._message_meta)):
            if meta["compressed"]:
                continue

            if msg.get("role") != "tool":
                continue
            if is_skill_block(msg.get("content")):
                continue  # an active skill's instructions are never summarized

            age = len(self._messages) - i
            if age <= threshold:
                continue

            content = msg.get("content", "")
            if len(content) > self._config.max_tool_result_length:
                compressed_content = self._compress_content(content, msg.get("name"))
                msg["content"] = compressed_content
                meta["compressed"] = True
                meta["original_length"] = len(content)
                meta["token_count"] = self._counter.estimate(msg)
                compressed += 1

        if compressed > 0:
            self._compressed_count += compressed
            self._cache_valid = False
            logger.info("Compressed {} old tool results", compressed)

        return compressed

    def clear(self) -> None:
        self._messages.clear()
        self._message_meta.clear()
        self._compressed_count = 0
        self._pruned_count = 0
        self._cache_valid = False

    # -- Internal helpers ----------------------------------------------------

    def _assign_tier(self, message: dict, message_index: int) -> MessageTier:
        role = message.get("role", "")
        content = str(message.get("content", ""))
        age = len(self._messages) - message_index + 1

        if role == "system":
            return MessageTier.SYSTEM
        if role == "user":
            return MessageTier.RECENT_USER
        if role == "assistant":
            return (
                MessageTier.RECENT_ASSISTANT if age <= 3 else MessageTier.OLD_ASSISTANT
            )
        if role == "tool":
            if len(content) < 200 or "error" in content.lower():
                return MessageTier.TOOL_RESULT_CRITICAL
            return (
                MessageTier.RECENT_TOOL_RESULT if age <= 5 else MessageTier.OLD_TOOL_RESULT
            )

        return MessageTier.OLD_TOOL_RESULT

    def _calculate_overhead(
        self, system_prompt: str, tool_schemas: list[dict] | None
    ) -> int:
        overhead = self._counter.estimate(system_prompt)
        if tool_schemas:
            for schema in tool_schemas:
                overhead += self._counter.estimate(schema)
        return overhead

    def _available_budget(self, overhead: int) -> int:
        reserve = int(self._max_context_tokens * self._config.reserve_ratio)
        return self._max_context_tokens - overhead - reserve

    def _auto_compress(self) -> None:
        if not getattr(self._config, "enable_compression", False):
            return
        if not self._config.compress_tool_results:
            return
        if self.should_trigger_compression():
            self.compress_old_results()

    def _compress_content(self, content: str, tool_name: str | None) -> str:
        name = tool_name or "unknown"
        length = len(content)

        if content.strip().startswith(("{", "[")):
            try:
                data = json.loads(content)
                summary = self._summarize_structure(data)
                return (
                    f"[Tool result compressed - {length} chars, tool: {name}]\n"
                    f"Summary: {summary}"
                )
            except json.JSONDecodeError:
                pass

        truncated = content[: self._config.max_tool_result_length]
        return (
            f"[Tool result truncated - {length} chars, tool: {name}]\n"
            f"{truncated}\n"
            f"... ({length - self._config.max_tool_result_length} chars omitted)"
        )

    def _summarize_structure(self, data: Any, max_depth: int = 2) -> str:
        if max_depth <= 0:
            return "..."
        if isinstance(data, dict):
            if not data:
                return "{}"
            items = []
            for k, v in list(data.items())[:5]:
                items.append(f"{k}: {self._summarize_structure(v, max_depth - 1)}")
            if len(data) > 5:
                items.append(f"... ({len(data) - 5} more keys)")
            return "{" + ", ".join(items) + "}"
        if isinstance(data, list):
            if not data:
                return "[]"
            item_summary = self._summarize_structure(data[0], max_depth - 1) if data else ""
            return f"[{len(data)} items, e.g.: {item_summary}]"
        if isinstance(data, str):
            if len(data) > 50:
                return f'"{data[:50]}..."'
            return f'"{data}"'
        return str(data)

    def _calculate_total_tokens(self) -> int:
        return sum(
            meta.get("token_count", self._counter.estimate(msg))
            for msg, meta in zip(self._messages, self._message_meta)
        )

    def _group_into_units(
        self, messages: List[Dict[str, Any]]
    ) -> List[List[Dict[str, Any]]]:
        units = []
        i = 0
        n = len(messages)

        while i < n:
            msg = messages[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                group = [msg]
                j = i + 1
                while j < n and messages[j].get("role") == "tool":
                    group.append(messages[j])
                    j += 1
                units.append(group)
                i = j
            else:
                units.append([msg])
                i += 1
        return units
