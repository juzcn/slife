"""The message_granularity kind, on its own: document, paging, closure, budget, state.

The kind's pipeline runs through the context plugin in
`tests/plugins/context/test_message_granularity.py`; these pin the pure parts
the plan names: the bounded document and its paging (including a huge single
turn shrunk then split), the legality closure (exchanges, openings, fixed
rows), the budget trim's determinism, the keep-list parse, and the state codec.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from slife2.libs.live_context.contract import AgentContext, ToolRefusal
from slife2.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
    MessageGranularitySettings,
)
from slife2.libs.live_context.kinds.message_granularity.document import (
    MESSAGES_MARKER,
    Row,
    header_text,
    message_kind,
    message_text,
    pack_pages,
    render_document,
    render_row,
    rows_for_turn,
    rows_from_wire,
    rows_of_view,
)
from slife2.libs.live_context.kinds.message_granularity.runtime import (
    MessageGranularityRuntime,
    MGState,
)
from slife2.libs.live_context.kinds.message_granularity.selection import (
    Kept,
    RebuildReport,
    Trimmed,
    close,
    fixed_ids,
    parse_decision,
    rebuild_report,
    trim_report,
    trim_to_budget,
)
from slife2.libs.live_context.registry import kind_runtime
from slife2.libs.turn.messages import Message
from slife2.libs.turn.tokens import estimate_message_tokens, estimate_text_tokens

pytestmark = pytest.mark.unit


def _turn(turn_id: int, *messages: dict[str, Any]) -> dict[str, Any]:
    return {
        "turn_id": turn_id,
        "created_at": "2026-12-25T10:00:00+08:00",
        "completed_at": "2026-12-25T10:00:01+08:00",
        "channel": "tui",
        "messages": list(messages),
    }


def _exchange(question: str, answer: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]


def _rows() -> list[Row]:
    """Two saved turns and a running turn with an exchange in each."""
    return [
        *rows_for_turn(
            1,
            [
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "first answer"},
            ],
        ),
        *rows_for_turn(
            2,
            [
                {"role": "user", "content": "second question"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"q": "x"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "result one"},
                {"role": "assistant", "content": "second answer"},
            ],
        ),
        *rows_from_wire(
            [
                {"role": "system", "content": "You are jack."},
                {
                    "_mid": "1.0",
                    "role": "user",
                    "content": "first question",
                },
            ],
            carried=None,
        ),
    ]


def _with_cur() -> list[Row]:
    live = [
        {"role": "system", "content": "You are jack."},
        {"_mid": "2.0", "role": "user", "content": "saved question"},
        {
            "_mid": "2.1",
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        },
        {
            "_mid": "2.2",
            "role": "tool",
            "tool_call_id": "c0",
            "content": "saved result",
        },
        {"_mid": "2.3", "role": "assistant", "content": "saved answer"},
        {"role": "user", "content": "now"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "echo", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "echoed"},
        {"role": "assistant", "content": "done"},
    ]
    return rows_from_wire(live, carried=4)


# ── the document ─────────────────────────────────────────────────────────────


def test_the_header_names_the_running_turn_and_its_fixed_rows() -> None:
    """The header names the running turn's fixed rows; the rows carry its state."""
    rows = _with_cur()
    header = header_text(
        head={"role": "system", "content": "You are jack."},
        rows=rows,
        budget_line="budget line",
        usage="12,345 (1.2%)",
    )
    assert "RUNNING TURN: not saved yet" in header
    assert "fixed opening cur.0 and fixed frontier cur.3 are always kept" in header
    assert "IN-HAND TURNS:" in header


def test_the_rebuild_report_keeps_turns_and_messages_apart() -> None:
    """Each count names its unit: saved vs running, turns vs messages."""
    report = rebuild_report(
        RebuildReport(
            kept=0,
            in_hand=6,
            running=1,
            recalled_turns=3,
            recalled_messages=73,
            outside=225,
            final_keep=1,
            screen_dropped=73,
            tokens="1,909 (0.3%)",
        )
    )
    assert report == (
        "kept 0/6 message(s) in hand (+1 running fixed), "
        "recalled 3/225 turn(s) (73 message(s)), screen dropped 73 message(s), "
        "final keep 1 message(s), estimated message tokens ~1,909 (0.3%)."
    )


