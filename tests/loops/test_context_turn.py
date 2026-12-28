"""A turn that comes near the context's end: the folds on the way, and what a refusal does (Context
2, step 13, A2, A5-A10, A22, A24-A27, R3-R5).

Real tools run over a real folder. The server counts four characters a token and 500 tokens for each
reply, see ``LimitedProvider``. Environment: local-faked. Layer: unit.
"""

from __future__ import annotations

import asyncio
import json
from math import ceil

import pytest

from ayder_cli.agents.contexts import load_conversation
from ayder_cli.agents.tool import AGENT_TOOL_DEFINITION, create_agent_handler
from ayder_cli.context.conversation import Conversation, SkillText
from ayder_cli.context.facts import ContextOverflow, Limits
from ayder_cli.core.config import Config
from ayder_cli.core.session import load_session
from ayder_cli.loops.chat_loop import ChatLoop, ChatLoopConfig, TurnOutcome
from ayder_cli.providers.base import rendered_chars
from ayder_cli.providers.request_slots import RequestSlots
from tests.agents.test_integration import calls, result_of, role, session
from tests.context.kit import calls as call_of
from tests.context.kit import result, system_of
from tests.conversations import history
from tests.core.test_session import session_file
from tests.loops.test_context_overflow import NOTICE
from tests.loops.test_context_overflow import PREFIX as TOO_LONG
from tests.loops.test_ordered_context import Folder
from tests.loops.test_thinking_phases import _phases
from tests.loops.turn_fakes import (
    TURN_TIMEOUT,
    LimitedProvider,
    RecordingCallbacks,
    RecordingRegistry,
    Stall,
    chunk,
    delta,
    make_loop,
    run_turn,
)
from tests.providers.facts_suite import wrap

REPLY = LimitedProvider.REPLY
PROMPT = "Read every file and say what they have in common."


@pytest.fixture(autouse=True)
def isolate(install_global_plugins):
    install_global_plugins()


def _window(tokens: int) -> Limits:
    return Limits(tokens, None, None, {"window": "model list"})


def _beside_tools(folder: Folder, tokens: int) -> int:
    """So many tokens and those of the tools, which every request carries."""
    tools = folder.registry.get_schemas(tags=ChatLoopConfig().tool_tags)
    return ceil(rendered_chars([], tools) / 4) + tokens


async def _turns(loop, *prompts: str) -> None:
    """Run a turn for each prompt, with the model's limits looked up as in a session."""
    loop.facts.start()
    await loop.facts.wait(loop.facts.snapshot.epoch)
    try:
        for prompt in prompts:
            loop.conversation.ask(prompt)
            await asyncio.wait_for(loop.run(), TURN_TIMEOUT)
    finally:
        await loop.facts.aclose()


def _loop(provider, folder: Folder, **config):
    return make_loop(
        provider, registry=folder.registry, messages=[{"role": "system", "content": "sys"}],
        **config,
    )


# ---- the line ----------------------------------------------------------------------------------


def _batches(folder: Folder, tokens: int = 2500) -> list[list]:
    """Twelve batches of one file each, and the reply that ends the turn."""
    files = [folder.file(f"{i:02}.txt", 4 * tokens) for i in range(12)]
    return [*([calls(file)] for file in files), [chunk("They are all alike.")]]


def _follow(loop, *, room: int | None, line: int) -> int:
    """Check every request against the one before it, and return the number of folds. ``room`` is
    the user's reply cap, and None where the longest reply since the last fold counts."""
    provider, raw = loop.llm, history(loop)

    def tokens(view: list[dict]) -> float:
        return rendered_chars(view, provider.schemas[0]) / 4

    folds = sent = pieces = 0
    last: list[dict] = []
    for kind, view, size in zip(provider.kinds, provider.requests, provider.sizes):
        pending = [*last, *raw[2 * sent : 2 * sent + 2]]
        needed = (REPLY if last else 0) if room is None else room
        assert size <= line
        if kind == "summary":
            # What the turn would have sent, or the first part of it, and one message more.
            if not pieces:
                assert tokens(pending) + needed > line and view[:-1] == pending[: len(view) - 1]
                folds += 1
            pieces += 1
            continue
        if pieces:
            system, checkpoint = view
            assert system == raw[0] and "They read the files." in checkpoint["content"]
            assert checkpoint["content"].count(PROMPT) == 1
        else:
            assert view == pending and tokens(view) + needed <= line
        last, pieces, sent = view, 0, sent + 1
    return folds


