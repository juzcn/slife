"""The three per-call meta-parameters, and the background they open onto.

One file for `_timeout`, `_async` and `_approve`, because they are one
mechanism: three names the loop reads off every call and strips before dispatch
(`slife.libs.agent.tools`), and the behaviours they select — who enforces a deadline, where
a result goes, who is asked before a call runs.

The assertions are the mechanism's own rules: garbage `_timeout` must not kill a
run, `0` never means "no bound" and never reaches a tool as an instant kill, a
tool that declares its own `timeout` is never wrapped, and a denied call runs
nothing and mounts nothing.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fakes import FakeBackend, ListObserver, ScriptedTurn, poll_until, text_turn

import slife.libs.harness.async_tasks as async_tasks
from slife.libs.agent.events import ToolCallFinished, ToolCallStarted
from slife.libs.agent.loop import DENIED, AgentLoop
from slife.libs.agent.messages import Message, StreamChatResult, ToolCall, ToolSpec
from slife.libs.agent.tools import (
    APPROVE_PARAM,
    META_PROPERTIES,
    META_PROPERTIES_ORG,
    TIMEOUT_PARAM,
    ApprovalRequest,
    ApprovalVerdict,
    Tool,
    ToolAnswer,
    ToolFailed,
    ToolRegistry,
    advertised,
    bind_timeout,
    read_approval,
    read_timeout,
)
from slife.libs.harness.async_tasks import (
    CANCELLED,
    CHECK_ASYNC,
    FINISHED,
    MARKER_PREFIX,
    RUNNING,
    cancel_async,
    channel_for,
    check_async,
    marker,
)
from slife.libs.plugin.audience import conversation_key

pytestmark = pytest.mark.unit


# ── helpers ───────────────────────────────────────────────────────────────────


def a_tool(name: str, run, **properties: Any) -> Tool:
    """One tool, with whatever `properties` its schema should declare.

    A `timeout` property is what makes a tool "native" to the loop
    (`slife.libs.agent.tools.declares_timeout`), so the tests that care say so here rather
    than in a second helper.
    """
    parameters: dict[str, Any] = {"type": "object"}
    if properties:
        parameters["properties"] = properties
    return Tool(
        spec=ToolSpec(name=name, description="", parameters=parameters), run=run
    )


async def collected(_text: str, _channel: str) -> bool:
    """A hand-back that goes nowhere — for tests about the *other* half of `_async`."""
    return True


def tool_reply(*calls: ToolCall) -> ScriptedTurn:
    """A scripted response that asks for tools, then stops."""
    return ScriptedTurn(
        result=StreamChatResult(tool_calls=tuple(calls), stop_reason="tool_calls")
    )


def one(call: ToolCall, tools: list[Tool], **kwargs: Any) -> AgentLoop:
    """A loop that calls `call` and then answers — the shortest run there is."""
    return AgentLoop(
        FakeBackend(tool_reply(call), text_turn("done")),
        ToolRegistry(tools),
        **kwargs,
    )


def tool_message(messages: list[Message]) -> str:
    """The text the model was handed for its own call in this run.

    The *model's* tool message, not a harness pair's: a run that called a tool
    ends with the `_check_new_answer` pair whose tool result is the answer, so
    the last tool message is not the call's result.
    """
    from slife.libs.agent.tools import is_harness_call

    call_ids = {
        call.id
        for message in messages
        if message.role == "assistant"
        for call in message.tool_calls
        if not is_harness_call(call.id)
    }
    for message in reversed(messages):
        if message.role == "tool" and message.tool_call_id in call_ids:
            return str(message.content or "")
    raise AssertionError("no tool message in this run")


def marker_fields(text: str) -> dict[str, Any]:
    """The JSON out of the marker a background result wears."""
    assert text.startswith(MARKER_PREFIX), text
    return json.loads(text[len(MARKER_PREFIX) : text.index("]")])


@pytest.fixture(autouse=True)
def empty_registry():
    """A process-wide registry, emptied around every test.

    `slife.libs.harness.async_tasks` is the process's — that is the design — so a test that
    leaves a task behind would be a task the next test can see under an id it
    never made.
    """
    async_tasks._tasks.clear()  # noqa: SLF001 - the registry is the thing under test
    yield
    async_tasks._tasks.clear()  # noqa: SLF001


# ── `_timeout` ────────────────────────────────────────────────────────────────


def test_the_advertised_timeout_schema_requires_a_positive_number() -> None:
    """The schema carries the lower bound, not only the description's sentence.

    The loop still refuses `0`, negatives and non-numbers before dispatch; the
    schema states the same bound where the model writes the argument.  The
    finite half cannot be JSON Schema and stays the loop's check.
    """
    assert META_PROPERTIES[TIMEOUT_PARAM]["exclusiveMinimum"] == 0
    tool = a_tool("anything", None)
    advertised_tool = advertised(tool.spec)
    schema = advertised_tool.parameters["properties"][TIMEOUT_PARAM]
    assert schema["exclusiveMinimum"] == 0
    assert schema["type"] == "number"


@pytest.mark.asyncio
async def test_a_timeout_bounds_a_call_that_has_no_bound_of_its_own() -> None:
    """The number the model asked for is the number that fires."""
    never = asyncio.Event()

    async def hangs(_arguments: dict[str, Any]) -> str:
        await never.wait()
        return "never"

    call = ToolCall(id="1", name="hangs", arguments={"_timeout": 0.05})
    messages: list[Message] = []
    await one(call, [a_tool("hangs", hangs)]).run(messages)

    assert tool_message(messages) == "Error: Tool 'hangs' timed out (0.05s)."


@pytest.mark.asyncio
async def test_an_unreadable_timeout_is_reported_and_the_tool_never_runs() -> None:
    """**A bound nobody can read is not "no bound".**  The call is the answer.

    Running the tool anyway, unbounded, would ignore a number the model wrote
    and let a call outlive anything the model meant.  The tool is never
    dispatched and the sentence names the parameter and the value, so the model
    can write one this system can honour.
    """
    ran: list[str] = []

    async def quick(_arguments: dict[str, Any]) -> str:
        ran.append("ran")
        return "ran"

    for written in ("5 seconds", "x", 0, -1, True):
        messages: list[Message] = []
        call = ToolCall(id="1", name="quick", arguments={"_timeout": written})
        await one(call, [a_tool("quick", quick)]).run(messages)
        answer = tool_message(messages)
        assert answer.startswith(
            "Error: tool call 'quick' was not run: `_timeout` must be a positive, "
            "finite number"
        ), (written, answer)
        assert repr(written) in answer, written
    assert ran == [], "the tool was dispatched with a bound it could not honour"

    # Omitted and an explicit null are "nobody said": the call runs.
    for arguments in ({}, {"_timeout": None}):
        messages = []
        await one(
            ToolCall(id="1", name="quick", arguments=arguments),
            [a_tool("quick", quick)],
        ).run(messages)
        assert tool_message(messages) == "ran", arguments


@pytest.mark.asyncio
async def test_a_tool_with_its_own_timeout_is_never_wrapped() -> None:
    """Native tools self-enforce, and the loop's bound is not a second timer.

    `_timeout: 7` reaches the tool as its own argument, and a `_timeout` that
    truncates to zero is dropped rather than forwarded: the tools that read this
    argument document "0 = your default", and one of them would fire instantly on
    it.
    """
    seen: list[dict[str, Any]] = []

    async def native(arguments: dict[str, Any]) -> str:
        seen.append(dict(arguments))
        return "ran"

    tool = a_tool("native", native, timeout={"type": "integer"})

    messages: list[Message] = []
    await one(ToolCall(id="1", name="native", arguments={"_timeout": 7}), [tool]).run(
        messages
    )
    assert seen[-1] == {"timeout": 7}

    await one(ToolCall(id="2", name="native", arguments={"_timeout": 0.4}), [tool]).run(
        messages
    )
    # Truncated to 0 → removed, so the tool's own default governs.
    assert seen[-1] == {}


@pytest.mark.asyncio
async def test_a_bare_timeout_on_a_tool_without_one_is_read_and_stripped() -> None:
    """The model's habit of appending `timeout` is answered, not forwarded.

    A tool server validates its parameters, and an argument its schema does not
    declare makes it refuse the WHOLE call.  So a bare `timeout` becomes this
    call's bound and never reaches the tool.
    """
    never = asyncio.Event()
    seen: list[dict[str, Any]] = []

    async def hangs(arguments: dict[str, Any]) -> str:
        seen.append(dict(arguments))
        await never.wait()
        return "never"

    call = ToolCall(id="1", name="hangs", arguments={"e": "1", "timeout": 0.05})
    messages: list[Message] = []
    await one(call, [a_tool("hangs", hangs)]).run(messages)

    assert tool_message(messages) == "Error: Tool 'hangs' timed out (0.05s)."
    assert seen and seen[0] == {"e": "1"}


@pytest.mark.asyncio
async def test_a_bare_timeout_is_stripped_even_when_timeout_was_also_given() -> None:
    """**Both spellings at once, and the bare one still never reaches the tool.**

    The harness's `_timeout` wins, but winning is not the same as excusing the
    other key: a tool that does not declare `timeout` refuses the whole call for
    an argument its schema does not have, so the bare key has to come out
    whether or not `_timeout` was written.  The call that writes both is the one
    where the bare key must still come out.
    """
    seen: list[dict[str, Any]] = []

    async def capture(arguments: dict[str, Any]) -> str:
        seen.append(dict(arguments))
        return "ran"

    call = ToolCall(
        id="1", name="capture", arguments={"e": "1", "_timeout": 30, "timeout": 60}
    )
    await one(call, [a_tool("capture", capture)]).run([])

    assert seen[0] == {"e": "1"}, "neither spelling is the tool's business"


@pytest.mark.asyncio
async def test_the_meta_parameters_reach_the_history_but_not_the_tool() -> None:
    """The strip is a copy: what the model said is what the conversation keeps."""
    seen: list[dict[str, Any]] = []

    async def capture(arguments: dict[str, Any]) -> str:
        seen.append(dict(arguments))
        return "ran"

    call = ToolCall(id="1", name="capture", arguments={"e": "2", "_timeout": 3})
    messages: list[Message] = []
    loop = one(call, [a_tool("capture", capture)])
    await loop.run(messages)

    assert seen == [{"e": "2"}]
    assistant = next(m for m in messages if m.role == "assistant" and m.tool_calls)
    assert assistant.tool_calls[0].arguments == {"e": "2", "_timeout": 3}


# ── `_async` ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_background_call_answers_a_marker_naming_the_call() -> None:
    """The reply is the marker naming all four things, under the sentence that
    says the task started."""

    async def slow(_arguments: dict[str, Any]) -> str:
        return "the answer"

    call = ToolCall(id="call-7", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    await one(call, [a_tool("slow", slow)], deliver=collected).run(messages)

    fields = marker_fields(tool_message(messages))
    assert fields["call_id"] == "call-7"
    assert fields["tool"] == "slow"
    assert fields["status"] == RUNNING
    assert len(fields["task_id"]) == 8
    assert "✓ Async task started." in tool_message(messages)


@pytest.mark.asyncio
async def test_a_background_result_is_handed_back_to_the_conversation() -> None:
    """The result arrives on its own, wearing the status that says what it is.

    Pushed rather than polled: the delivery is the whole point of the mode, and
    what `check_async` answers afterwards is *where the call is*, not what it
    said.
    """
    delivered: list[str] = []
    channels: list[str] = []

    async def deliver(text: str, channel: str) -> bool:
        delivered.append(text)
        channels.append(channel)
        return True

    async def slow(_arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0)
        return "the answer"

    call = ToolCall(id="call-1", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    loop = one(call, [a_tool("slow", slow)], deliver=deliver)
    await loop.run(messages)

    task_id = marker_fields(tool_message(messages))["task_id"]
    for _ in range(50):  # the background task, not this one, is doing the work
        if delivered:
            break
        await asyncio.sleep(0)

    assert delivered, "the result was never handed back"
    # Which call it answers rides the channel as well as the marker, so the
    # bubble a person sees names the tool (`slife.libs.harness.async_tasks.channel_for`).
    assert channels == [channel_for("slow")]
    fields = marker_fields(delivered[0])
    assert fields["status"] == FINISHED
    assert fields["task_id"] == task_id
    assert "the answer" in delivered[0]

    # **The raw output is released with the delivery.**  `asyncio` keeps a
    # task's return value on the task object, and `Task.handle` is held in the
    # registry until the model polls — so returning the result kept a *pre-fit*
    # copy of every delivered answer alive for the process, defeating the
    # release `hand_back` had just made.
    held = async_tasks._tasks[task_id]
    for _ in range(50):
        if held.handle.done():
            break
        await asyncio.sleep(0)
    assert held.result == ""
    assert held.handle.result() == "", "the delivered output is still reachable"

    # And the status query says so, without repeating the result: it was already
    # delivered, and a result read twice is a result the model keeps paying for.
    answer = await check_async({"task_id": task_id})
    assert answer["status"] == FINISHED
    assert answer["call_id"] == "call-1" and answer["tool"] == "slow"
    assert "result" not in answer, "the answer was already handed over"


@pytest.mark.asyncio
async def test_a_background_task_is_readable_only_in_its_conversation() -> None:
    """**A task id is not a capability.**

    The registry is the process's, so one agent's model can name another
    conversation's id if it learns or guesses it.  The task carries the
    conversation it was scheduled in, and both tools answer only there — the
    wrong-conversation refusal is the same sentence as an unknown id, so it
    cannot confirm that the id exists either.  It must also refuse without
    touching the work.
    """
    released = asyncio.Event()

    async def slow(_arguments: dict[str, Any]) -> str:
        await released.wait()
        return "the answer"

    call = ToolCall(id="call-scope", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    home_scope = ("home", "jack", "")
    loop = one(call, [a_tool("slow", slow)], background_scope=home_scope)
    await loop.run(messages)
    task_id = marker_fields(tool_message(messages))["task_id"]
    task = async_tasks._get_task(task_id)
    assert task is not None

    foreign = ("home", "jill", "")
    with pytest.raises(ToolFailed):
        await check_async({"task_id": task_id}, scope=foreign)
    with pytest.raises(ToolFailed):
        await cancel_async({"task_id": task_id}, scope=foreign)

    answer = await check_async({"task_id": task_id}, scope=home_scope)
    assert answer["status"] == RUNNING, "a foreign cancel must not stop the work"

    released.set()
    for _ in range(50):
        if task.handle.done():
            break
        await asyncio.sleep(0)
    # A caller that names no conversation — the library's own — still reads it.
    answer = await check_async({"task_id": task_id})
    assert answer["status"] == FINISHED
    assert answer["result"] == "the answer"


@pytest.mark.asyncio
async def test_an_undelivered_result_stays_readable() -> None:
    """A hand-back that could not land is kept, rather than lost with it.

    The two "no" answers are both possible in production — a window not showing
    that agent, an agent server that refused — and the fallback road under the
    fallback road is the point of keeping the text.
    """

    async def never_delivers(_text: str, _channel: str) -> bool:
        return False

    async def slow(_arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0)
        return "lost unless kept"

    call = ToolCall(id="call-2", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    loop = one(call, [a_tool("slow", slow)], deliver=never_delivers)
    await loop.run(messages)
    task_id = marker_fields(tool_message(messages))["task_id"]

    for _ in range(50):
        task = async_tasks._get_task(task_id)  # noqa: SLF001 - see the fixture
        if task is not None and task.handle.done():
            break
        await asyncio.sleep(0)

    answer = await check_async({"task_id": task_id})
    assert answer["result"] == "lost unless kept", "nobody took it, so it is still here"
    assert answer["status"] == FINISHED


@pytest.mark.asyncio
async def test_the_cap_drops_a_delivered_result_before_an_undelivered_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**A result nobody has read is the last one the cap may take.**

    `check_async` promises an undelivered result stays readable, and the cap is
    for the results nobody polls.  Pruning the oldest finished task whatever its
    delivery would mean that at the 100-task cap a completed answer whose
    hand-back had failed vanishes and the tool answers "no async task".
    """

    async def delivers(_text: str, _channel: str) -> bool:
        return True

    async def never_delivers(_text: str, _channel: str) -> bool:
        return False

    async def done() -> tuple[str, bool]:
        return "the answer", True

    monkeypatch.setattr(async_tasks, "MAX_ASYNC_TASKS", 2)

    def schedule(deliver) -> str:
        return async_tasks.schedule(done(), call_id="c", tool="t", deliver=deliver)

    first = schedule(never_delivers)
    second = schedule(delivers)
    for task_id in (first, second):
        for _ in range(50):
            task = async_tasks._get_task(task_id)  # noqa: SLF001 - the registry under test
            if task is not None and task.handle.done():
                break
            await asyncio.sleep(0)

    schedule(never_delivers)  # over the cap: one finished task has to go

    assert async_tasks._get_task(first) is not None, "the unread result stayed"
    assert async_tasks._get_task(second) is None, "the delivered one made room"