def test_a_row_carries_the_full_message_text_and_metadata() -> None:
    """One JSON line per message; the row carries the whole message text."""
    messages = [
        Message(role="system", content="You are jack."),
        Message(role="user", content="old", mid="7.0"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[],
            thinking="a long thought " * 200,
            mid="7.1",
        ),
        Message(role="tool", content="r" * 5000, tool_call_id="c1", mid="7.2"),
        Message(role="assistant", content="the answer", mid="7.3"),
        Message(role="user", content="now"),
    ]
    rows = rows_of_view(messages)
    assert [row.id for row in rows] == ["7.0", "7.1", "7.2", "7.3", "cur.0"]
    assert [row.kind for row in rows] == [
        "user",
        "thinking",
        "result",
        "assistant",
        "user",
    ]
    assert all(row.tokens > 0 for row in rows)
    assert rows[-1].fixed is True, "the running opening is fixed"

    doc = render_document(
        header_text(
            head={"role": "system", "content": "You are jack."},
            rows=rows,
            budget_line="budget line",
            usage="12,345 (1.2%)",
        ),
        rows,
    )
    lines = doc.splitlines()
    marker = next(
        i
        for i, line in enumerate(lines)
        if line.startswith(
            "MESSAGES (one JSON object per line; use ids exactly as written)"
        )
    )
    parsed = [json.loads(line) for line in lines[marker + 1 :]]
    assert [row["id"] for row in parsed] == ["7.0", "7.1", "7.2", "7.3", "cur.0"]
    assert set(parsed[0]) >= {"id", "role", "kind", "tokens", "text"}
    assert parsed[0]["role"] == "user"
    assert parsed[1]["kind"] == "thinking"
    assert parsed[1]["text"] == "a long thought " * 200
    assert parsed[2]["text"] == "r" * 5000
    assert "chars omitted" not in doc
    assert "part" not in parsed[2]
    assert parsed[4].get("fixed") is True


def test_message_text_and_kind_agree_on_prose_thinking_and_tool_calls() -> None:
    list_prose = {
        "role": "assistant",
        "content": [{"type": "text", "text": "hello"}],
        "thinking": "hidden",
    }
    assert message_kind(list_prose) == "assistant"
    assert message_text(list_prose) == "hello"

    blank = {"role": "assistant", "content": "   ", "thinking": "nope"}
    assert message_kind(blank) == "assistant"
    assert message_text(blank) == "   "

    call = {
        "role": "assistant",
        "content": None,
        "thinking": "the plan",
        "tool_calls": [
            {"id": "c1", "function": {"name": "search", "arguments": '{"q": "x"}'}}
        ],
    }
    assert message_kind(call) == "tool_call"
    assert message_text(call) == 'call search({"q": "x"})\nthe plan'

    only_thinking = {"role": "assistant", "content": None, "thinking": "hmm"}
    assert message_kind(only_thinking) == "thinking"
    assert message_text(only_thinking) == "hmm"


def test_the_decision_page_budget_charges_the_header_once() -> None:
    from slife2.libs.live_context.contract import DecisionMaterial

    runtime = kind_runtime(MESSAGE_GRANULARITY)
    rows = rows_for_turn(
        1,
        [
            {"role": "user", "content": "q " * 100},
            {"role": "assistant", "content": "a " * 100},
        ],
    )
    header = header_text(
        head={"role": "system", "content": "sys " * 1000},
        rows=rows,
        budget_line="budget line",
        usage="",
    )
    instruction = runtime.decision_call(
        "select", DecisionMaterial(messages=[{"role": "user", "content": "x"}])
    ).messages[0]["content"]
    row_cost = sum(estimate_text_tokens(render_row(row)) + 1 for row in rows)
    base = estimate_text_tokens(header) + estimate_text_tokens(MESSAGES_MARKER) + 4
    window = (
        estimate_text_tokens(instruction)
        + MESSAGE_GRANULARITY.settings.decision_output
        + base
        + row_cost
        + 20
    )
    page_budget = runtime._page_budget(SimpleNamespace(prompt_window=window), "select")
    pages = pack_pages(rows, header=header, page_budget=page_budget, ask_recall=False)
    assert len(pages) == 1, "the header is charged by pack_pages, not twice"