@pytest.mark.parametrize(
    "case, space, room, folds",
    [
        ("reported", 29_300, None, 1),
        ("reported", 12_900, None, 2),
        ("reply-cap", 12_900, 4096, 3),
        ("context-cap", 12_900, None, 2),
        ("input-only", 12_900, 0, 2),
        ("oversized-reply-cap", 12_900, 0, 2),
    ],
)
def test_line_between_twelve_batches(tmp_path, case, space, room, folds):
    """Baseline regression: the thirteenth request holds all twelve files, whatever the limits.
    Now a summary comes before each request that would cross the line, and before no other."""
    folder = Folder(tmp_path)
    line, config = _beside_tools(folder, space), {}
    limits = _window(line)
    if case == "input-only":
        limits = Limits(None, line, None, {})
    elif case == "context-cap":
        limits, config = _window(1_048_576), {"max_context_tokens": line}
    elif case != "reported":
        config = {"max_output_tokens": room or 20_000}
    provider = LimitedProvider(*_batches(folder), limits=limits)
    loop = _loop(provider, folder, **config)

    asyncio.run(_turns(loop, PROMPT))

    assert _follow(loop, room=room, line=line) == folds
    assert loop.outcome == TurnOutcome("completed")
    assert folder.ran == [f"{i:02}.txt" for i in range(12)]
    assert len(history(loop)) == 2 + 2 * 12 + 1
    warned = [text for text in loop.cb.system if "max_output_tokens (20,000)" in text]
    assert len(warned) == (case == "oversized-reply-cap")
    assert [text for text in loop.cb.system if "Context compacted: ~" in text] == [
        text for text in loop.cb.system if text not in warned
    ]
    assert len(loop.cb.system) == folds + len(warned)
    # The user's caps go with the summary requests as with the others.
    assert len({str(options) for options in provider.options}) == 1
    assert provider.schemas == [provider.schemas[0]] * len(provider.schemas)


@pytest.mark.parametrize("known", ["no-limit", "no-count"])
def test_no_fold_without_figures(tmp_path, known):
    """Preservation (A7, A9): with no limit, or no count, nothing is folded at any size."""
    folder = Folder(tmp_path)
    provider = LimitedProvider(
        *_batches(folder),
        **({"limits": _window(4096), "counts_from": 99} if known == "no-count" else {}),
    )
    loop = _loop(provider, folder)

    asyncio.run(_turns(loop, PROMPT))

    assert provider.kinds == ["request"] * 13 and loop.cb.system == []
    assert _follow(loop, room=None, line=1_000_000) == 0


@pytest.mark.asyncio
async def test_an_agent_ends_during_the_fold(tmp_path, monkeypatch):
    """Baseline regression (A41): there is no fold. The agent is neither stopped by one nor
    forgotten, and the model reads its result afterwards."""
    working, writing = Stall(), Stall()
    roles, agents, _, request = session(tmp_path, monkeypatch, [working, chunk("the finding")])
    role(roles)
    folder = Folder(tmp_path / "project")
    folder.registry.register_dynamic_tool(AGENT_TOOL_DEFINITION, create_agent_handler(agents))
    provider = LimitedProvider(
        [calls(("agent", {"action": "call", "name": "a", "task": "inspect"}))],
        *([calls(folder.file(name, 10_000))] for name in ("1", "2", "3", "4")),
        [calls(("agent", {"action": "read_result", "run_id": 1}))],
        [chunk("Done.")],
        summaries=([writing, chunk("They read the files.")],),
    )
    provider.named = _window(_beside_tools(folder, 10_600))
    loop, generation = _loop(provider, folder), agents.current_generation

    turn = asyncio.create_task(_turns(loop, PROMPT))
    folding = asyncio.create_task(writing.entered.wait())
    await asyncio.wait({turn, folding}, return_when=asyncio.FIRST_COMPLETED)
    folding.cancel()
    working.release.set()
    await result_of(request)
    writing.release.set()
    await turn

    assert provider.kinds == ["request"] * 5 + ["summary"] + ["request"] * 2
    assert "the finding" in str(provider.requests[-1]) and "the finding" not in str(provider.requests[-2])
    assert agents.current_generation == generation


# ---- a fold that brings nothing ----------------------------------------------------------------


