"""The `input` surface: the two folding strategies, each its own library."""

from __future__ import annotations

import subprocess
import sys

import pytest
from fakes import FakeBackend, ListObserver, ScriptedTurn, text_turn

from slife.libs.agent.events import MessageCutIn
from slife.libs.agent.loop import AgentLoop, AutoInput
from slife.libs.agent.messages import Message, StreamChatResult, ToolCall, ToolSpec
from slife.libs.agent.prompt import render_user_prompt
from slife.libs.agent.tools import (
    CHECK_NEW_ANSWER,
    CHECK_NEW_INPUT,
    Tool,
    ToolRegistry,
)
from slife.libs.input import (
    SHIPPED_INPUT_KIND,
    build_input_policy,
    input_policy_kinds,
    shipped_input_policy,
)
from slife.libs.input.kinds.as_tool_pairs import AS_TOOL_PAIRS, AsToolPairsPolicy
from slife.libs.input.kinds.basic import BASIC, BasicPolicy, BasicSettings
from slife.libs.model.base import Chunk, ToolCallDelta

pytestmark = pytest.mark.unit


def _fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_a_kind_package_is_imported_only_when_a_definition_selects_it() -> None:
    result = _fresh_python(
        "import sys, slife.libs.input; "
        "print(any(m.startswith('slife.libs.input.kinds') for m in sys.modules))"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_the_registry_lists_the_two_kinds_and_ships_as_tool_pairs() -> None:
    assert input_policy_kinds() == ("as_tool_pairs", "basic")
    assert SHIPPED_INPUT_KIND == "as_tool_pairs"
    shipped = shipped_input_policy()
    assert isinstance(shipped, AsToolPairsPolicy)
    assert shipped.name == AS_TOOL_PAIRS.name == "as_tool_pairs"
    assert shipped.kind == "as_tool_pairs"


def test_a_named_definition_keeps_its_name_over_the_kind() -> None:
    policy = build_input_policy("folded", "basic", BasicSettings())
    assert isinstance(policy, BasicPolicy)
    assert policy.name == "folded"
    assert policy.kind == "basic"


def test_an_unknown_kind_is_refused_naming_the_known_ones() -> None:
    with pytest.raises(ValueError, match="input: unknown policy kind 'nope'.*known"):
        build_input_policy("p", "nope", BasicSettings())


def test_basic_folds_nothing() -> None:
    """All channel inputs are `user` messages; answers are assistant messages."""
    assert BASIC.required_tools() == ()
    assert BASIC.model_visible_tools() == ()
    assert BASIC.opening_user_message() is None
    assert BASIC.input_tool() is None

    (user,) = BASIC.input_messages(text="hello", channel="wechat", at="t1")
    assert user.role == "user"
    assert user.content == "hello"
    assert (user.channel, user.at) == ("wechat", "t1")

    lead = '[RUN-PROMPT:{"now":"2027-01-01T00:00+08:00"}]'
    (led,) = BASIC.input_messages(text="hello", channel="tui", lead=lead, at="t2")
    assert led.content == f"{lead} hello"

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    (media,) = BASIC.input_messages(
        text="look", channel="tui", lead=lead, attach=(image,), at="t3"
    )
    assert media.content == [
        {"type": "text", "text": f"{lead} look"},
        image,
    ]

    (answer,) = BASIC.answer_messages(
        text="done", thinking="why", reasoning={"blocks": []}, at="t4"
    )
    assert answer.role == "assistant"
    assert answer.content == "done"
    assert answer.thinking == "why"
    assert answer.reasoning == {"blocks": []}
    assert answer.tool_calls == []

    (note,) = BASIC.note_messages("[RUN-FAILED:{}]", at="t5")
    assert (note.role, note.content) == ("assistant", "[RUN-FAILED:{}]")

    assert BASIC.is_input_message(Message(role="user", content="x"))
    assert not BASIC.is_input_message(Message(role="assistant", content="x"))
    assert BASIC.history_rows("q", "a", "1") == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]