def test_the_document_carries_full_content_size() -> None:
    """A large message's whole text is in the document, not a bounded preview."""
    small = rows_from_wire(
        [
            {"role": "user", "content": "x" * 1000},
            {"role": "assistant", "content": "y" * 1000},
        ]
    )
    large = rows_from_wire(
        [
            {"role": "user", "content": "x" * 100_000},
            {"role": "assistant", "content": "y" * 100_000},
        ]
    )
    header = "HEADER\n"
    small_doc = render_document(header, small)
    large_doc = render_document(header, large)
    assert "x" * 1000 in small_doc
    assert "x" * 100_000 in large_doc and "y" * 100_000 in large_doc
    assert estimate_text_tokens(large_doc) > estimate_text_tokens(small_doc) * 50


def test_rows_from_wire_addresses_the_carried_tail_as_cur() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {"_mid": "3.0", "role": "user", "content": "old"},
        {"_mid": "3.1", "role": "assistant", "content": "old answer"},
        {"role": "user", "content": "now"},
        {"role": "tool", "content": "result", "tool_call_id": "c1"},
    ]
    rows = rows_from_wire(messages, carried=2)
    assert [row.id for row in rows] == ["3.0", "3.1", "cur.0", "cur.1"]
    assert [row.id for row in rows if row.fixed] == ["cur.0", "cur.1"]


# ── paging ───────────────────────────────────────────────────────────────────


def test_pages_pack_whole_turns_and_only_the_running_page_asks_recall() -> None:
    rows = _with_cur()
    header = header_text(
        head={"role": "system", "content": "You are jack."},
        rows=rows,
        budget_line="budget line",
        usage="",
    )
    pages = pack_pages(
        rows,
        header=header,
        page_budget=60,
        ask_recall=True,
    )
    assert len(pages) >= 2, "a tight budget splits the turns"
    # Every page repeats the header and the in-hand turn index.
    for page in pages:
        assert "IN-HAND TURNS:" in page.document
        assert "FIXED SYSTEM PROMPT" in page.document
    # Union of page rows covers every input row.
    seen = {row.id for page in pages for row in page.rows}
    assert seen == {row.id for row in rows}
    # Exactly one page asks the recall condition: the running turn's page.
    marked = [page for page in pages if page.recall]
    assert len(marked) == 1
    assert any(row.turn == "cur" for row in marked[0].rows)


def test_a_turn_over_the_page_budget_splits_at_message_boundaries() -> None:
    """A turn over one page splits by message, each page within the budget."""
    rows = rows_for_turn(
        1,
        [
            {"role": "user", "content": "q " + "word " * 400},
            {"role": "assistant", "content": "a " + "word " * 400},
            {"role": "user", "content": "q2 " + "word " * 400},
            {"role": "assistant", "content": "a2 " + "word " * 400},
        ],
    )
    header = "HEADER\n"
    one_row = estimate_text_tokens(render_document(header, rows[:1]))
    pages = pack_pages(
        rows,
        header=header,
        page_budget=one_row + 30,
        ask_recall=False,
    )
    assert len(pages) >= 2, "the turn split at message boundaries"
    seen = [row.id for page in pages for row in page.rows]
    assert seen == ["1.0", "1.1", "1.2", "1.3"], "every message once, in order"
    assert all(estimate_text_tokens(page.document) <= one_row + 60 for page in pages)


def test_a_single_message_over_the_page_budget_splits_into_numbered_parts() -> None:
    """One over-budget message is paged in full text parts sharing its id."""
    content = "a" * 5000
    rows = rows_for_turn(
        1,
        [
            {"role": "user", "content": "short"},
            {"role": "tool", "content": content, "tool_call_id": "c1"},
        ],
    )
    header = "HEADER\n"
    pages = pack_pages(rows, header=header, page_budget=120, ask_recall=False)
    assert len(pages) >= 2, "the long message split into several pages"
    parsed = [
        json.loads(line)
        for page in pages
        for line in page.document.splitlines()
        if line.startswith('{"id"')
    ]
    long_parts = [row for row in parsed if row["id"] == "1.1"]
    assert len(long_parts) >= 2
    assert all("part" in row for row in long_parts)
    assert "".join(row["text"] for row in long_parts) == content
    assert [row["part"] for row in long_parts] == [
        f"{number}/{len(long_parts)}" for number in range(1, len(long_parts) + 1)
    ]
    assert all(estimate_text_tokens(page.document) <= 120 + 20 for page in pages)


# ── closure ──────────────────────────────────────────────────────────────────