@pytest.mark.parametrize("written", ["calls", "markup"])
def test_tool_only_summary_falls_through(tmp_path, written):
    """Baseline regression: no summary is asked for. One that is only a call says nothing and runs
    nothing: the request goes out as it is, and the room for a reply calls for no other fold."""
    folder = Folder(tmp_path)
    call = ("read_file", {"file_path": "extra.txt"})
    markup = "<function=read_file><parameter=file_path>extra.txt</parameter></function>"
    reply = [calls(call)] if written == "calls" else [chunk(markup)]
    batches = _batches(folder, 1200)
    provider = LimitedProvider(
        *batches[:9], batches[-1], summaries=(reply, reply),
        limits=_window(_beside_tools(folder, 12_900)),
    )
    loop = _loop(provider, folder, max_output_tokens=4096)

    asyncio.run(_turns(loop, PROMPT))

    assert provider.kinds == ["request"] * 8 + ["summary"] + ["request"] * 2
    assert provider.requests[9] == provider.requests[8][:-1]
    assert loop.cb.system == ["The context was not compacted. The model wrote no summary."]
    assert provider.sizes[-1] + 4096 > provider.named.window
    assert folder.ran == [f"{i:02}.txt" for i in range(9)]
    assert loop.outcome == TurnOutcome("completed")


# ---- a refusal ---------------------------------------------------------------------------------


@pytest.mark.parametrize("numbered", [True, False], ids=["numbered", "unnumbered"])
def test_a_refusal_after_settled_tools(tmp_path, numbered):
    """Baseline regression: the turn ends there. Now a fold in two pieces makes room, the request
    goes out once more, and no tool runs again. A figure in the refusal counts from then on."""
    folder = Folder(tmp_path)
    window = _beside_tools(folder, 12_900)
    provider = LimitedProvider(*_batches(folder), holds=window, numbered=numbered)
    loop = _loop(provider, folder)

    asyncio.run(_turns(loop, PROMPT))

    start = [*["request"] * 6, "refused request", "summary", "summary"]
    assert provider.kinds == start + (
        [*["request"] * 5, "summary", *["request"] * 2] if numbered
        else [*["request"] * 6, "refused request", "summary", "summary", "request"]
    )
    refused, first, second, again = provider.requests[6:10]
    assert first[:-1] == refused[:6]  # the prompt and two of the six batches
    assert second[2:-1] == refused[6:] and PROMPT in second[1]["content"]
    assert len(again) == 2 and again[1]["content"].count(PROMPT) == 1
    assert folder.ran == [f"{i:02}.txt" for i in range(12)]
    assert loop.outcome == TurnOutcome("completed")
    assert loop.context.budget.window == (window if numbered else None)


def _talked(provider, folder: Folder, **config):
    """A loop whose conversation has four answered questions, 2,500 tokens each."""
    loop = _loop(provider, folder, **config)
    for i in range(4):
        loop.conversation.ask(f"Question {i}?")
        loop.conversation.append({"role": "assistant", "content": f"{i}" * 10_000})
        loop.conversation.close_request()
    return loop