@pytest.mark.asyncio
async def test_the_cap_may_take_an_unread_result_and_the_refusal_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The memory bound wins eventually, and the sentence stays true.**  When
    only undelivered finished tasks are left, the prune's second pass drops the
    oldest — a result nobody read.  The refusal both tools answer with names
    that third cause, rather than claiming the result was read already.
    """

    async def done() -> tuple[str, bool]:
        return "the answer nobody read", True

    monkeypatch.setattr(async_tasks, "MAX_ASYNC_TASKS", 1)

    first = async_tasks.schedule(done(), call_id="c", tool="t")
    for _ in range(50):
        task = async_tasks._get_task(first)  # noqa: SLF001 - the registry under test
        if task is not None and task.handle.done():
            break
        await asyncio.sleep(0)

    async_tasks.schedule(done(), call_id="c", tool="t")  # over the cap
    assert async_tasks._get_task(first) is None, "the unread result was dropped"

    with pytest.raises(ToolFailed) as raised:
        await check_async({"task_id": first})
    assert "dropped to bound memory" in str(raised.value)


@pytest.mark.asyncio
async def test_a_background_result_is_windowed_before_it_is_handed_back() -> None:
    """**A result is bounded whichever road it took.**

    A background call's answer reaches the conversation as a *message* — a run
    of its own, several runs later — which is the one road a tool result takes
    that the loop's own fit does not cover.  Without this fit the whole output
    enters the conversation and its run log and is carried by every later
    request, and one call's answer is bounded or unbounded depending only on
    whether that delivery landed.  The fit is over the body alone: the marker and
    the sentence that name the call this answers are how the model pairs the
    result with the call that asked for it, and a truncation may not take them
    away.
    """
    big = "\n".join(f"line {number} of a tool output" for number in range(1, 400))
    fitted: list[tuple[str, int]] = []
    handed: list[str] = []

    async def fit(call: ToolCall, text: str) -> str:
        fitted.append((call.name, len(text)))
        return "WINDOW"

    async def deliver(text: str, _channel: str) -> bool:
        handed.append(text)
        return True

    async def slow(_arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0)
        return big

    call = ToolCall(id="call-fit", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    loop = one(call, [a_tool("slow", slow)], deliver=deliver, compress=fit)
    await loop.run(messages)

    # The background task, not this one, is doing the work: wait for its
    # hand-back.
    await poll_until(lambda: bool(handed))

    # The loop fits the *started* text it appends as this call's tool message,
    # and the hand-back fits the tool's own words — the second is what this is
    # about, and without it the fit never sees the output at all.
    assert ("slow", len(big)) in fitted, "the window never saw the tool's own words"
    assert handed, "the result was never handed back"
    assert "WINDOW" in handed[0], "the hand-back carried the whole output"
    assert big not in handed[0]
    # The two halves that are not the output stand: they are the address.
    assert handed[0].startswith(MARKER_PREFIX)
    assert "The background call to slow finished." in handed[0]


@pytest.mark.asyncio
async def test_a_background_timeout_says_which_call_and_which_bound() -> None:
    """The foreground's sentence, on the background road.

    `asyncio.wait_for`'s `TimeoutError` carries no message — and
    `slife.libs.harness.async_tasks._runner` renders whatever escapes a task as
    `Error: {type}: {exc}`, so the conversation would read literally
    `Error: TimeoutError: `: no tool, no bound, and nothing the model could act
    on.  A bound that fired is news it acts on, and the sentence that carries it
    is the one the foreground path writes.
    """
    handed: list[str] = []
    never = asyncio.Event()

    async def deliver(text: str, _channel: str) -> bool:
        handed.append(text)
        return True

    async def hangs(_arguments: dict[str, Any]) -> tuple[str, bool]:
        await never.wait()
        return "never", True

    call = ToolCall(
        id="call-slow", name="hangs", arguments={"_async": True, "_timeout": 0.05}
    )
    messages: list[Message] = []
    loop = one(call, [a_tool("hangs", hangs)], deliver=deliver)
    await loop.run(messages)

    # The bound has to fire before the hand-back exists.
    await poll_until(lambda: bool(handed))

    assert handed, "the timed-out call was never handed back"
    assert "Error: Tool 'hangs' timed out (0.05s)." in handed[0]
    assert "TimeoutError" not in handed[0]


@pytest.mark.asyncio
async def test_a_background_task_outlives_the_run_that_started_it() -> None:
    """Cancelling the run does not cancel the work it handed off.

    The run's cancellation reaches what the run is *awaiting*; this it stopped
    awaiting the moment it was scheduled, which is the whole of what background
    means.
    """
    finished = asyncio.Event()

    async def deliver(_text: str, _channel: str) -> bool:
        finished.set()
        return True

    async def slow(_arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0)
        return "still here"

    call = ToolCall(id="1", name="slow", arguments={"_async": True})
    messages: list[Message] = []
    # A second model call that takes its time, so the run is still in flight
    # when it is cancelled — what this test is about.
    slower_answer = text_turn("done", delay=0.2)  # timeouts: the point of this test
    loop = AgentLoop(
        FakeBackend(tool_reply(call), slower_answer),
        ToolRegistry([a_tool("slow", slow)]),
        deliver=deliver,
    )
    run = asyncio.create_task(loop.run(messages))
    # Cancelled *after* the call has been handed off — the moment that matters is
    # the one where the run has stopped awaiting it, which is when its tool
    # result lands (the assistant message is written before the call runs).
    await asyncio.wait_for(
        _until(lambda: any(m.role == "tool" for m in messages)),
        timeout=30.0,  # timeouts: a generous wait on a detached hand-back
    )
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    await asyncio.wait_for(
        finished.wait(),
        timeout=30.0,  # timeouts: a generous wait on a detached hand-back
    )  # timeouts: the value this test is built around, not a budget


async def _until(predicate) -> None:
    """Wait until `predicate` holds — a detached hand-back has no handle to await."""
    await poll_until(predicate, interval=0.005)


@pytest.mark.asyncio
async def test_cancelling_a_background_call_hands_back_that_it_was_cancelled() -> None:
    """A cancellation the conversation never hears about is a panel running forever."""
    handed: list[str] = []

    async def deliver(text: str, _channel: str) -> bool:
        handed.append(text)
        return True

    never = asyncio.Event()

    async def hangs(_arguments: dict[str, Any]) -> tuple[str, bool]:
        await never.wait()
        return "never", True

    task_id = async_tasks.schedule(
        hangs({}), call_id="call-9", tool="hangs", deliver=deliver
    )
    await asyncio.sleep(0)
    answer = await cancel_async({"task_id": task_id})

    assert answer["status"] == CANCELLED
    assert answer["call_id"] == "call-9"
    await asyncio.wait_for(  # the hand-back is detached, so it is waited for here
        _until(lambda: bool(handed)),
        timeout=30.0,  # timeouts: a generous wait on a detached hand-back
    )
    fields = marker_fields(handed[0])
    assert fields["status"] == CANCELLED
    assert fields["call_id"] == "call-9"


# ── `_approve` ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_denied_call_runs_nothing_and_mounts_nothing() -> None:
    """The refusal is the whole of what the model and the screen get.

    No `ToolCallStarted`, and so no panel: the reason is the display — one that
    appeared and then said "denied" would have told a reader the tool ran.
    """
    seen: list[str] = []

    async def sensitive(_arguments: dict[str, Any]) -> str:
        seen.append("ran")
        return "did it"

    async def deny(_call: ToolCall, _request: ApprovalRequest) -> ApprovalVerdict:
        return ApprovalVerdict(False)

    observer = ListObserver()
    call = ToolCall(id="1", name="sensitive", arguments={"_approve": True})
    messages: list[Message] = []
    await one(call, [a_tool("sensitive", sensitive)], approve=deny).run(
        messages, observer
    )

    assert seen == []
    assert tool_message(messages) == DENIED
    started = [e for e in observer.events if isinstance(e, ToolCallStarted)]
    finished = [e for e in observer.events if isinstance(e, ToolCallFinished)]
    assert started == []
    assert finished == []


@pytest.mark.asyncio
async def test_an_approved_call_runs_and_is_announced_once() -> None:
    """The gate is a pause, not a second path: everything after it is ordinary."""
    asked: list[str] = []

    async def yes(call: ToolCall, _request: ApprovalRequest) -> ApprovalVerdict:
        asked.append(call.name)
        return ApprovalVerdict(True)

    async def sensitive(_arguments: dict[str, Any]) -> str:
        return "did it"

    observer = ListObserver()
    call = ToolCall(id="1", name="sensitive", arguments={"_approve": True})
    messages: list[Message] = []
    await one(call, [a_tool("sensitive", sensitive)], approve=yes).run(
        messages, observer
    )

    assert asked == ["sensitive"]
    assert tool_message(messages) == "did it"
    assert len([e for e in observer.events if isinstance(e, ToolCallStarted)]) == 1


@pytest.mark.asyncio
async def test_no_approve_means_the_gate_is_never_asked() -> None:
    """An approval nobody asked for is not a confirmation."""
    asked: list[str] = []

    async def yes(call: ToolCall, _request: ApprovalRequest) -> ApprovalVerdict:
        asked.append(call.name)
        return ApprovalVerdict(True)

    async def plain(_arguments: dict[str, Any]) -> str:
        return "ran"

    messages: list[Message] = []
    await one(
        ToolCall(id="1", name="plain", arguments={}),
        [a_tool("plain", plain)],
        approve=yes,
    ).run(messages)

    assert asked == []
    assert tool_message(messages) == "ran"


@pytest.mark.asyncio
async def test_a_loop_with_nobody_to_ask_runs_the_call() -> None:
    """The rule for a worker: the decision belongs to whoever is watching, and
    nobody is — so the call runs rather than becoming one the model can never use.
    """

    async def sensitive(_arguments: dict[str, Any]) -> str:
        return "did it"

    call = ToolCall(id="1", name="sensitive", arguments={"_approve": True})
    messages: list[Message] = []
    await one(call, [a_tool("sensitive", sensitive)]).run(messages)

    assert tool_message(messages) == "did it"


def test_read_approval_parses_the_three_shapes() -> None:
    """`true` is local; a post name delegates; `{post, class}` both."""
    assert read_approval(None) == (None, None)
    assert read_approval(False) == (None, None)
    assert read_approval("") == (None, None)
    assert read_approval(0) == (None, None)
    assert read_approval({}) == (None, None)
    assert read_approval([]) == (None, None)
    assert read_approval(True) == (ApprovalRequest(), None)
    assert read_approval("ceo") == (ApprovalRequest(post="ceo"), None)
    assert read_approval({"post": "ceo", "class": "payment"}) == (
        ApprovalRequest(post="ceo", action_class="payment"),
        None,
    )


def test_a_bad_approval_is_a_sentence_not_a_local_approval() -> None:
    """**A shape the reader does not understand must not become "ask me".**

    `bool(...)` would turn a list, a number, or an object with a missing key
    into a local window request — a delegated request silently downgraded.
    Each is refused with a sentence, and the loop dispatches nothing.
    """
    for value in (
        [1],
        1,
        {"post": "ceo"},
        {"class": "payment"},
        {"post": "ceo", "class": "payment", "extra": 1},
    ):
        request, error = read_approval(value)
        assert request is None, value
        assert error is not None and "_approve" in error, value


@pytest.mark.asyncio
async def test_a_bad_approve_shape_is_answered_without_dispatch() -> None:
    seen: list[str] = []

    async def sensitive(_arguments: dict[str, Any]) -> str:
        seen.append("ran")
        return "did it"

    call = ToolCall(id="1", name="sensitive", arguments={"_approve": {"post": "ceo"}})
    messages: list[Message] = []
    await one(call, [a_tool("sensitive", sensitive)]).run(messages)

    assert seen == []
    answer = tool_message(messages)
    assert "was not run" in answer
    assert "_approve" in answer


def test_the_org_schema_widens_approve_and_the_classic_one_does_not() -> None:
    """The classic schema is the one every existing agent advertises."""
    assert META_PROPERTIES[APPROVE_PARAM]["type"] == "boolean"
    assert "anyOf" in META_PROPERTIES_ORG[APPROVE_PARAM]
    # The other two fields are shared, not copied into a second shape.
    assert META_PROPERTIES_ORG[TIMEOUT_PARAM] is META_PROPERTIES[TIMEOUT_PARAM]


# ── a blocking surface ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_blocking_surface_is_shown_and_its_answer_is_the_tool_result() -> None:
    """The tool produces the surface; the loop hands it to the window's callback.

    The callback is the whole of the wait — the agent server emits the event and
    parks on its future — so this is the core's half: the surface reaches the
    callback, and the action the callback returns is what the model reads.
    """
    shown: list[dict[str, Any]] = []

    async def surface_tool(_arguments: dict[str, Any]) -> ToolAnswer:
        return ToolAnswer("shown", True, {"kind": "test", "payload": {}}, True)

    async def show(_call: ToolCall, surface: dict[str, Any]):
        shown.append(surface)
        return '{"action": {"name": "ok"}}', True

    messages: list[Message] = []
    observer = ListObserver()
    await one(
        ToolCall(id="1", name="surface", arguments={}),
        [a_tool("surface", surface_tool)],
        surface=show,
    ).run(messages, observer)

    assert shown == [{"kind": "test", "payload": {}}]
    assert tool_message(messages) == '{"action": {"name": "ok"}}'
    assert len([e for e in observer.events if isinstance(e, ToolCallFinished)]) == 1


@pytest.mark.asyncio
async def test_a_blocking_surface_with_nobody_to_show_it_is_refused() -> None:
    """An unattended run must not believe the user saw a surface."""

    async def surface_tool(_arguments: dict[str, Any]) -> ToolAnswer:
        return ToolAnswer("shown", True, {"kind": "test"}, True)

    messages: list[Message] = []
    await one(
        ToolCall(id="1", name="surface", arguments={}),
        [a_tool("surface", surface_tool)],
    ).run(messages)

    assert "no window" in tool_message(messages)


# ── the two tools, and the marker they share ──────────────────────────────────


def test_the_marker_is_one_shape_for_every_status() -> None:
    """Four statuses, one prefix, one JSON object — read by a model, a screen and
    this build's own tests, which is why it is built rather than hand-spelled.
    """
    for status in (RUNNING, FINISHED, CANCELLED):
        fields = marker_fields(
            marker(status, call_id="c", tool="t", task_id="deadbeef")
        )
        assert fields == {
            "call_id": "c",
            "tool": "t",
            "task_id": "deadbeef",
            "status": status,
        }


@pytest.mark.asyncio
async def test_check_and_cancel_refuse_a_task_they_do_not_have() -> None:
    """**A miss is a refusal and not an answer.**  Returning the sentence would
    record a call naming a task nobody ever made as a call that succeeded — an
    `ok` with "Error:" in its text — and the distinction is the registry's to
    make (`ToolRegistry.execute` renders this one bare)."""
    for tool in (check_async, cancel_async):
        with pytest.raises(ToolFailed, match="nosuch"):
            await tool({"task_id": "nosuch"})


def test_the_two_tools_keep_the_names_the_prompt_uses() -> None:
    """One spelling per tool, and the prompt's own sentence uses the same one.

    The tools themselves are declared by the agent server and catalogued like
    every other model tool (`slife.plugins.agent.server`); what this holds is
    the name the model is taught and the name the tool answers to.
    """
    assert CHECK_ASYNC == "check_async"
    assert async_tasks.CANCEL_ASYNC == "cancel_async"
    assert 'check_async(task_id="' in async_tasks.started("deadbeef", "c", "t")


@pytest.mark.asyncio
async def test_the_listing_is_one_agents_calls_running_first() -> None:
    """The dashboard's read: every conversation of one agent, and nothing else.

    A background call is scoped to `(home, agent, subagent)`.  The listing is
    the whole agent's — its own conversation and its subagents' — running
    calls first and insertion order otherwise.  Another agent's calls and a
    call scheduled outside any conversation are not part of the answer.
    """

    async def done() -> str:
        return ""

    async def wait_forever() -> str:
        await asyncio.sleep(60)
        return ""

    finished = asyncio.create_task(done())
    await finished
    alive = asyncio.create_task(wait_forever())
    try:
        async_tasks._tasks["a2"] = async_tasks.Task(  # noqa: SLF001 - the registry
            handle=finished,
            call_id="c2",
            tool="fetch",
            scope=conversation_key("jack", ""),
            status=FINISHED,
            delivered=True,
        )
        async_tasks._tasks["a1"] = async_tasks.Task(  # noqa: SLF001
            handle=alive,
            call_id="c1",
            tool="render",
            scope=conversation_key("jack", "scout"),
        )
        async_tasks._tasks["zz"] = async_tasks.Task(  # noqa: SLF001
            handle=finished,
            call_id="c3",
            tool="other",
            scope=conversation_key("jill", ""),
        )
        async_tasks._tasks["yy"] = async_tasks.Task(  # noqa: SLF001
            handle=finished, call_id="c4", tool="loose"
        )
        rows = async_tasks.listing("jack")
    finally:
        alive.cancel()
        await asyncio.gather(alive, return_exceptions=True)

    assert rows == [
        {
            "task_id": "a1",
            "tool": "render",
            "call_id": "c1",
            "status": RUNNING,
            "subagent": "scout",
            "delivered": False,
        },
        {
            "task_id": "a2",
            "tool": "fetch",
            "call_id": "c2",
            "status": FINISHED,
            "subagent": "",
            "delivered": True,
        },
    ]


def test_a_timeout_written_as_text_is_refused_too() -> None:
    """**A number-shaped string is still text**, and the contract says text
    fails (SDD §7.7).

    `float("5")` succeeds, so reading `_timeout: "5"` as five seconds while
    refusing `_timeout: "soon"` would answer the same wrong shape two ways.  A
    model that wrote an object's spelling of a number is a call the harness
    cannot know it meant, and the refusal is the answer.
    """
    for value in ("5", "1.5", " 5 ", "soon"):
        seconds, error = read_timeout(value)
        assert seconds is None
        assert error is not None and "positive, finite" in error

    spec = ToolSpec(name="render", description="", parameters={"properties": {}})
    arguments: dict[str, Any] = {"timeout": "5"}
    bound, error = bind_timeout(arguments, spec, None)
    assert bound is None and error is not None
    assert "timeout" not in arguments


def test_an_endless_timeout_is_refused_like_any_other_bad_number() -> None:
    """**`1e999` is valid JSON and is not a duration anyone can honour.**

    It arrives as `inf`, and passing it through as a bound would let `int(inf)`
    raise `OverflowError` out of a run.  It is refused like every other value
    that is not a positive, finite number, and the call is answered with the
    sentence instead of being run.
    """
    for value in (1e999, float("inf"), "inf"):
        seconds, error = read_timeout(value)
        assert seconds is None
        assert error is not None and "positive, finite" in error

    # And the same through the binder, where the crash surfaced: a bare
    # `timeout` the tool does not declare is read just as strictly.
    spec = ToolSpec(name="render", description="", parameters={"properties": {}})
    arguments: dict[str, Any] = {"timeout": 1e999}
    bound, error = bind_timeout(arguments, spec, None)
    assert bound is None and error is not None
    assert "timeout" not in arguments


def test_a_timeout_beyond_float_range_is_refused_not_crashed() -> None:
    """**A 310-digit integer is valid JSON and overflows `float`.**

    `1e999` arrives as `inf`, but an integer literal past float range arrives as
    an `int`, and `float(int)` raises `OverflowError` — which would escape the
    refusal path and die the run.  It is the same unreadable duration in the
    integer spelling, refused like every other.
    """
    huge = 10**309
    for value in (huge, -huge):
        seconds, error = read_timeout(value)
        assert seconds is None
        assert error is not None and "positive, finite" in error

    # The bare key on a tool that does not declare one.
    spec = ToolSpec(name="render", description="", parameters={"properties": {}})
    arguments: dict[str, Any] = {"timeout": huge}
    bound, error = bind_timeout(arguments, spec, None)
    assert bound is None and error is not None
    assert "timeout" not in arguments

    # And on a tool that declares its own `timeout`: the binder reads the bare
    # value only to decide whether to drop it.  A huge positive one is kept (the
    # tool reads the original argument); a huge negative one is dropped.  Neither
    # may crash the run.
    declaring = ToolSpec(
        name="render", description="", parameters={"properties": {"timeout": {}}}
    )
    kept: dict[str, Any] = {"timeout": huge}
    bound, error = bind_timeout(kept, declaring, None)
    assert bound is None and error is None
    assert kept["timeout"] == huge
    dropped: dict[str, Any] = {"timeout": -huge}
    bound, error = bind_timeout(dropped, declaring, None)
    assert bound is None and error is None
    assert "timeout" not in dropped


@pytest.mark.asyncio
async def test_a_finished_call_whose_delivery_is_in_flight_is_not_settled() -> None:
    """**Final status is not a finished delivery**, and the window between them
    is one a poll can land in.

    `_runner` records the ending before it awaits the hand-back, so a task can be
    `FINISHED` while its answer is still on its way.  Reading that as
    "finished, and its result could not be handed back" would tell the model a
    delivery that was about to land had failed, and popping the task would lose
    the copy of the answer if that delivery then failed.  Cancelling the handle
    would be worse: it aborts a completed call's delivery mid-flight and reports
    "cancelled, so it has no result".

    The JSON says the same thing one field at a time: the call is `finished` and
    nothing has been delivered *yet* — and the result is not offered, because a
    delivery about to land must not be read twice.
    """
    parked = asyncio.Event()

    async def never_returns() -> str:
        await parked.wait()
        return ""

    delivered: list[str] = []

    async def deliver(text: str, channel: str) -> bool:
        delivered.append(text)
        await parked.wait()
        return True

    task = async_tasks.Task(
        handle=asyncio.create_task(never_returns()),
        call_id="c",
        tool="pdf_to_md",
        status=async_tasks.FINISHED,
        deliver=deliver,
        result="the text",
    )
    async_tasks._tasks["inflight"] = task
    try:
        answer = await check_async({"task_id": "inflight"})
        assert answer["status"] == async_tasks.FINISHED
        assert "result" not in answer, "the delivery it is about to make, twice"
        assert async_tasks._get_task("inflight") is task, "and it was not popped"

        refused = await cancel_async({"task_id": "inflight"})
        assert refused["status"] == async_tasks.FINISHED, "nothing to cancel"
        assert not task.handle.cancelled(), "a delivery in flight is not cancelled"
    finally:
        async_tasks._pop_task("inflight")
        parked.set()
        task.handle.cancel()


def test_a_valid_timeout_is_not_lost_to_a_malformed_bare_one() -> None:
    """**A stray key is stripped, not an excuse to refuse the call.**

    `_timeout` is the harness's own spelling and wins when both are given; a
    bare `timeout: "30s"` the model appended anyway must not be read strictly
    when `_timeout: 30` is right there, which would turn a valid bound into
    "the tool was not run".
    """
    spec = ToolSpec(name="render", description="", parameters={"properties": {}})
    arguments: dict[str, Any] = {"timeout": "30s"}

    bound, error = bind_timeout(arguments, spec, 30.0)

    assert (bound, error) == (30.0, None)
    assert "timeout" not in arguments, "the stray key still never reaches the tool"