def test_closure_keeps_exchanges_whole_and_every_turns_opening() -> None:
    rows = _with_cur()
    # A kept tool call pulls its exchange whole; the turn's opening follows.
    assert close(rows, {"2.1"}) == {"2.0", "2.1", "2.2"}
    assert close(rows, {"2.2"}) == {"2.0", "2.1", "2.2"}
    # A kept plain message keeps its turn's opening only.
    assert close(rows, {"2.3"}) == {"2.0", "2.3"}
    # The running turn's exchange is whole, and its opening comes with it.
    assert close(rows, {"cur.1"}) == {"cur.0", "cur.1", "cur.2"}
    # Fixed rows are always kept, whatever the answer names.
    fixed = fixed_ids(rows)
    assert fixed == {"cur.0", "cur.3"}
    assert close(rows, set(), fixed=fixed) == fixed
    # An id not in the rows is ignored.
    assert close(rows, {"9.9"}) == set()


# ── budget trim ──────────────────────────────────────────────────────────────


def test_the_budget_trim_drops_whole_atoms_earliest_first() -> None:
    rows = [
        *rows_for_turn(1, _exchange("one " * 30, "answer one " * 30)),
        *rows_for_turn(2, _exchange("two " * 30, "answer two " * 30)),
        *rows_for_turn(3, _exchange("three " * 30, "answer three " * 30)),
    ]
    all_ids = {row.id for row in rows}
    total = sum(row.tokens for row in rows)
    keep = close(rows, all_ids)
    budget = total - sum(row.tokens for row in rows if row.turn == "1") + 1
    final, dropped = trim_to_budget(rows, keep, budget=budget)
    assert dropped == ["1.0", "1.1"], "the earliest atom went whole"
    assert final == ["2.0", "2.1", "3.0", "3.1"]
    assert sum(row.tokens for row in rows if row.id in final) <= budget

    # Determinism: the same input trims the same way.
    assert trim_to_budget(rows, keep, budget=budget) == (final, dropped)

    # A budget below every atom leaves the keep empty rather than refusing.
    final, dropped = trim_to_budget(rows, keep, budget=-5)
    assert (final, dropped) == ([], ["1.0", "1.1", "2.0", "2.1", "3.0", "3.1"])


def test_the_budget_trim_never_drops_a_fixed_atom() -> None:
    """An atom holding a fixed row stays whole, even when the budget is negative."""
    rows = _with_cur()
    fixed = fixed_ids(rows)
    final, dropped = trim_to_budget(
        rows, {row.id for row in rows}, budget=-100, fixed=fixed
    )
    assert set(final) == {"cur.0", "cur.1", "cur.2", "cur.3"}
    assert fixed <= set(final)
    assert sorted(dropped) == ["2.0", "2.1", "2.2", "2.3"]


def test_a_partially_kept_turn_trims_as_one_atom() -> None:
    rows = _with_cur()
    keep = close(rows, {"2.1", "2.3"})
    assert keep == {"2.0", "2.1", "2.2", "2.3"}
    final, dropped = trim_to_budget(rows, keep, budget=-1)
    assert final == [], "the whole turn's kept block is one atom"
    assert sorted(dropped) == ["2.0", "2.1", "2.2", "2.3"]


# ── the keep-list parse ──────────────────────────────────────────────────────


def test_a_keep_list_parse_collapses_duplicates_and_requires_string_ids() -> None:
    assert parse_decision(
        '{"keep": ["2.1", "1.0", "2.1"], "recall": {}}', allow_recall=True
    ) == (Kept(keep=["2.1", "1.0"], recall=None), "")
    assert parse_decision('{"keep": []}', allow_recall=False) == (
        Kept(keep=[], recall=None),
        "",
    )
    # A string containing an array, a non-string item, or a missing keep.
    for text in (
        '{"keep": "[1.0, 2.1]"}',
        '{"keep": [1.0]}',
        '{"keep": [{"id": "1.0"}]}',
        '{"recall": {}}',
        "not json",
    ):
        kept, reason = parse_decision(text, allow_recall=False)
        assert kept is None and reason, text


def test_an_unknown_id_is_left_to_the_pipeline_and_a_bad_recall_is_refused() -> None:
    kept, reason = parse_decision('{"keep": ["9.9"]}', allow_recall=False)
    assert kept == Kept(keep=["9.9"]) and reason == "", "the parse never sees the rows"
    kept, reason = parse_decision(
        '{"keep": [], "recall": {"since": "whenever"}}', allow_recall=True
    )
    assert kept is None and "recall.since" in reason
    kept, reason = parse_decision(
        '{"keep": [], "recall": {"query": "trump"}}', allow_recall=False
    )
    assert kept is None and "only" in reason