def _asks(loop, length: int, *, fused: bool) -> None:
    """The next prompt, of so many characters; half of it is a skill's text if it is ``fused``."""
    text = "k" * (length // 2) + "p" * (length // 2)
    load = SkillText("tidy", 0, length // 2) if fused else None
    span = (length // 2 if fused else 0, length)
    loop.conversation.append({"role": "user", "content": text}, request=span, load=load)


FUSED = pytest.mark.parametrize("fused", [False, True], ids=["prompt", "skill-and-command"])
REFUSED = TurnOutcome("failed", "context_overflow", f"{TOO_LONG}the prompt is too long.", True)


@FUSED
def test_a_prompt_refused_twice_is_left_out(tmp_path, fused):
    """Baseline regression: the first refusal ends the turn, and the prompt that the server never
    takes stays in every request after it. Now one fold is tried, and then the prompt goes."""
    folder, changed = Folder(tmp_path), []
    provider = LimitedProvider(
        [chunk("Fine.")], holds=_beside_tools(folder, 12_900), numbered=False
    )
    loop = _talked(provider, folder, skills_changed=lambda: changed.append(True))
    system = history(loop)[0]
    _asks(loop, 52_000, fused=fused)

    run_turn(loop)

    asked = [kind for kind in provider.kinds if "summary" not in kind]
    assert asked == ["refused request"] * 2 and "summary" in provider.kinds[1:-1]
    assert loop.outcome == REFUSED and loop.cb.system.count(REFUSED.message) == 1

    asyncio.run(_turns(loop, "And now?"))
    first, folded, prompt = provider.requests[-1]
    assert (first, prompt) == (system, {"role": "user", "content": "And now?"})
    assert "They read the files." in folded["content"] and "ppp" not in folded["content"]
    assert loop.outcome == TurnOutcome("completed") and changed == []


@FUSED
def test_a_fold_that_holds_the_refused_prompt_is_undone(tmp_path, fused):
    """Baseline regression: there is no fold. The server has less room when the request comes again
    than it had for the summaries. The second of them holds the prompt, and goes with it."""
    folder, changed = Folder(tmp_path), []
    room = _beside_tools(folder, 8500)
    provider = LimitedProvider([chunk("Fine.")], holds=room, numbered=False)
    loop = _talked(provider, folder, skills_changed=lambda: changed.append(True))
    before = history(loop)
    _asks(loop, 400, fused=fused)

    def less_room(line: str) -> None:
        if "compacted" in line:
            provider.holds = 1

    loop.cb.raises["on_system_message"] = less_room
    run_turn(loop)

    assert provider.kinds == ["refused request", "summary", "summary", "refused request"]
    assert "ppp" in provider.requests[-1][-1]["content"] and loop.outcome == REFUSED

    provider.holds = room
    asyncio.run(_turns(loop, "And now?"))
    view = provider.requests[-1]
    assert view[0] == before[0] and "They read the files." in view[1]["content"]
    assert view[2:] == [*before[5:], {"role": "user", "content": "And now?"}]
    assert loop.outcome == TurnOutcome("completed") and changed == []


@pytest.mark.parametrize(
    "limit, kinds",
    [
        (1, ["refused request"]),
        (2, ["refused request", "summary"]),
        (3, ["refused request", "summary", "summary"]),
        (4, ["refused request", "summary", "summary", "request"]),
        (0, ["refused request", "summary", "summary", "request"]),
    ],
    ids=["no-split", "one-piece", "no-replay", "enough", "unlimited"],
)
def test_recovery_and_iteration_budget(tmp_path, limit, kinds):
    """Baseline regression: a refusal is the end, whatever the limit. Now each summary and the
    request sent again are calls like any other, and a piece that is in place stays."""
    folder = Folder(tmp_path)
    holds = _beside_tools(folder, 8500)
    provider = LimitedProvider([chunk("Fine.")], holds=holds, numbered=False)
    loop = _talked(provider, folder, max_iterations=limit)

    asyncio.run(_turns(loop, "And now?"))

    assert provider.kinds == kinds
    pieces = kinds.count("summary")
    assert (loop.conversation.snapshot.checkpoint is not None) == (pieces > 0)
    if kinds[-1] == "request":
        assert loop.outcome == TurnOutcome("completed")
    else:
        assert loop.outcome.stage == "limit"
        assert loop.outcome.message.startswith(f"Error: stopped after {limit} LLM calls")
        assert loop.conversation.snapshot.view()[-1]["content"].endswith("And now?")


@pytest.mark.parametrize("limit", [2, 3])
def test_a_fold_before_the_request_is_charged(tmp_path, limit):
    """Baseline regression: one call is all the second turn makes. Its two summaries leave a call
    for the request or they do not."""
    folder = Folder(tmp_path)
    provider = LimitedProvider(
        [chunk("z" * 10_000)], [chunk("Fine.")], limits=_window(_beside_tools(folder, 12_000))
    )
    loop = _talked(provider, folder, max_iterations=limit)

    asyncio.run(_turns(loop, "And now?", "And then?"))

    done = limit == 3
    assert provider.kinds == ["request", "summary", "summary", *["request"] * done]
    assert loop.outcome.stage == (None if done else "limit")


class Busy(RequestSlots):
    """One slot, which says when somebody asks for it."""

    def __init__(self) -> None:
        super().__init__(1)
        self.asked = asyncio.Event()

    def hold(self, limit_from=None):
        self.asked.set()
        return super().hold(limit_from)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrappers", [1, 2])
@pytest.mark.parametrize("ends", ["cancelled", "cleared", "answered", "retried"])
async def test_a_request_counts_when_the_driver_gets_it(ends, wrappers):
    """Baseline regression (M:48, R4): a request that waits for its slot is counted, and stays so
    when the turn is cancelled there. After /clear it even goes out once the slot is free."""
    slots, failed = Busy(), [[ConnectionError("reset")]] if ends == "retried" else []
    server = LimitedProvider(*failed, [chunk("Fine.")])
    provider = wrap(server, slots=slots)
    if wrappers == 2:
        provider = wrap(provider)
    loop = make_loop(provider, max_iterations=1)

    def counts() -> tuple[int, int, int]:
        progress = loop.conversation.snapshot.progress
        return server.calls, progress.requests_since_compaction, loop.context.allowance.made

    async with slots.hold():
        slots.asked.clear()
        turn = asyncio.create_task(loop.run())
        await slots.asked.wait()
        assert counts() == (0, 0, 0)
        if ends == "cancelled":
            turn.cancel()
            await asyncio.wait({turn})
        elif ends == "cleared":
            loop.cb.cancelled = True
            loop.conversation.clear("anew")
    await asyncio.wait({turn})

    assert counts() == {"answered": (1, 1, 1), "retried": (2, 1, 1)}.get(ends, (0, 0, 0))
    assert loop.outcome == TurnOutcome("completed" if ends in ("answered", "retried") else "cancelled")
    assert turn.cancelled() == (ends == "cancelled") and slots.in_use == 0


def test_a_drivers_own_retry_is_not_charged(tmp_path):
    """Preservation (R4): the request that failed on the way and the one that got through are one
    call of the turn."""
    provider = LimitedProvider([ConnectionError("reset")], [chunk("Fine.")])
    loop = _talked(wrap(provider), Folder(tmp_path), max_iterations=1)

    asyncio.run(_turns(loop, "And now?"))

    assert provider.calls == 2 and loop.outcome == TurnOutcome("completed")


def test_a_failed_summary_ends_the_turn(tmp_path):
    """Baseline regression: the turn ends with the refusal. The provider's failure is the reason
    now: nothing else is sent, and the piece that was in place stays."""
    folder = Folder(tmp_path)
    provider = LimitedProvider(
        [chunk("Fine.")], holds=_beside_tools(folder, 8500), numbered=False,
        summaries=("They read the files.", [chunk("They re"), RuntimeError("boom")]),
    )
    loop = _talked(provider, folder)

    asyncio.run(_turns(loop, "And now?"))

    assert loop.outcome == TurnOutcome("failed", "llm", "Error: boom", reported=True)
    assert provider.kinds == ["refused request", "summary", "summary"]
    assert loop.cb.system == ["The compaction was interrupted.", "Error: boom"]
    view = loop.conversation.snapshot.view()
    assert "They read the files." in view[1]["content"] and "They re" not in str(view[2:])

    asyncio.run(_turns(loop, "Go on."))
    assert provider.requests[-1][: len(view)] == view
    assert loop.outcome == TurnOutcome("completed")


def test_a_reply_broken_off_by_a_refusal(tmp_path):
    """Baseline regression: the turn ends. What was shown of the first reply is not part of the
    second: the user is told, and the call it began is closed."""
    cut_off = [
        chunk("Half an "), chunk(calls=[delta("c1", "read_file", '{"file')]),
        ContextOverflow("the prompt is too long"),
    ]
    provider = LimitedProvider(cut_off, [chunk("A whole answer.")])
    loop = _talked(provider, Folder(tmp_path))

    asyncio.run(_turns(loop, "And now?"))

    assert loop.outcome == TurnOutcome("completed")
    assert history(loop)[-1] == {"role": "assistant", "content": "A whole answer."}
    shown = [
        (name, args[0]) for name, args in loop.cb.calls
        if name == "on_assistant_content" or args[:1] == (NOTICE,)
    ]
    assert shown == [
        ("on_assistant_content", "Half an "), ("on_system_message", NOTICE),
        ("on_assistant_content", "A whole answer."),
    ]
    [[text]] = loop.cb.completes_by_key().values()
    assert (text.status, str(text)) == (
        "not_run", "Tool call was not run because the server refused the request."
    )
    assert _phases(loop.cb) == [
        "thinking_start", "thinking_stop", "assistant_content",
        "thinking_start", "thinking_stop", "assistant_content",
    ]


# ---- a batch that does not fit, behind messages shorter than any summary -------------------------

HELLO = "Hello! How can I help you today?"
# What a model writes about a greeting is longer than the greeting.
ABOUT_IT = "The user greeted the assistant. " * 12


@pytest.mark.parametrize("greetings", [1, 2, 3])
@pytest.mark.parametrize("way", ["refused", "switched", "resumed", "asked"])
def test_a_batch_behind_greetings(tmp_path, way, greetings):
    """Baseline regression (A23, R13): the fold ends at the first greeting, which no summary makes
    shorter. Every later prompt is refused, and /compact brings nothing. Now a note takes the place
    of the batch, the greetings stay word for word, and the next prompt is answered.

    refused: the request with the result is too long, for a server that names no limits before.
    switched: the next model is smaller. resumed: from a file without figures. asked: and /compact.
    """
    folder = Folder(tmp_path)
    large = folder.file("large.txt", 16_000)
    holds = _beside_tools(folder, 1500)
    small = LimitedProvider([chunk("Fine.")], holds=holds, summaries=(ABOUT_IT,) * 9)
    hello, read = [chunk(HELLO)], [calls(large)]
    prompts = ["Hi"] * greetings + ["Read it."]
    if way == "refused":
        small.iterations = [*[hello] * greetings, read, [chunk("Fine.")]]
        loop = _loop(small, folder)
        asyncio.run(_turns(loop, *prompts))
        kinds = [*["request"] * (greetings + 1), "refused request", "summary"]
    else:
        said = [chunk("It is one letter, over and over. " * 12)]
        roomy = LimitedProvider(*[hello] * greetings, read, said, limits=_window(100_000))
        loop = _loop(roomy, folder)
        asyncio.run(_turns(loop, *prompts))
        assert loop.outcome == TurnOutcome("completed")
        if way == "switched":
            small.named = _window(holds)
            loop.llm, loop.config.model = small, "small"
            loop.switch_facts(Config(provider="small", driver="openai"))
            kinds = ["summary"]
        else:
            stem = session_file(tmp_path, messages=history(loop), model="m").stem
            before = load_session(stem, tmp_path).conversation
            loop = ChatLoop(small, folder.registry, before, ChatLoopConfig(), RecordingCallbacks())
            kinds = ["refused summary" if way == "asked" else "refused request", "summary"]
    if way == "asked":
        asyncio.run(loop.compact())
        # The batch had a reply, which a summary of the whole takes in.
        kinds.append("summary")
    elif way != "refused":
        asyncio.run(_turns(loop, "And now?"))
    raw, now = history(loop), loop.conversation.snapshot

    assert small.kinds == kinds
    [batch] = [i for i, message in now.read() if message["role"] == "tool"]
    assert (now.covered, len(raw)) == (len(now) if way == "asked" else batch + 1, len(now) + 1)
    if way == "asked":
        assert loop.cb.system[-1].startswith("Context compacted: ")
        kept = small.requests[-1][1]["content"]
    else:
        assert loop.outcome.stage == "context_overflow" and "~4,0" in loop.outcome.message
        kept = now.checkpoint.text
    assert kept.count(HELLO) == greetings
    assert kept.count("Read it.") == 1 and 'read_file(file_path="large.txt")' in kept
    assert "xxx" not in kept and "The user greeted" not in kept
    again = Conversation.restore(json.loads(json.dumps(loop.conversation.capture()))).snapshot
    assert (again.view(), again.messages()) == (now.view(), raw)

    asyncio.run(_turns(loop, "And then?"))
    assert loop.outcome == TurnOutcome("completed") and small.kinds == [*kinds, "request"]
    assert small.requests[-1][: len(now.view())] == now.view() and history(loop)[: len(raw)] == raw


def _greeted(*more: dict, system: str = "sys") -> list[dict]:
    """The messages of a file: a greeting, a request and what came of it."""
    return [
        {"role": "system", "content": system}, {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": HELLO}, {"role": "user", "content": "Read everything."},
        *more,
    ]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("readable", [True, False], ids=["text", "image"])
def test_a_message_in_parts_behind_a_greeting(version, readable):
    """Baseline regression (R13): a file may hold a message as a list of parts. The turn fails as
    if the provider had, with nothing folded. Now its text is kept. A part that is no text cannot
    be, so all stays, and the turn says why."""
    parts = [{"type": "text", "text": "Remember me"}, {"type": "text", "text": "and this"}]
    if not readable:
        parts[1] = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}}
    record = {"messages": _greeted(
        {"role": "user", "content": parts}, call_of("read_file"), result("read_file", "z" * 32_000)
    )}
    if version == 2:
        record = json.loads(json.dumps(load_conversation(record, 1).capture()))
    provider = LimitedProvider([chunk("Fine.")], holds=4096, summaries=(ABOUT_IT,))
    loop = ChatLoop(
        provider, RecordingRegistry(), load_conversation(record, version), ChatLoopConfig(),
        RecordingCallbacks(),
    )
    before = loop.conversation.snapshot
    asyncio.run(_turns(loop, "Go"))

    assert loop.outcome.stage == "context_overflow" and "read_file" in loop.outcome.message
    assert provider.kinds == ["refused request", "summary"]
    now, raw = loop.conversation.snapshot, history(loop)
    if not readable:
        assert "some messages before it cannot be quoted" in loop.outcome.message
        assert (now.checkpoint, now.view()) == (None, before.view())
        return
    assert now.covered == 6 and "user:\nRemember me\nand this\n\n" in now.checkpoint.summary
    again = Conversation.restore(json.loads(json.dumps(loop.conversation.capture()))).snapshot
    assert (again.view(), again.messages()) == (now.view(), raw)
    asyncio.run(_turns(loop, "And then?"))
    assert loop.outcome == TurnOutcome("completed")
    assert provider.requests[-1] == [*now.view(), {"role": "user", "content": "And then?"}]


def _call_with(**function) -> dict:
    return {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "a", "type": "function", "function": function}],
    }


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("where", ["before", "too-long"])
@pytest.mark.parametrize("odd", [
    pytest.param(_call_with(name="glob"), id="no-arguments"),
    pytest.param(_call_with(arguments="{}"), id="no-name"),
    pytest.param(_call_with(name="glob", arguments={"pattern": "*"}), id="arguments-parsed"),
    pytest.param({"role": "assistant", "content": False}, id="false"),
    pytest.param({"role": "assistant", "content": {}}, id="empty-object"),
    pytest.param({"role": "assistant", "content": 0}, id="zero"),
    pytest.param({"role": "assistant", "content": True}, id="true"),
    pytest.param({"role": "assistant", "content": 5}, id="five"),
    pytest.param({**_call_with(name="glob", arguments="{}"), "content": False}, id="false-and-call"),
    pytest.param({**_call_with(name="glob", arguments="{}"), "content": {}}, id="empty-object-and-call"),
    pytest.param({**_call_with(name="glob", arguments="{}"), "content": 0}, id="zero-and-call"),
])
def test_a_file_with_messages_of_another_shape(odd, where, version):
    """Baseline regression (R13): what a note would have to quote or describe is not what ayder
    writes. The turn fails as if the provider had, or before it asks, or the content is lost. Now
    all stays, and the turn says why. Preservation: zero, and each content beside a call, where
    they come before what is too long."""
    is_call = "tool_calls" in odd
    if where == "before":
        rest = [odd, *[result("glob", "Keep")] * is_call, call_of("read_file"), result("read_file", "z" * 32_000)]
        rest = [{**m, "tool_call_id": "a"} if m.get("name") == "glob" else m for m in rest]
    elif is_call:
        rest = [odd, {**result("glob", "z" * 32_000), "tool_call_id": "a"}]
    else:
        rest = [{**odd, "reasoning_content": "z" * 32_000}]
    record = {"messages": _greeted(*rest)}
    if version == 2:
        record = json.loads(json.dumps(load_conversation(record, 1).capture()))
    provider = LimitedProvider([chunk("Fine.")], holds=4096, summaries=(ABOUT_IT,))
    loop = ChatLoop(
        provider, RecordingRegistry(), load_conversation(record, version), ChatLoopConfig(),
        RecordingCallbacks(),
    )
    before, raw = loop.conversation.snapshot, history(loop)
    asyncio.run(_turns(loop, "Go"))

    now, said = loop.conversation.snapshot, loop.outcome.message
    assert loop.outcome.stage == "context_overflow" and "~8,0" in said
    assert provider.kinds == ["refused request", "summary"] and history(loop)[: len(raw)] == raw
    assert (now.checkpoint, now.covered, now.view()) == (None, 0, before.view())
    assert ("cannot be quoted" if where == "before" else "no note can say what they are") in said