def test_as_tool_pairs_folds_everything_into_harness_pairs() -> None:
    """`user.j2` is the only user message; inputs and answers are tool pairs."""
    assert AS_TOOL_PAIRS.required_tools() == (CHECK_NEW_INPUT, CHECK_NEW_ANSWER)
    assert AS_TOOL_PAIRS.model_visible_tools() == (
        CHECK_NEW_INPUT,
        CHECK_NEW_ANSWER,
    )
    assert AS_TOOL_PAIRS.opening_user_message() == render_user_prompt()
    assert AS_TOOL_PAIRS.input_tool() == CHECK_NEW_INPUT

    lead = '[RUN-PROMPT:{"now":"2027-01-01T00:00+08:00"}]'
    call = ToolCall(id="_harness_check_new_input_1", name=CHECK_NEW_INPUT)
    opened, answered = AS_TOOL_PAIRS.input_messages(
        text="hello",
        channel="wechat",
        lead=lead,
        at="t1",
        call=call,
    )
    assert opened.role == "assistant" and opened.content is None
    assert opened.tool_calls == [call]
    assert answered.role == "tool"
    assert answered.tool_call_id == call.id
    assert answered.content == f"{lead} hello"
    assert (answered.channel, answered.at) == ("wechat", "t1")

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    built = AS_TOOL_PAIRS.input_messages(
        text="look", channel="tui", attach=(image,), at="t2"
    )
    assert [m.role for m in built] == ["assistant", "tool", "user"]
    assert built[2].content == [image]
    assert built[0].tool_calls[0].name == CHECK_NEW_INPUT
    assert built[0].tool_calls[0].id.startswith("_harness_check_new_input_")

    answer_call, answer_result = AS_TOOL_PAIRS.answer_messages(
        text="done", thinking="why", reasoning={"blocks": []}, at="t3"
    )
    assert answer_call.role == "assistant"
    assert answer_call.tool_calls[0].name == CHECK_NEW_ANSWER
    assert answer_call.thinking == "why"
    assert answer_call.reasoning == {"blocks": []}
    assert answer_result.role == "tool"
    assert answer_result.content == "done"
    assert answer_result.tool_call_id == answer_call.tool_calls[0].id

    note_call, note_result = AS_TOOL_PAIRS.note_messages("[RUN-FAILED:{}]", at="t4")
    assert note_call.tool_calls[0].name == CHECK_NEW_ANSWER
    assert note_result.content == "[RUN-FAILED:{}]"

    assert AS_TOOL_PAIRS.is_input_message(
        Message(
            role="tool",
            content="hello",
            tool_call_id="_harness_check_new_input_1",
        )
    )
    assert not AS_TOOL_PAIRS.is_input_message(
        Message(role="tool", content="x", tool_call_id="call_1")
    )
    assert not AS_TOOL_PAIRS.is_input_message(Message(role="user", content="x"))

    history = AS_TOOL_PAIRS.history_rows("q", "a", "1")
    assert [row["role"] for row in history] == [
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]
    assert history[0]["tool_calls"][0]["id"] == "_harness_check_new_input_1i"
    assert history[1]["content"] == "q"
    assert history[2]["tool_calls"][0]["id"] == "_harness_check_new_answer_1a"
    assert history[3]["content"] == "a"


def _tool(name: str, run) -> Tool:
    return Tool(
        spec=ToolSpec(name=name, description="", parameters={"type": "object"}),
        run=run,
    )


@pytest.mark.asyncio
async def test_the_loop_under_basic_writes_user_inputs_and_plain_answers() -> None:
    """`AutoInput` becomes a `user` message; the answer is an assistant message."""
    backend = FakeBackend(text_turn("hello back"))
    observer = ListObserver()
    messages: list[Message] = []
    asked = 0

    async def auto() -> AutoInput | None:
        nonlocal asked
        asked += 1
        if asked == 1:
            return AutoInput(
                text="hi",
                channel="tui",
                receipt="s-1",
                lead='[RUN-PROMPT:{"now":"2027-01-01T00:00+08:00"}]',
            )
        return None

    loop = AgentLoop(backend, ToolRegistry([]), input=BASIC, live_id=live_id)
    result = await loop.run(
        messages, observer, auto=auto, injected=lambda: 1 if asked >= 1 else 0
    )

    assert result.text == "hello back"
    assert [m.role for m in messages] == ["user", "assistant"]
    assert str(messages[0].content).endswith("hi")
    assert str(messages[0].content).startswith("[RUN-PROMPT:")
    assert messages[0].channel == "tui"
    assert messages[1].content == "hello back"
    assert messages[1].tool_calls == []
    # No harness pair was written, and no tool was called.
    assert not any(m.tool_calls for m in messages)
    # The model's one call saw the user message (with the lead still on it).
    sent = backend.calls[0][0]
    assert [m.role for m in sent] == ["user"]
    assert str(sent[0].content).startswith("[RUN-PROMPT:")
    assert [e for e in observer.events if isinstance(e, MessageCutIn)] == [
        MessageCutIn(
            text="hi",
            channel="tui",
            receipt="s-1",
            mids=("cur.0",),
            as_user=True,
        )
    ]


@pytest.mark.asyncio
async def test_the_loop_under_basic_feeds_tool_results_and_a_plain_answer() -> None:
    """A tool round trip keeps its ordinary pair; the answer stays unfolded."""
    calls: list[dict[str, object]] = []

    async def calc(arguments: dict[str, object]) -> str:
        calls.append(arguments)
        return "4"

    backend = FakeBackend(
        ScriptedTurn(
            result=StreamChatResult(
                text="checking",
                tool_calls=(ToolCall(id="c1", name="calc", arguments={"e": "2+2"}),),
                stop_reason="tool_calls",
            ),
            chunks=[
                Chunk(text="checking"),
                Chunk(tool_call_deltas=(ToolCallDelta(0, id="c1", name="calc"),)),
            ],
        ),
        text_turn("It is 4."),
    )
    messages = [Message(role="user", content="what is 2+2?")]
    asked = 0

    async def auto() -> None:
        nonlocal asked
        asked += 1
        return None

    result = await AgentLoop(
        backend, ToolRegistry([_tool("calc", calc)]), input=BASIC
    ).run(messages, auto=auto)

    assert result.text == "It is 4."
    assert calls == [{"e": "2+2"}]
    # Only the registered tool's own call ran: no harness input/answer pair.
    assert [m.role for m in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[1].tool_calls[0].name == "calc"
    assert messages[2].content == "4"
    assert messages[3].content == "It is 4."
    assert messages[3].tool_calls == []


def live_id(messages: list[Message], index: int) -> str:
    """The shipped kind's live id for a bare test list (opening 0)."""
    from slife.libs.live_context.kinds.message_granularity.policy import (
        MESSAGE_GRANULARITY,
    )

    return MESSAGE_GRANULARITY.live_id(messages, index, 0)