def test_a_recall_of_all_null_fields_is_no_recall() -> None:
    """The strict schema makes every recall field always present; all of them
    null (or empty) is the answer "nothing outside is needed"."""
    kept, reason = parse_decision(
        '{"keep": [], "recall": {"sentences": null, "query": null, '
        '"since": null, "until": null, "anchor": null}}',
        allow_recall=True,
    )
    assert reason == ""
    assert kept == Kept(keep=[], recall=None)
    kept, reason = parse_decision(
        '{"keep": [], "recall": {"sentences": "", "query": "", '
        '"since": "", "until": "", "anchor": ""}}',
        allow_recall=True,
    )
    assert reason == ""
    assert kept == Kept(keep=[], recall=None)
    kept, reason = parse_decision(
        '{"keep": [], "recall": {"sentences": "", "query": "trump"}}',
        allow_recall=True,
    )
    assert reason == "" and kept is not None
    assert kept.recall is not None and kept.recall["query"] == "trump"
    assert kept.recall["sentences"] is None and kept.recall["anchor"] is None


def test_the_decision_instructions_ask_for_structured_data_not_tools() -> None:
    """The decision model answers one JSON object; the harness applies it."""
    from slife2.libs.live_context.contract import DecisionMaterial

    runtime = MessageGranularityRuntime(MESSAGE_GRANULARITY)
    material = DecisionMaterial(
        messages=[{"role": "user", "content": "the messages"}],
        usage="12,345 (1.2%)",
    )
    for role in ("select", "screen"):
        call = runtime.decision_call(role, material)
        assert call.kind in ("decision", "screen")
        text = " ".join(call.messages[0]["content"].split())
        assert "current context for the running turn" in text
        assert "continue the conversation" in text
        assert "relevant and useful" in text
        assert "sequence must be legal" in text
        assert "current work" not in text
        assert "rows" not in text.lower()
        assert "Output one JSON object" in text
        assert '"keep"' in text
    assert (
        '"recall"' in runtime.decision_call("select", material).messages[0]["content"]
    )
    assert (
        "no further recall"
        in runtime.decision_call("screen", material).messages[0]["content"]
    )


# ── the policy and the state codec ───────────────────────────────────────────


def test_the_kind_owns_its_parameterless_tools_and_kind() -> None:
    policy = MessageGranularityPolicy()
    assert policy.kind == "message_granularity"
    assert isinstance(policy, MessageGranularityPolicy)
    tools = {tool.role: tool for tool in policy.tools()}
    assert set(tools) == {"select", "trim"}
    assert tools["select"].name == "_context_select"
    assert tools["trim"].name == "_context_trim"
    for role in ("select", "trim"):
        assert tools[role].helper == "", (
            "parameterless: the decision is inside the body"
        )
        assert tools[role].schema["properties"] == {}
    assert policy.required_tools() == (
        "_context_select",
        "_context_trim",
    )
    assert policy.model_visible_tools() == ("_context_select", "_context_trim")


def test_the_state_is_the_kept_message_addresses_and_the_transient_fields() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    assert isinstance(runtime, MessageGranularityRuntime)
    state = runtime.fresh_state()
    runtime.on_turn_saved(state, 4, [object(), object(), object()])
    assert runtime.encode_state(state) == {
        "kind": "message_granularity",
        "state": {"kept": ["4.0", "4.1", "4.2"]},
    }
    assert runtime.state_turns(state) == [4]
    decoded = runtime.decode_state({"kept": ["4.0", "4.2"]})
    assert isinstance(decoded, MGState) and decoded.kept == ["4.0", "4.2"]

    state.hidden.add("cur.1")
    state.compact_hold = True
    state.rebuilt = True
    runtime.new_turn(state)
    assert (state.hidden, state.compact_hold, state.rebuilt) == (set(), False, False)
    runtime.set_opening(state, 7)
    assert runtime.opening(state) == 7

    assert runtime.decode_state(None) == MGState()
    for damaged in (
        {"kept": "[1.0]"},
        {"kept": [1]},
        {"kept": ["cur.0"]},
        {"kept": ["nope"]},
        {"kept": [True]},
        {"kept": ["1.0"], "extra": 1},
        ["1.0"],
    ):
        with pytest.raises(ValueError, match="kept|state"):
            runtime.decode_state(damaged)