@pytest.mark.parametrize("content", [
    pytest.param({}, id="without"),
    pytest.param({"content": None}, id="none"),
    pytest.param({"content": [{"type": "text", "text": "See"}]}, id="text-part"),
])
@pytest.mark.parametrize("folded", [False, True], ids=["greeted", "folded"])
def test_a_file_with_a_request_that_is_no_text(folded, content):
    """Baseline regression (R13, M:206, J123): the request of the batch that is too long has no
    text in the file, behind a greeting or behind a summary of it. The turn fails as if the
    provider had, or the note quotes the parts as Python writes them. Now the note says what it
    is, and the conversation goes on."""
    messages = _greeted(call_of("read_file"), result("read_file", "z" * 32_000))
    kept = load_conversation({"messages": messages}, 1)
    if folded:
        kept.install(kept.snapshot.folded(2, "They said hello.").checkpoint)
    record = json.loads(json.dumps(kept.capture()))
    del record["messages"][2]["content"]
    record["messages"][2].update(content)
    provider = LimitedProvider([chunk("Fine.")], holds=4096, summaries=(ABOUT_IT,))
    loop = ChatLoop(
        provider, RecordingRegistry(), load_conversation(record, 2), ChatLoopConfig(),
        RecordingCallbacks(),
    )
    raw = history(loop)
    asyncio.run(_turns(loop, "Go"))

    assert loop.outcome.stage == "context_overflow"
    now = loop.conversation.snapshot
    assert now.covered == 5 and history(loop)[: len(raw)] == raw
    assert "ot summarized, for its length: a request of the user, " in now.checkpoint.text
    assert ", with ~0 of 4,096 tokens left for a summary" in now.checkpoint.text
    assert ("They said hello." if folded else HELLO) in now.checkpoint.text
    asyncio.run(_turns(loop, "And then?"))
    assert loop.outcome == TurnOutcome("completed")


