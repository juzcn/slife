"""`_context_trim` and `_context_select` on the message-granularity policy.

The view a run's later calls see, and the record.  Both tools are
parameterless: the decision is asked inside the tool body over an in-memory
message document, and the selector/decision seams are injected — what these
tests are about is what the agent server does with their answers, not what a
real model would write.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from slife.libs.agent.context import RUN_PROMPT_PREFIX, context_usage
from slife.libs.agent.events import (
    ToolCallFinished,
    ViewCompacted,
    decode,
)
from slife.libs.agent.messages import StreamChatResult, ToolCall, Usage
from slife.libs.agent.tools import CONTEXT_USAGE
from slife.libs.harness.markers import strip as strip_marker
from slife.libs.host.config import (
    DEFAULT_AGENT,
    ToolServerSettings,
    default_config,
)
from slife.libs.host.paths import DATA_ENV_VAR, agent_dir
from slife.libs.input.kinds.as_tool_pairs import AS_TOOL_PAIRS
from slife.libs.input.kinds.basic import BASIC
from slife.libs.live_context.kinds.message_granularity.tools import (
    CONTEXT_TRIM,
)
from slife.plugins.agent.server import build_server
from slife.plugins.context.server import build_server as build_context
from slife.plugins.toolhub.server import build_server as build_hub
from tests.fakes import (
    FakeBackend,
    ScriptedTurn,
    StubEmbedder,
    a_home,
    keep_the_context,
    plugin_transports,
    upstream_server,
    wait_until_settled,
    with_compact_at,
    with_input,
    with_tool_load,
)

pytestmark = pytest.mark.unit

#: What the tool answers with.  Small enough that the harness's own result
#: fitting never fires: the only reason this text leaves the view is the
#: compaction.
OLD = "the old tool result"

#: A second result, so the exchange a selection drops is not the frontier.
KEEP = "the kept tool result"

LIVE_ID = re.compile(r' ?\[MESSAGE:\{"id": "[^"]+"\}\]')


def without_id(content: Any) -> str:
    """A message's text with any live-id annotation taken back off."""
    return LIVE_ID.sub("", str(content or ""))


def cleaned(content: Any) -> str:
    """A tool result as the model reads it, without the run's prompt lead."""
    return strip_marker(str(content or ""), RUN_PROMPT_PREFIX)


