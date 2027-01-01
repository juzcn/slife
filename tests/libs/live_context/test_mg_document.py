"""The message_granularity kind, on its own: document, paging, closure, budget, state.

The kind's pipeline runs through the context plugin in
`tests/plugins/context/test_message_granularity.py`; these pin the pure parts
the plan names: the bounded document and its paging (including a huge single
message split into numbered parts), the legality closure (exchanges whole and
fixed rows), the budget trim's determinism, the keep-list parse, and the state
codec.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from slife.libs.agent.messages import Message, Usage
from slife.libs.agent.tokens import estimate_message_tokens, estimate_text_tokens
from slife.libs.live_context.contract import AgentContext, DecisionMaterial, ToolRefusal
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
    MessageGranularitySettings,
)
from slife.libs.live_context.kinds.message_granularity.document import (
    MESSAGES_MARKER,
    Row,
    header_text,
    message_text,
    pack_pages,
    render_document,
    render_row,
    row_of,
    rows_from_wire,
    rows_of_view,
    visible_rows,
)
from slife.libs.live_context.kinds.message_granularity.runtime import (
    MessageGranularityRuntime,
    MGState,
)
from slife.libs.live_context.kinds.message_granularity.selection import (
    Kept,
    RebuildReport,
    Trimmed,
    close,
    fixed_ids,
    parse_decision,
    rebuild_report,
    selectable_rows,
    trim_report,
    trim_to_budget,
)
from slife.libs.live_context.registry import kind_runtime
from slife.libs.store.db import message_kind

pytestmark = pytest.mark.unit


def _saved(message_id: int, role: str, content: Any = None, **extra: Any) -> Row:
    return row_of(str(message_id), {"role": role, "content": content, **extra})


def _rows() -> list[Row]:
    """Six saved messages: two plain exchanges and a tool exchange."""
    return [
        _saved(1, "user", "first question"),
        _saved(2, "assistant", "first answer"),
        _saved(3, "user", "second question"),
        _saved(
            4,
            "assistant",
            None,
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q": "x"}'},
                }
            ],
        ),
        _saved(5, "tool", "result one", tool_call_id="c1"),
        _saved(6, "assistant", "second answer"),
    ]


def _with_cur() -> list[Row]:
    """Saved messages 2..5 (a tool exchange included) and a running run's tail."""
    live = [
        {"role": "system", "content": "You are jack."},
        {"role": "user", "content": "protocol"},
        {"_mid": "2", "role": "user", "content": "saved question"},
        {
            "_mid": "3",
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
            "_mid": "4",
            "role": "tool",
            "tool_call_id": "c0",
            "content": "saved result",
        },
        {"_mid": "5", "role": "assistant", "content": "saved answer"},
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


HEAD = [
    {"role": "system", "content": "You are jack."},
    {"role": "user", "content": "protocol"},
]


# ── the document ─────────────────────────────────────────────────────────────


def test_the_header_names_the_fixed_head_and_the_in_hand_counts() -> None:
    """The header names the fixed head and the in-hand saved/running counts."""
    rows = _with_cur()
    header = header_text(
        head=HEAD,
        rows=rows,
        budget_line="budget line",
        usage="12,345 (1.2%)",
    )
    assert "FIXED HEAD (the conversation's opening user message):" in header
    assert json.dumps({"role": "system", "content": "You are jack."}) not in header, (
        "the system prompt is never rendered into the decision document"
    )
    assert json.dumps({"role": "user", "content": "protocol"}) in header
    assert "CONTEXT: last measured call 12,345 (1.2%). budget line" in header
    assert "IN-HAND MESSAGES: 4 saved message(s)" in header
    assert "current run: 4 message(s)" in header
    assert "(current run messages are always kept)." in header


def test_a_trim_header_keeps_only_the_running_opening_and_last_message_fixed() -> None:
    """A trim may drop current-run rows, so its header does not say they all stay."""
    rows = _with_cur()
    header = header_text(
        head=HEAD,
        rows=rows,
        budget_line="budget line",
        usage="12,345 (1.2%)",
        running_fixed=False,
    )
    assert "(the running opening and the last message are always kept)." in header
    assert "current run messages are always kept" not in header


def test_the_rebuild_report_keeps_saved_and_running_messages_apart() -> None:
    """Each count names its unit: saved vs running messages."""
    report = rebuild_report(
        RebuildReport(
            kept=0,
            in_hand=6,
            running=1,
            recalled_messages=73,
            outside=225,
            final_keep=1,
            screen_kept=0,
            screen_offered=73,
            tokens="1,909 (0.3%)",
        )
    )
    assert report == (
        "kept 0/6 message(s) in hand (+1 running fixed), "
        "recalled 73 message(s) from 225 outside, screen kept 0/73 message(s), "
        "final keep 1 message(s), estimated message tokens ~1,909 (0.3%)."
    )


def test_a_row_carries_the_standard_llm_message_and_metadata() -> None:
    """One JSON line per message; the row's `message` is the native LLM message."""
    messages = [
        Message(role="system", content="You are jack."),
        Message(role="user", content="protocol"),
        Message(role="user", content="old", mid="7"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[],
            thinking="a long thought " * 200,
            mid="8",
        ),
        Message(role="tool", content="r" * 5000, tool_call_id="c1", mid="9"),
        Message(role="assistant", content="the answer", mid="10"),
        Message(role="user", content="now"),
    ]
    rows = rows_of_view(messages, opening=6)
    assert [row.id for row in rows] == ["7", "8", "9", "10", "cur.0"]
    assert all(row.tokens > 0 for row in rows)
    assert rows[-1].fixed is True, "the running frontier is fixed"

    doc = render_document(
        header_text(
            head=HEAD,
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
    assert [row["id"] for row in parsed] == ["7", "8", "9", "10", "cur.0"]
    assert set(parsed[0]) == {"id", "tokens", "message"}
    assert parsed[0]["message"] == {"role": "user", "content": "old"}
    assert parsed[1]["message"]["thinking"] == "a long thought " * 200
    assert parsed[2]["message"] == {
        "role": "tool",
        "content": "r" * 5000,
        "tool_call_id": "c1",
    }
    assert "chars omitted" not in doc
    assert parsed[4].get("fixed") is True


def test_a_row_renders_the_channel_a_folded_input_came_from() -> None:
    """A folded-in input row renders its `channel`; other rows carry none."""
    rows = rows_from_wire(
        [
            {
                "_mid": "7",
                "role": "tool",
                "content": "from wechat",
                "tool_call_id": "_harness_check_new_input_1a",
                "_channel": "wechat",
            },
            {"_mid": "8", "role": "assistant", "content": "ok"},
            {
                "role": "tool",
                "content": "now",
                "tool_call_id": "_harness_check_new_input_2b",
                "_channel": "tui",
            },
        ],
        carried=1,
    )
    assert json.loads(render_row(rows[0]))["channel"] == "wechat"
    assert "channel" not in json.loads(render_row(rows[1]))
    assert json.loads(render_row(rows[2]))["channel"] == "tui"


def test_the_document_carries_time() -> None:
    """The header prints the decision's `NOW`; each row its message's `at`."""
    rows = rows_from_wire(
        [
            {"role": "system", "content": "You are jack."},
            {"role": "user", "content": "protocol"},
            {"_mid": "7", "role": "user", "content": "saved"},
            {
                "_mid": "8",
                "role": "user",
                "content": "saved later",
                "_at": "2026-12-29T10:00:41+08:00",
            },
            {"role": "user", "content": "now", "_at": "2026-12-30T08:07:09+08:00"},
        ],
        carried=1,
    )
    assert "at" not in json.loads(render_row(rows[0])), "no `_at`, no rendered time"
    assert json.loads(render_row(rows[1]))["at"] == "2026-12-29T10:00+08:00", (
        "a row renders the `_at` its envelope carries, to the minute"
    )
    assert json.loads(render_row(rows[2]))["at"] == "2026-12-30T08:07+08:00", (
        "a running-run message carries the time it was written"
    )
    header = header_text(
        head=HEAD,
        rows=rows,
        budget_line="budget line",
        usage="",
        now="2026-12-30T08:07:09+08:00",
    )
    assert "NOW: 2026-12-30T08:07+08:00" in header
    plain = header_text(head=HEAD, rows=rows, budget_line="budget line", usage="")
    assert "NOW:" not in plain


def test_message_text_and_kind_agree_on_prose_thinking_and_tool_calls() -> None:
    list_prose = {
        "role": "assistant",
        "content": [{"type": "text", "text": "hello"}],
        "thinking": "hidden",
    }
    assert message_kind(list_prose) == "assistant"
    assert message_text(list_prose) == "hello"

    blank = {"role": "assistant", "content": "   ", "thinking": "nope"}
    assert message_kind(blank) == "thinking", "the store's class for blank prose"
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


def test_harness_pairs_classify_as_user_and_answer() -> None:
    """A harness call id carries the tool name; its result is the user or answer."""
    user_call = {
        "id": "_harness_check_new_input_1a",
        "type": "function",
        "function": {"name": "_check_new_input", "arguments": "{}"},
    }
    answer_call = {
        "id": "_harness_check_new_answer_2b",
        "type": "function",
        "function": {"name": "_check_new_answer", "arguments": "{}"},
    }
    assert (
        message_kind({"role": "assistant", "content": None, "tool_calls": [user_call]})
        == "tool_call"
    )
    assert (
        message_kind(
            {"role": "tool", "content": "hi there", "tool_call_id": user_call["id"]}
        )
        == "input"
    )
    assert (
        message_kind(
            {"role": "assistant", "content": None, "tool_calls": [answer_call]}
        )
        == "tool_call"
    )
    assert (
        message_kind(
            {"role": "tool", "content": "done", "tool_call_id": answer_call["id"]}
        )
        == "answer"
    )
    # A model's own call to the same tool has its own id: an ordinary result.
    assert (
        message_kind({"role": "tool", "content": "x", "tool_call_id": "call_abc"})
        == "result"
    )


def test_the_decision_page_budget_charges_the_header_once() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    rows = [
        row_of("1", {"role": "user", "content": "q " * 100}),
        row_of("2", {"role": "assistant", "content": "a " * 100}),
    ]
    header = header_text(
        head=[{"role": "system", "content": "sys " * 1000}],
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
            {"_mid": "1", "role": "user", "content": "x" * 1000},
            {"_mid": "2", "role": "assistant", "content": "y" * 1000},
        ]
    )
    large = rows_from_wire(
        [
            {"_mid": "1", "role": "user", "content": "x" * 100_000},
            {"_mid": "2", "role": "assistant", "content": "y" * 100_000},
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
        {"role": "user", "content": "protocol"},
        {"_mid": "3", "role": "user", "content": "old"},
        {"_mid": "4", "role": "assistant", "content": "old answer"},
        {"role": "user", "content": "now"},
        {"role": "tool", "content": "result", "tool_call_id": "c1"},
    ]
    rows = rows_from_wire(messages, carried=2)
    assert [row.id for row in rows] == ["3", "4", "cur.0", "cur.1"]
    assert fixed_ids(rows) == {"cur.0", "cur.1"}, (
        "the running opening is fixed after saved rows, and the frontier is fixed"
    )


def test_rows_from_wire_fixes_the_running_opening_when_it_leads() -> None:
    """With no saved rows ahead of it, `cur.0` is the first row and is fixed."""
    live = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "protocol"},
        {"role": "user", "content": "now"},
        {"role": "assistant", "content": "done"},
    ]
    rows = rows_from_wire(live, carried=2)
    assert [row.id for row in rows] == ["cur.0", "cur.1"]
    assert [row.id for row in rows if row.fixed] == ["cur.0", "cur.1"]


@pytest.mark.asyncio
async def test_the_trim_gate_addresses_rows_from_the_full_list_after_hiding() -> None:
    """**Hidden messages do not renumber the rest of the view.**

    `trim_call` asks whether a visible row is selectable; building the rows from
    the filtered view instead of the full list shifts every `cur.N` down by the
    hidden count (and skips a running row whose filtered index falls before
    `opening`), so one hidden saved message made a view with three running rows
    report nothing selectable.
    """
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="saved", mid="7"),
        Message(role="user", content="cur0"),
        Message(role="assistant", content="cur1"),
        Message(role="user", content="cur2"),
    ]
    opening = 3
    rows = visible_rows(messages, {"7"}, opening)
    assert [row.id for row in rows] == ["cur.0", "cur.1", "cur.2"]
    assert {row.id for row in rows if row.fixed} == {"cur.0", "cur.2"}
    assert selectable_rows(rows) == ["cur.1"]

    class NoTransport:
        async def context_tool(
            self, name: str, arguments: dict[str, Any]
        ) -> dict[str, Any]:
            raise AssertionError("the trim gate does not reach the transport")

    runtime = MessageGranularityRuntime(MESSAGE_GRANULARITY)
    ctx = AgentContext(
        identity=("jack", ""),
        policy=MESSAGE_GRANULARITY,
        state=MGState(hidden={"7"}, run_opening=opening),
        messages=messages,
        model="m",
        prompt_window=1000,
        compact_at=0.9,
        context_tokens=0,
        live=SimpleNamespace(
            last_usage=Usage(prompt_tokens=950), declares=lambda name: True
        ),
        transport=NoTransport(),
        logger=logging.getLogger("test"),
    )
    call = await runtime.trim_call(ctx)
    assert call is not None and call.name == "_context_trim"