# ---- batches that fit one by one, behind a greeting ---------------------------------------------

SHORT = "The user greeted the assistant, which greeted the user back and offered its help."


def _medium(batches: int, **more) -> ChatLoop:
    """A greeting and batches of 3,000 tokens each, for a server that holds 9,469."""
    results = [
        message for i in range(batches)
        for message in (call_of("read_file", prefix=f"{i}-"), result("read_file", "z" * 12_000, f"{i}-"))
    ]
    config = {name: more.pop(name) for name in ("max_iterations",) if name in more}
    provider = LimitedProvider([chunk("Fine.")], holds=9469, summaries=(SHORT,) * 30, **more)
    return make_loop(provider, messages=_greeted(*results, system=system_of(14_000)), **config)


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("batches", [6, 10])
def test_batches_behind_a_greeting(batches, numbered):
    """Baseline regression (R14): halving ends at the greeting, and every prompt from there on
    costs a summary and is refused. Now a size between the two is found, and all of them are
    answered. A server that names no figures says itself which sizes are too long."""
    loop = _medium(batches, numbered=numbered)
    asyncio.run(_turns(loop, "Go", "Go", "Go"))

    assert loop.outcome == TurnOutcome("completed")
    *folding, first, second, third = loop.llm.kinds
    assert [first, second, third] == ["request"] * 3 and folding[0] == "refused request"
    assert set(folding[1:]) == ({"summary"} if numbered else {"summary", "refused summary"})
    now = loop.conversation.snapshot
    assert now.compactions == 1 and "Not summarized" not in now.checkpoint.text
    assert [m["content"] for m in history(loop) if m["content"] == "Fine."] == ["Fine."] * 3