def document_rows(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The JSON message rows a decision page carries."""
    rows: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        for line in content.splitlines():
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, dict) and isinstance(found.get("id"), str):
                rows.append(found)
    return rows


def echo_ids(rows: list[dict[str, Any]], text: str = OLD) -> list[str]:
    """The ids of the exchange whose tool result carries *text*."""
    wanted: list[str] = []
    for index, row in enumerate(rows):
        message = row.get("message") or {}
        if message.get("role") != "tool" or text not in str(
            message.get("content") or ""
        ):
            continue
        wanted.append(str(row["id"]))
        if index and (rows[index - 1].get("message") or {}).get("role") == "assistant":
            wanted.append(str(rows[index - 1]["id"]))
    return sorted(dict.fromkeys(wanted))


def keep_all(messages: list[dict[str, Any]]) -> str:
    """A keep-list naming every row shown on this page."""
    ids = [str(row["id"]) for row in document_rows(messages)]
    return json.dumps({"keep": ids})


def keep_without(messages: list[dict[str, Any]], drop: list[str]) -> str:
    """A keep-list naming every row shown except *drop*."""
    gone = set(drop)
    ids = [
        str(row["id"]) for row in document_rows(messages) if str(row["id"]) not in gone
    ]
    return json.dumps({"keep": ids})


async def keep_everything(
    agent: str,
    subagent: str,
    model: str,
    messages: list[dict[str, Any]],
    selectable: list[str] | None = None,
    *,
    usage: str = "",
    **_kwargs: Any,
) -> str:
    """A selector/decision that keeps every row shown."""
    return keep_all(messages)


def config_over(*, compact_at: float = 0.9):
    base = default_config()
    config = replace(
        with_compact_at(base, compact_at),
        mcp={"fake": ToolServerSettings(name="fake", command="in-memory")},
    )
    return with_tool_load(config, "fake__echo")


#: The two input policies every selection test runs under.
INPUT_POLICIES = (AS_TOOL_PAIRS, BASIC)


def input_config(policy: Any):
    """`config_over()` selecting one `input` policy."""
    return with_input(config_over(), policy)


def cabinet_stub() -> FastMCP:
    """A cabinet with just the write the harness makes for a fitted result."""
    server = FastMCP("cabinet-stub")

    @server.tool
    async def dump_save(call: str, output: str, tool: str = "") -> dict:
        return {
            "kept": call,
            "mirror": f"dumps/{call}.md",
            "path": f"agents/jack/cabinet/dumps/{call}.md",
            "size": len(output.encode("utf-8")),
        }

    return server


def calling(
    name: str, arguments: dict, call_id: str, *, delay: float = 0.0
) -> ScriptedTurn:
    return ScriptedTurn(
        result=StreamChatResult(
            text="",
            tool_calls=(ToolCall(id=call_id, name=name, arguments=arguments),),
            stop_reason="tool_calls",
        ),
        delay=delay,
    )


def answered(text: str) -> ScriptedTurn:
    return ScriptedTurn(result=StreamChatResult(text=text, stop_reason="stop"))


def high(text: str, call_id: str) -> ScriptedTurn:
    """A tool run whose own call reports a context over a tiny threshold."""
    base = calling("fake__echo", {"text": text}, call_id)
    return replace(
        base,
        result=replace(
            base.result,
            usage=Usage(prompt_tokens=500, completion_tokens=100),
        ),
    )


def stored_messages() -> list[dict[str, Any]]:
    """Every stored message row, oldest first."""
    con = sqlite3.connect(agent_dir(DEFAULT_AGENT) / "messages.db")
    rows = con.execute("SELECT message FROM message ORDER BY rowid").fetchall()
    con.close()
    return [json.loads(row[0]) for row in rows]


@asynccontextmanager
async def wired(
    cfg: Any,
    backend: FakeBackend,
    select: Any,
    *,
    ask: Any = keep_the_context,
):
    """A hub, a context store and an agent server that can reach each other."""
    holder: dict[str, Any] = {}
    hub_client = Client(
        build_hub(
            cfg,
            transports=plugin_transports(
                cfg,
                {
                    "fake": lambda settings: upstream_server(),
                    "agent": lambda settings: holder["server"],
                },
            ),
            embedder=StubEmbedder(),
        )
    )
    context_client = Client(
        build_context(cfg, embedder=StubEmbedder(), ask=ask, select=select)
    )
    cabinet_client = Client(cabinet_stub())
    server = build_server(
        cfg,
        backend=backend,
        context_client=context_client,
        hub_client=hub_client,
        cabinet_client=cabinet_client,
    )
    holder["server"] = server
    async with hub_client, context_client, cabinet_client:
        await wait_until_settled(hub_client)
        yield server


async def run_round(
    cfg: Any,
    backend: FakeBackend,
    select: Any,
    on_progress: Any = None,
    ask: Any = keep_the_context,
) -> Any:
    """One run over the in-memory transport."""
    async with wired(cfg, backend, select, ask=ask) as server:
        async with Client(server) as client:
            return await client.call_tool(
                "send_message",
                {
                    "agent": DEFAULT_AGENT,
                    "prompt": "look something up",
                    "channel": "tui",
                },
                progress_handler=on_progress,
            )


def trimming_reports(rows: list[dict[str, Any]]) -> list[str]:
    """The `_context_trim` tool results in *rows*."""
    return [
        str(message.get("content"))
        for message in rows
        if message.get("role") == "tool"
        and str(message.get("content") or "").startswith(
            ("Dropped", "Nothing dropped", "No trim")
        )
    ]


@pytest.mark.asyncio
async def test_the_model_can_ask_how_full_its_view_is(tmp_path, monkeypatch) -> None:
    """**The status read is the last call's measurement, on demand.**"""
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = config_over()
    first = calling(CONTEXT_USAGE, {}, "c1")
    backend = FakeBackend(
        replace(
            first,
            result=replace(
                first.result, usage=Usage(prompt_tokens=500, completion_tokens=100)
            ),
        ),
        answered("done"),
    )

    answer = await run_round(cfg, backend, keep_everything)

    assert answer.data["text"] == "done"
    final = backend.calls[-1][0]
    results = [
        message.content
        for message in final
        if message.role == "tool" and message.tool_call_id == "c1"
    ]
    assert results, "the answer is in the model's next request"
    assert results[0] == (
        "Last model call: token usage 600 (0.1%). The harness compacts "
        "automatically at 90%."
    )


@pytest.mark.asyncio
async def test_a_trimmed_run_hides_the_selected_exchange_and_keeps_its_record(
    tmp_path, monkeypatch
) -> None:
    """**The whole mechanism, in one run.**

    The model reads two tool results, then calls `_context_trim`; the selector
    drops the first exchange from the view; the model's next call is missing
    it.  The run's saved messages have everything — the record is the
    conversation, not the view.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = config_over()
    backend = FakeBackend(
        calling("fake__echo", {"text": OLD}, "c1"),
        calling("fake__echo", {"text": KEEP}, "c2"),
        calling(CONTEXT_TRIM, {}, "c3"),
        answered("done"),
    )
    seen: list[list[dict[str, Any]]] = []
    offered: list[list[str]] = []
    events: list[Any] = []

    async def on_progress(progress: Any, total: Any, message: Any) -> None:
        event = decode(message or "")
        if event is not None:
            events.append(event)

    async def drop_old(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        selectable: list[str],
        *,
        usage: str = "",
        **_kwargs: Any,
    ) -> str:
        seen.append([dict(message) for message in messages])
        offered.append(list(selectable))
        return keep_without(messages, echo_ids(document_rows(messages), OLD))

    answer = await run_round(cfg, backend, drop_old, on_progress)

    assert answer.data["text"] == "done"
    assert len(backend.calls) == 4, "the model's calls and no selector model call"
    assert len(seen) == 1
    rows = document_rows(seen[0])
    old_ids = echo_ids(rows, OLD)
    assert old_ids and all(mid in offered[0] for mid in old_ids), (
        "the selector reads the same ids the view offers"
    )
    finished = [
        event
        for event in events
        if isinstance(event, ToolCallFinished) and event.name == CONTEXT_TRIM
    ]
    assert finished, "the tool's output reaches the run's stream"
    assert [event for event in events if isinstance(event, ViewCompacted)] == [
        ViewCompacted(tuple(sorted(old_ids)))
    ], "the display is told the whole hidden set the trim applied"

    final = backend.calls[-1][0]
    assert not any(
        message.role == "tool" and message.content == OLD for message in final
    ), "the model's later call is missing what it dropped"
    assert any(
        message.role == "tool" and message.content == KEEP for message in final
    ), "the other exchange stays"
    assert any(
        message.role == "tool" and "look something up" in str(message.content)
        for message in final
    ), "the run's input is still in the view"
    assert not any("[MESSAGE:" in str(message.content) for message in final), (
        "the message-granularity view carries no live-id annotation"
    )

    saved = stored_messages()
    assert any(
        message.get("role") == "tool" and message.get("content") == OLD
        for message in saved
    ), "the record kept the dropped result"
    assert any(CONTEXT_TRIM in json.dumps(message) for message in saved), (
        "the pair is part of the run"
    )
    reports = trimming_reports(saved)
    assert reports and reports[0].startswith("Dropped 2 message(s)")
    assert "Estimated message tokens ~" in reports[0]
    assert "The message log keeps every one of them" in reports[0]
    assert finished[0].result_preview == reports[0], (
        "the note the person sees and the tool's output are one text"
    )


@pytest.mark.asyncio
async def test_a_selector_that_keeps_everything_drops_nothing(
    tmp_path, monkeypatch
) -> None:
    """A selector that keeps everything leaves the view whole."""
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = config_over()
    backend = FakeBackend(
        calling("fake__echo", {"text": OLD}, "c1"),
        calling(CONTEXT_TRIM, {}, "c2"),
        answered("done"),
    )
    events: list[Any] = []

    async def on_progress(progress: Any, total: Any, message: Any) -> None:
        event = decode(message or "")
        if event is not None:
            events.append(event)

    answer = await run_round(cfg, backend, keep_everything, on_progress)

    assert answer.data["text"] == "done"
    assert [event for event in events if isinstance(event, ViewCompacted)] == []
    final = backend.calls[-1][0]
    assert any(message.role == "tool" and message.content == OLD for message in final)
    reports = trimming_reports(stored_messages())
    assert reports and reports[0].startswith("Nothing dropped: the run keeps all")


@pytest.mark.asyncio
async def test_the_harness_asks_at_the_measured_threshold(
    tmp_path, monkeypatch
) -> None:
    """**The automatic half**: the measured bill crosses the surface `compact_at`.

    The model never asks; the harness writes the pair at the iteration
    boundary, and the selector is told the same figure the status bar shows.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = config_over(compact_at=0.0005)
    backend = FakeBackend(high(OLD, "c1"), answered("done"))
    usages: list[str] = []
    seen: list[list[dict[str, Any]]] = []

    async def drop_select(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        selectable: list[str],
        *,
        usage: str = "",
        **_kwargs: Any,
    ) -> str:
        usages.append(usage)
        seen.append([dict(message) for message in messages])
        rows = document_rows(messages)
        drop: list[str] = []
        for index, row in enumerate(rows):
            calls = (row.get("message") or {}).get("tool_calls") or []
            names = {
                str((call.get("function") or {}).get("name") or "")
                for call in calls
                if isinstance(call, dict)
            }
            if "_context_select" in names:
                drop.append(str(row["id"]))
                if index + 1 < len(rows):
                    drop.append(str(rows[index + 1]["id"]))
        return keep_without(messages, drop)

    answer = await run_round(cfg, backend, drop_select)

    assert answer.data["text"] == "done"
    assert len(backend.calls) == 2, "the trim call is the harness's"
    window = cfg.resolve(cfg.default)[2].prompt_window
    assert usages == [context_usage(600, window)[0]], (
        "the selector reads the last measured call against the prompt budget, once"
    )
    final = backend.calls[-1][0]
    assert not any(
        message.role == "tool"
        and str(message.content).startswith("kept 0/0 message(s) in hand")
        for message in final
    ), "the trimmed exchange leaves the model's view"

    saved = stored_messages()
    calls = [
        call
        for message in saved
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
    ]
    assert any(
        call["function"]["name"] == CONTEXT_TRIM
        and call["id"].startswith("_harness_context_trim_")
        for call in calls
    ), "the harness minted the pair, not the model"
    reports = trimming_reports(saved)
    assert reports and reports[0].startswith("Dropped 2 message(s)")


@pytest.mark.asyncio
async def test_a_failed_selector_keeps_the_view_and_holds_the_pass(
    tmp_path, monkeypatch
) -> None:
    """A selector that does not answer is a tool error, not a failed run.

    The view stays whole, and the automatic pass stops trying for this run.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = config_over(compact_at=0.0005)
    backend = FakeBackend(high(OLD, "c1"), answered("done"))
    asked: list[int] = []

    async def unreadable(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        selectable: list[str],
        *,
        usage: str = "",
        **_kwargs: Any,
    ) -> str:
        asked.append(1)
        return "not one JSON object"

    answer = await run_round(cfg, backend, unreadable)

    assert answer.data["text"] == "done"
    assert len(asked) == 1, "a held pass is not asked again in this run"
    final = backend.calls[-1][0]
    assert any(
        message.role == "tool" and message.content == OLD for message in final
    ), "the unreadable selector hides nothing"
    reports = trimming_reports(stored_messages())
    assert reports and reports[0].startswith("No trim:")
    assert "The run continues on its full view." in reports[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", INPUT_POLICIES, ids=lambda p: p.name)
async def test_every_input_delivery_asks_the_policy(
    tmp_path, monkeypatch, policy: Any
) -> None:
    """**Every delivered input calls the policy, under either input strategy.**

    Under `as_tool_pairs` the message enters through `_check_new_input`, under
    `basic` it is written as a `user` message — the same boundary either way.  A
    second submission arriving while the first run is streaming is folded in at
    the next boundary; the durable selection runs again after it, with the
    folded message in its document.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = input_config(policy)
    documents: list[list[dict[str, Any]]] = []

    async def counting(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        documents.append(document_rows(messages))
        return await keep_the_context(agent, subagent, model, messages, usage=usage)

    backend = FakeBackend(
        calling("skill_list", {}, "c1", delay=0.15),
        answered("both answered"),
    )
    async with wired(cfg, backend, keep_everything, ask=counting) as server:
        async with Client(server) as client:
            first = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "two", "channel": "tui"},
                )
            )
            one, two = await asyncio.wait_for(asyncio.gather(first, second), 20)

    assert one.data["text"] == "both answered"
    assert two.data["text"] == one.data["text"]
    assert two.data["injected"] is True
    assert len(documents) == 2, "one selection per delivered message"
    assert any(
        "two" in json.dumps(row.get("message"), ensure_ascii=False)
        for row in documents[1]
    ), "the folded message is in the selection's document"
    saved = stored_messages()
    selects = [
        call
        for message in saved
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
        if call["function"]["name"] == "_context_select"
    ]
    assert len(selects) == 2, "one selection pair per delivered message"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", INPUT_POLICIES, ids=lambda p: p.name)