# ── paging ───────────────────────────────────────────────────────────────────


def test_pages_pack_messages_and_only_the_running_page_asks_recall() -> None:
    rows = _with_cur()
    header = header_text(
        head=HEAD,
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
    assert len(pages) >= 2, "a tight budget splits the messages"
    # Every page repeats the header and the in-hand counts.
    for page in pages:
        assert "IN-HAND MESSAGES:" in page.document
        assert "FIXED HEAD" in page.document
    # Union of page rows covers every input row.
    seen = {row.id for page in pages for row in page.rows}
    assert seen == {row.id for row in rows}
    # Exactly one page asks the recall condition: the running row's page.
    marked = [page for page in pages if page.recall]
    assert len(marked) == 1
    assert any(row.id.startswith("cur.") for row in marked[0].rows)


def test_messages_over_the_page_budget_split_at_message_boundaries() -> None:
    """Rows over one page split by message, each page within the budget."""
    rows = [
        row_of("1", {"role": "user", "content": "q " + "word " * 400}),
        row_of("2", {"role": "assistant", "content": "a " + "word " * 400}),
        row_of("3", {"role": "user", "content": "q2 " + "word " * 400}),
        row_of("4", {"role": "assistant", "content": "a2 " + "word " * 400}),
    ]
    header = "HEADER\n"
    one_row = estimate_text_tokens(render_document(header, rows[:1]))
    pages = pack_pages(
        rows,
        header=header,
        page_budget=one_row + 30,
        ask_recall=False,
    )
    assert len(pages) >= 2, "the rows split at message boundaries"
    seen = [row.id for page in pages for row in page.rows]
    assert seen == ["1", "2", "3", "4"], "every message once, in order"
    assert all(estimate_text_tokens(page.document) <= one_row + 60 for page in pages)


def test_an_over_budget_message_gets_a_page_of_its_own_not_parts() -> None:
    """Paging is by the message: an oversized message is never split."""
    content = "a" * 5000
    rows = [
        row_of("1", {"role": "user", "content": "short"}),
        row_of("2", {"role": "tool", "content": content, "tool_call_id": "c1"}),
    ]
    header = "HEADER\n"
    pages = pack_pages(rows, header=header, page_budget=120, ask_recall=False)
    assert [[row.id for row in page.rows] for page in pages] == [["1"], ["2"]]
    parsed = [
        json.loads(line)
        for page in pages
        for line in page.document.splitlines()
        if line.startswith('{"id"')
    ]
    assert [row["id"] for row in parsed] == ["1", "2"]
    big = parsed[1]
    assert big["message"] == {
        "role": "tool",
        "content": content,
        "tool_call_id": "c1",
    }, "the whole message, on its own page"
    assert "part" not in big


# ── closure ──────────────────────────────────────────────────────────────────


def test_closure_keeps_exchanges_whole_and_fixed_rows() -> None:
    rows = _with_cur()
    # A kept tool call or result pulls its exchange whole.
    assert close(rows, {"3"}) == {"3", "4"}
    assert close(rows, {"4"}) == {"3", "4"}
    # A plain message is an atom of its own: an exchange is the only group.
    assert close(rows, {"2"}) == {"2"}
    assert close(rows, {"5"}) == {"5"}
    # The running exchange is whole.
    assert close(rows, {"cur.1"}) == {"cur.1", "cur.2"}
    # The frontier is always kept, whatever the answer names.
    fixed = fixed_ids(rows)
    assert fixed == {"cur.0", "cur.3"}
    assert close(rows, set(), fixed=fixed) == fixed
    # An id not in the rows is ignored.
    assert close(rows, {"99"}) == set()


def test_closure_keeps_a_harness_pair_whole() -> None:
    call = {
        "id": "_harness_check_new_input_1a",
        "type": "function",
        "function": {"name": "_check_new_input", "arguments": "{}"},
    }
    rows = [
        row_of("1", {"role": "assistant", "content": None, "tool_calls": [call]}),
        row_of("2", {"role": "tool", "content": "hi", "tool_call_id": call["id"]}),
    ]
    assert close(rows, {"2"}) == {"1", "2"}
    assert close(rows, {"1"}) == {"1", "2"}


# ── budget trim ──────────────────────────────────────────────────────────────


def test_the_budget_trim_drops_whole_atoms_earliest_first() -> None:
    rows = [
        _saved(1, "user", "one " * 30),
        _saved(2, "assistant", "answer one " * 30),
        _saved(3, "user", "two " * 30),
        _saved(4, "assistant", "answer two " * 30),
        _saved(5, "user", "three " * 30),
        _saved(6, "assistant", "answer three " * 30),
    ]
    all_ids = {row.id for row in rows}
    total = sum(row.tokens for row in rows)
    keep = close(rows, all_ids)
    budget = total - sum(row.tokens for row in rows if row.id in {"1", "2"}) + 1
    final, dropped = trim_to_budget(rows, keep, budget=budget)
    assert dropped == ["1", "2"], "the earliest atom went whole"
    assert final == ["3", "4", "5", "6"]
    assert sum(row.tokens for row in rows if row.id in final) <= budget

    # Determinism: the same input trims the same way.
    assert trim_to_budget(rows, keep, budget=budget) == (final, dropped)

    # A budget below every atom leaves the keep empty rather than refusing.
    final, dropped = trim_to_budget(rows, keep, budget=-5)
    assert (final, dropped) == ([], ["1", "2", "3", "4", "5", "6"])


def test_the_budget_trim_never_drops_a_fixed_atom() -> None:
    """An atom holding a fixed row stays whole, even when the budget is negative."""
    rows = _with_cur()
    fixed = fixed_ids(rows)
    assert fixed == {"cur.0", "cur.3"}
    final, dropped = trim_to_budget(
        rows, {row.id for row in rows}, budget=-100, fixed=fixed
    )
    assert final == ["cur.0", "cur.3"]
    assert fixed <= set(final)
    assert dropped == ["2", "3", "4", "5", "cur.1", "cur.2"]


def test_a_partially_kept_exchange_trims_as_one_atom() -> None:
    rows = _with_cur()
    keep = close(rows, {"3"})
    assert keep == {"3", "4"}
    final, dropped = trim_to_budget(rows, keep, budget=-1)
    assert final == [], "the whole exchange's kept block is one atom"
    assert sorted(dropped) == ["3", "4"]


# ── the keep-list parse ──────────────────────────────────────────────────────


def test_a_keep_list_parse_collapses_duplicates_and_requires_string_ids() -> None:
    assert parse_decision(
        '{"keep": ["4", "2", "4"], "recall": {}}', allow_recall=True
    ) == (Kept(keep=["4", "2"], recall=None), "")
    assert parse_decision('{"keep": []}', allow_recall=False) == (
        Kept(keep=[], recall=None),
        "",
    )
    # A string containing an array, a non-string item, or a missing keep.
    for text in (
        '{"keep": "[2, 4]"}',
        '{"keep": [4]}',
        '{"keep": [{"id": "2"}]}',
        '{"recall": {}}',
        "not json",
    ):
        kept, reason = parse_decision(text, allow_recall=False)
        assert kept is None and reason, text


def test_an_unknown_id_is_left_to_the_pipeline_and_a_bad_recall_is_refused() -> None:
    kept, reason = parse_decision('{"keep": ["99"]}', allow_recall=False)
    assert kept == Kept(keep=["99"]) and reason == "", "the parse never sees the rows"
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
    runtime = MessageGranularityRuntime(MESSAGE_GRANULARITY)
    material = DecisionMaterial(
        messages=[{"role": "user", "content": "the messages"}],
        usage="12,345 (1.2%)",
    )
    for role in ("select", "screen"):
        call = runtime.decision_call(role, material)
        assert call.kind in ("decision", "screen")
        text = " ".join(call.messages[0]["content"].split())
        assert "for the running run" in text
        assert "continue the conversation" in text
        assert "relevant and useful" in text
        assert "sequence must be legal" in text
        assert "Output one JSON object" in text
        assert '"keep"' in text
    select = runtime.decision_call("select", material).messages[0]["content"]
    screen = runtime.decision_call("screen", material).messages[0]["content"]
    assert '"recall"' in select
    assert "no further recall" in screen
    trim = runtime.decision_call("trim", material)
    assert trim.kind == "compactor"
    assert "No message budget applies" in trim.messages[0]["content"]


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
        assert not hasattr(tools[role], "helper"), (
            "parameterless: the decision is inside the body"
        )
        assert tools[role].schema["properties"] == {}
    assert policy.required_tools() == (
        "_context_select",
        "_context_trim",
    )
    assert policy.model_visible_tools() == ("_context_select", "_context_trim")


def test_the_state_is_the_kept_message_ids_and_the_transient_fields() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    assert isinstance(runtime, MessageGranularityRuntime)
    state = runtime.fresh_state()
    runtime.on_run_saved(state, [4, 5, 6])
    assert runtime.encode_state(state) == {"kept": [4, 5, 6]}
    assert runtime.state_messages(state) == [4, 5, 6]
    decoded = runtime.decode_state({"kept": [4, 6]})
    assert isinstance(decoded, MGState) and decoded.kept == [4, 6]

    state.hidden.add("cur.1")
    state.compact_hold = True
    state.rebuilt = False
    runtime.new_run(state)
    assert (state.hidden, state.compact_hold, state.rebuilt) == (set(), False, True)
    runtime.set_opening(state, 7)
    assert runtime.opening(state) == 7

    # A delivered input clears the rebuilt flag so the next boundary re-decides.
    state.rebuilt = True
    runtime.input_delivered(state)
    assert state.rebuilt is False
    # A background tool result or an agent task's answer (a scheduled run's
    # answer arrives as one) is a result, not new input: it leaves the
    # boundary's answer standing — and one that opens a run finds the flag
    # already standing, so the run's first boundary does not ask either.
    for channel in (
        "async-tool:desktop-commander__start_process",
        "agent-task:research",
        "agent-task:paper@2026-12-31T09:00:00+08:00",
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel)
        assert state.rebuilt is True, channel
        runtime.new_run(state)
        runtime.input_delivered(state, channel=channel)
        assert state.rebuilt is True, channel
    # Every other channel re-decides — real inputs, groups, and unknown ones.
    for channel in (
        "tui",
        "wechat",
        "subagent:jill",
        "peer_agent:jill",
        "subagent_group:builders:jill",
        "peer_agent_group:builders:alice",
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel)
        assert state.rebuilt is False, channel

    assert runtime.decode_state(None) == MGState()
    for damaged in (
        {"kept": "[1]"},
        {"kept": ["1"]},
        {"kept": ["cur.0"]},
        {"kept": [True]},
        {"kept": [-1]},
        {"kept": [1], "extra": 1},
        {"kind": "message_granularity", "state": {"kept": []}},
        ["1"],
    ):
        with pytest.raises(ValueError, match="kept|state"):
            runtime.decode_state(damaged)


def test_the_excluded_deliveries_are_a_policy_setting() -> None:
    """**The deliveries that are results rather than input are the policy's.**

    The shipped definition exempts the result channels (`async-tool`,
    `agent-task`) and the marker types of a task's result, withdrawal or
    broadcast; a definition that sets `exclude_channels` / `exclude_types`
    decides for itself, and a channel or type it leaves out still re-decides
    the boundary.
    """
    default = MessageGranularitySettings()
    assert default.exclude_channels == ("async-tool", "agent-task")
    assert default.exclude_types == ("task_response", "cancel_task", "broadcast")
    policy = MessageGranularityPolicy(
        name="custom_results",
        settings=MessageGranularitySettings(
            exclude_channels=("custom-result",),
            exclude_types=("custom_type",),
        ),
    )
    runtime = kind_runtime(policy)
    state = runtime.fresh_state()
    for channel, text in (
        ("custom-result", ""),
        ("custom-result:job", ""),
        (
            "peer_agent:jill",
            '[PeerAgent:{"from": "jill", "type": "custom_type"}] done',
        ),
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel, text=text)
        assert state.rebuilt is True, channel
    for channel, text in (
        ("async-tool:desktop-commander__start_process", ""),
        ("agent-task:research", ""),
        (
            "peer_agent:jill",
            '[PeerAgent:{"from": "jill", "type": "task_response"}] done',
        ),
        ("tui", ""),
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel, text=text)
        assert state.rebuilt is False, channel


def test_a2a_task_results_and_notices_do_not_redecide_the_boundary() -> None:
    """**A2A messages that are results or notices are not new input.**

    Ordinary messages (`message`, `group_message`) and task messages
    (`task_request`, `task_input`, `approval`) re-decide the boundary; a task's
    result (`task_response`, under every sender vocabulary), a withdrawal
    (`cancel_task`) and a fire-and-forget event (`broadcast`) do not.
    """
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    state = runtime.fresh_state()
    for marker, channel in (
        (
            '[PeerAgent:{"from": "jill", "type": "task_response", "task_id": "t"}] done',
            "peer_agent:jill",
        ),
        (
            '[Subagent:{"from": "jill", "type": "task_response", "task_id": "t"}] done',
            "subagent:jill",
        ),
        (
            '[Agent:{"from": "jack", "type": "task_response", "task_id": "t"}] done',
            "agent:jack",
        ),
        (
            '[PeerAgent:{"from": "jill", "type": "cancel_task", "task_id": "t"}] withdrawn',
            "peer_agent:jill",
        ),
        (
            '[PeerAgent:{"from": "jill", "type": "broadcast"}] news',
            "peer_agent:jill",
        ),
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel, text=marker)
        assert state.rebuilt is True, marker

    for marker, channel in (
        (
            '[PeerAgent:{"from": "jill", "type": "task_request", "task_id": "t"}] do it',
            "peer_agent:jill",
        ),
        (
            '[PeerAgent:{"from": "jill", "type": "task_input", "task_id": "t"}] more',
            "peer_agent:jill",
        ),
        (
            '[PeerAgent:{"from": "jill", "type": "message"}] hello',
            "peer_agent:jill",
        ),
        (
            '[PeerAgent:{"from": "jill", "type": "approval", "task_id": "t"}] ok?',
            "peer_agent:jill",
        ),
        (
            '[PeerAgentGroup:{"from": "jill", "group": "g", "owner": "jill", '
            '"type": "group_message"}] hi',
            "peer_agent_group:g:jill",
        ),
        ("plain words with no marker", "peer_agent:jill"),
        ('[RUN-PROMPT:{"now": "x"}] one', "tui"),
    ):
        state.rebuilt = True
        runtime.input_delivered(state, channel=channel, text=marker)
        assert state.rebuilt is False, marker


def test_the_initial_state_keeps_every_named_message() -> None:
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    state = runtime.initial_state([2, 5, 2])
    assert state.kept == [2, 5]


def test_the_policy_has_no_recall_budget_and_prices_messages() -> None:
    """Recall has no budget control: the screen's paging spends the budget."""
    policy = MESSAGE_GRANULARITY
    assert not hasattr(policy, "recall_budget")
    assert not hasattr(policy, "fit")
    message = {"role": "user", "content": "hi"}
    assert policy.message_cost(message) == estimate_message_tokens(message) > 0
    settings = MessageGranularitySettings()
    assert settings.decision_output >= 0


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
async def test_a_select_adopts_message_state_and_the_rebuilt_list() -> None:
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
                "state": {"kept": []},
                "changed": True,
                "kept": 0,
                "in_hand": 0,
                "running": 1,
                "recalled_messages": 0,
                "outside": 0,
                "screen_kept": 0,
                "screen_offered": 0,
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
        state=runtime.decode_state({"kept": [1]}),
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
    assert runtime.encode_state(ctx.state) == {"kept": []}
    assert [m.content for m in ctx.messages] == ["sys", "now"]


@pytest.mark.asyncio
async def test_a_boundary_whose_select_tool_is_undeclared_retries_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tool list without `_context_select` leaves the boundary unsettled

    The registry is rebuilt before every model call, so a tool the catalogue
    could not offer at one boundary can be back at the next; the boundary must
    not latch `rebuilt` on the miss, and the miss is logged once per run.
    """
    runtime = kind_runtime(MESSAGE_GRANULARITY)
    state = runtime.fresh_state()
    declared = {"select": False}
    ctx = AgentContext(
        identity=("jack", ""),
        policy=MESSAGE_GRANULARITY,
        state=state,
        messages=[Message(role="system", content="sys")],
        model="m",
        prompt_window=1000,
        compact_at=0.9,
        context_tokens=0,
        live=SimpleNamespace(declares=lambda name: declared["select"]),
        transport=None,  # type: ignore[arg-type]
        logger=logging.getLogger("test.boundary"),
    )
    with caplog.at_level(logging.WARNING, logger="test.boundary"):
        assert await runtime.boundary_call(ctx) is None
        assert await runtime.boundary_call(ctx) is None
        assert state.rebuilt is False
        assert caplog.text.count("context_select_undeclared") == 1
        declared["select"] = True
        call = await runtime.boundary_call(ctx)
    assert call is not None and call.name == "_context_select"
    assert state.rebuilt is True
    assert await runtime.boundary_call(ctx) is None
    runtime.new_run(state)
    assert state.select_undeclared is False