def test_each_try_is_a_call_of_the_turn():
    """Baseline regression (R4, R14): the turn ends at its limit wherever that is in the search,
    with the pieces that are in place, and one call less than it takes is not enough."""
    enough = _medium(6)
    asyncio.run(_turns(enough, "Go"))
    kinds = enough.llm.kinds
    assert enough.outcome == TurnOutcome("completed") and len(kinds) > 4
    for limit in range(1, len(kinds) + 1):
        loop = _medium(6, max_iterations=limit)
        asyncio.run(_turns(loop, "Go"))
        assert loop.llm.kinds == kinds[:limit]
        # The first summary, of the greeting, is not shorter than it. The second is put in place.
        assert (loop.conversation.snapshot.checkpoint is not None) == (limit > 2)
        assert loop.outcome.stage == (None if limit == len(kinds) else "limit")


class Denser(LimitedProvider):
    """From its second summary on, this server counts a token for every eight characters."""

    def answer(self, messages, tools):
        given = super().answer(messages, tools)
        if "summary" in self.kinds:
            self.per = 8
        return given


def _denser(**config) -> ChatLoop:
    loop = _medium(7, **config)
    summaries = (SHORT, "z" * 14_000, *[SHORT] * 9)
    loop.llm = Denser([chunk("Fine.")], holds=9469, summaries=summaries)
    return loop


def test_a_try_that_counts_less_makes_room_for_a_longer_one():
    """Baseline regression (R14, J119): the summary of one batch is longer than it, and by its
    count four fit where two did not. The turn gives up at the two. Now it goes on up to what fits,
    asks for nothing twice, sends the prompt once more, and pays for each of these."""
    loop = _denser()
    asyncio.run(_turns(loop, "Go"))
    kinds, views = loop.llm.kinds, [json.dumps(view) for view in loop.llm.requests]

    assert loop.outcome == TurnOutcome("completed")
    assert kinds == ["refused request", *["summary"] * (len(kinds) - 2), "request"]
    assert len(set(views)) == len(views) == loop.context.allowance.made

    for limit in (len(kinds) - 1, len(kinds)):
        loop = _denser(max_iterations=limit)
        asyncio.run(_turns(loop, "Go"))
        assert loop.llm.kinds == kinds[:limit]
        assert loop.outcome.stage == (None if limit == len(kinds) else "limit")