@pytest.mark.parametrize(
    "channel",
    [
        "async-tool:desktop-commander__start_process",
        "agent-task:research",
        "agent-task:paper@2026-12-31T09:00:00+08:00",
    ],
    ids=["async-tool", "agent-task", "scheduled-agent-task"],
)
async def test_a_background_result_does_not_trigger_context_select(
    tmp_path, monkeypatch, channel: str, policy: Any
) -> None:
    """**A background result is not new input, under either input strategy.**

    An async tool's result and an agent task's answer are folded into the
    running run like a person's message (through `_check_new_input` under
    `as_tool_pairs`, as a `user` message under `basic`), but the boundary's
    selection already saw the saved rows and the running messages stay fixed —
    so neither re-runs `_context_select`.  A person's message still does
    (`test_every_input_delivery_asks_the_policy`).
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = input_config(policy)
    documents: list[list[dict[str, Any]]] = []

    async def counting(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        documents.append(document_rows(messages))
        return await keep_the_context(agent, subagent, model, messages, usage=usage)

    backend = FakeBackend(
        calling("skill_list", {}, "c1", delay=0.15),
        answered("both answered"),
    )
    async with wired(cfg, backend, keep_everything, ask=counting) as server:
        async with Client(server) as client:
            first = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {
                        "agent": DEFAULT_AGENT,
                        "prompt": "a background result",
                        "channel": channel,
                    },
                )
            )
            one, two = await asyncio.wait_for(asyncio.gather(first, second), 20)

    assert one.data["text"] == "both answered"
    assert two.data["injected"] is True
    assert len(documents) == 1, "only the run's opening input re-decides"
    saved = stored_messages()
    selects = [
        call
        for message in saved
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
        if call["function"]["name"] == "_context_select"
    ]
    assert len(selects) == 1, "no selection pair for a background result"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", INPUT_POLICIES, ids=lambda p: p.name)
@pytest.mark.parametrize(
    ("channel", "prompt"),
    [
        ("async-tool:desktop-commander__start_process", "a background result"),
        ("agent-task:research", "a background result"),
        ("agent-task:paper@2026-12-31T09:00:00+08:00", "a background result"),
        (
            "peer_agent:jill",
            '[PeerAgent:{"from": "jill", "type": "task_response", "task_id": "t"}] done',
        ),
    ],
    ids=["async-tool", "agent-task", "scheduled-agent-task", "peer-task-response"],
)
async def test_a_background_result_opening_a_run_does_not_trigger_context_select(
    tmp_path, monkeypatch, channel: str, prompt: str, policy: Any
) -> None:
    """**A background result arriving to an idle conversation is not new input either.**

    The result opens the run itself; its delivery still goes through the
    policy's exclusion, so the run's first boundary asks for no
    `_context_select` — the same rule as a result folded into a running run.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = input_config(policy)
    documents: list[list[dict[str, Any]]] = []

    async def counting(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        documents.append(document_rows(messages))
        return await keep_the_context(agent, subagent, model, messages, usage=usage)

    backend = FakeBackend(answered("noted"))
    async with wired(cfg, backend, keep_everything, ask=counting) as server:
        async with Client(server) as client:
            result = await client.call_tool(
                "send_message",
                {
                    "agent": DEFAULT_AGENT,
                    "prompt": prompt,
                    "channel": channel,
                },
            )

    assert result.data["text"] == "noted"
    assert documents == [], "a background result does not ask for a selection"
    selects = [
        call
        for message in stored_messages()
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
        if call["function"]["name"] == "_context_select"
    ]
    assert selects == [], "no selection pair for a background result"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", INPUT_POLICIES, ids=lambda p: p.name)
@pytest.mark.parametrize(
    ("channel", "kind", "exempt"),
    [
        ("peer_agent:jill", "task_response", True),
        ("subagent:jill", "task_response", True),
        ("peer_agent:jill", "task_request", False),
    ],
    ids=["peer-task-response", "subagent-task-response", "peer-task-request"],
)
async def test_an_a2a_result_does_not_trigger_context_select(
    tmp_path, monkeypatch, channel: str, kind: str, exempt: bool, policy: Any
) -> None:
    """**An A2A task result is a one-shot result, not new input.**

    On the `peer_agent:<peer>` / `subagent:<name>` channels the message's
    leading marker `type` decides: a `task_response` folded into the running
    run leaves the boundary's selection standing, while a `task_request` on
    the same channel re-runs it.  Under both input strategies.
    """
    monkeypatch.setenv(DATA_ENV_VAR, str(a_home(tmp_path)))
    cfg = input_config(policy)
    documents: list[list[dict[str, Any]]] = []

    async def counting(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        documents.append(document_rows(messages))
        return await keep_the_context(agent, subagent, model, messages, usage=usage)

    marker = "Subagent" if channel.startswith("subagent:") else "PeerAgent"
    prompt = (
        f'[{marker}:{{"from": "jill", "type": "{kind}", "task_id": "t1"}}] '
        "a background result"
    )
    backend = FakeBackend(
        calling("skill_list", {}, "c1", delay=0.15),
        answered("both answered"),
    )
    async with wired(cfg, backend, keep_everything, ask=counting) as server:
        async with Client(server) as client:
            first = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": "one", "channel": "tui"},
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                client.call_tool(
                    "send_message",
                    {"agent": DEFAULT_AGENT, "prompt": prompt, "channel": channel},
                )
            )
            one, two = await asyncio.wait_for(asyncio.gather(first, second), 20)

    assert one.data["text"] == "both answered"
    assert two.data["injected"] is True
    expected = 1 if exempt else 2
    assert len(documents) == expected
    saved = stored_messages()
    selects = [
        call
        for message in saved
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
        if call["function"]["name"] == "_context_select"
    ]
    assert len(selects) == expected