def test_the_initial_state_keeps_every_message_of_the_named_turns() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    state = runtime.initial_state(
        [2, 5, 2], {2: [object(), object()], 5: [object(), object(), object()]}
    )
    assert state.kept == ["2.0", "2.1", "5.0", "5.1", "5.2"]


def test_the_policy_has_no_recall_budget_and_renders_with_the_shared_builder() -> None:
    """Recall has no budget control: the screen's paging spends the budget."""
    policy = MESSAGE_GRANULARITY
    assert not hasattr(policy, "recall_budget")
    assert not hasattr(policy, "fit")
    rows = [_turn(1, *_exchange("q", "a"))]
    rendered = policy.render(rows, head={"role": "system", "content": "sys"})
    assert [m["_mid"] for m in rendered[1:]] == ["1.0", "1.1"]
    assert rendered[1]["content"].startswith("q ")
    assert "[TURN:" in rendered[1]["content"]
    settings = MessageGranularitySettings()
    assert settings.decision_output >= 0
    assert estimate_message_tokens({"role": "user", "content": "hi"}) > 0


def test_a_trim_failure_report_names_the_confirmed_state() -> None:
    report = trim_report(Trimmed(seen=4, dropped=0, decision="RuntimeError: down"))
    assert "the selector did not answer (RuntimeError: down)" in report
    assert "nothing was hidden, and the view is unchanged" in report
    refused = trim_report(Trimmed(seen=4, dropped=0, refused="bad selection"))
    assert "bad selection; nothing was hidden, and the view is unchanged" in refused


@pytest.mark.asyncio
async def test_failed_select_and_trim_wrap_their_confirmed_failure_state() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)

    class Down:
        async def context_tool(
            self, name: str, arguments: dict[str, Any]
        ) -> dict[str, Any]:
            raise RuntimeError("the store is down")

    ctx = AgentContext(
        identity=("jack", ""),
        policy=MESSAGE_GRANULARITY,
        state=runtime.fresh_state(),
        messages=[
            Message(role="system", content="sys"),
            Message(role="user", content="now"),
            Message(role="assistant", content="done"),
        ],
        model="m",
        prompt_window=1000,
        compact_at=0.9,
        context_tokens=0,
        live=None,
        transport=Down(),
        logger=logging.getLogger("test"),
    )
    with pytest.raises(ToolRefusal) as refused:
        await runtime.apply_tool(ctx, "_context_select", {})
    assert "the store is down" in str(refused.value)
    assert "nothing was rebuilt, and the context in hand is kept" in str(refused.value)

    with pytest.raises(ToolRefusal) as refused:
        await runtime.apply_tool(ctx, "_context_trim", {})
    assert "the store is down" in str(refused.value)
    assert "nothing was hidden, and the view is unchanged" in str(refused.value)
    assert ctx.state.compact_hold is True


@pytest.mark.asyncio
async def test_a_select_adopts_message_state_and_clears_whole_turns() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)

    class Answer:
        async def context_tool(
            self, name: str, arguments: dict[str, Any]
        ) -> dict[str, Any]:
            assert name == "rebuild"
            return {
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "now"},
                ],
                "state": {"kind": "message_granularity", "state": {"kept": []}},
                "changed": True,
                "kept": 0,
                "in_hand": 0,
                "running": 1,
                "recalled_turns": 0,
                "recalled_messages": 0,
                "outside": 0,
                "screen_dropped": 0,
                "final_keep": 1,
                "trimmed": 0,
                "rerank": "",
                "screen": "",
                "decision": "",
                "reason": "",
                "tokens": "1 (0.1%)",
            }

    ctx = AgentContext(
        identity=("jack", ""),
        policy=MESSAGE_GRANULARITY,
        state=runtime.decode_state({"turn_ids": [1]}),
        messages=[
            Message(role="system", content="sys"),
            Message(role="user", content="now"),
        ],
        model="m",
        prompt_window=1000,
        compact_at=0.9,
        context_tokens=0,
        live=None,
        transport=Answer(),
        logger=logging.getLogger("test"),
    )
    report = await runtime.apply_tool(ctx, "_context_select", {})
    assert "kept 0/0" in report
    assert ctx.state.whole_turns is None
    assert runtime.encode_state(ctx.state)["state"] == {"kept": []}
