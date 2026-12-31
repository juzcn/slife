"""The context lab over the wire: named policy definitions and the rebuild trace."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from slife.lab.trace import TRACE_VERSION, read_events, trace_file
from slife.libs.host.config import default_config
from slife.libs.host.context_config import ContextConfigError, TraceSettings
from slife.libs.host.paths import agent_dir
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
    MessageGranularitySettings,
)
from slife.libs.store.db import MessageStore
from slife.plugins.context.server import build_server
from tests.fakes import StubEmbedder

pytestmark = pytest.mark.unit

EMBEDDER = StubEmbedder()
SYSTEM = {"role": "system", "content": "You are jack."}
#: The head's opening user message (`user.j2`): the conversation's fixed
#: protocol text, never a saved row.
OPENING = {"role": "user", "content": "You talk to jack through the harness."}
TRACE = TraceSettings(enabled=True, path="runtime/context-trace")


def _shown_ids(messages: list[dict[str, Any]]) -> list[str]:
    """The row ids the decision document on this page shows."""
    document = messages[-1].get("content") if messages else ""
    ids: list[str] = []
    if not isinstance(document, str):
        return ids
    for line in document.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            ids.append(row["id"])
    return ids


class Replies:
    """A decision seam answering a scripted keep-list per page.

    With no replies left it keeps every row the page shows.
    """

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.asked: list[str] = []

    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        self.asked.append(usage)
        if self.replies:
            return self.replies.pop(0)
        return json.dumps({"keep": _shown_ids(messages)})


class Screen:
    """A recall screen that keeps every row it is shown."""

    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
    ) -> str:
        return json.dumps({"keep": _shown_ids(messages)})


class RerankingEmbedder(StubEmbedder):
    """Stub embeddings plus a cross-encoder scoring a document by a marker."""

    rerank_model = "stub-rerank"

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[tuple[int, float]] | None:
        return [
            (index, 1.0 if "high" in document else 0.1)
            for index, document in enumerate(documents)
        ]


def _config_with_window(window: int):
    config = default_config()
    provider = config.providers["deepseek"]
    shipped = provider.models["deepseek-flash"]
    return replace(
        config,
        providers={
            "deepseek": replace(
                provider,
                models={
                    "deepseek-flash": replace(
                        shipped, context_window=window, max_tokens=None
                    )
                },
            )
        },
    )


def _config(
    window: int = 1000,
    *,
    policies: dict[str, Any] | None = None,
    selected: str = "message_granularity",
    trace: TraceSettings | None = None,
):
    definitions = (
        dict(policies)
        if policies is not None
        else {"message_granularity": MESSAGE_GRANULARITY}
    )
    base = _config_with_window(window)
    surface = base.context_config.surfaces["messages.live_context"]
    return replace(
        base,
        context_config=replace(
            base.context_config,
            surfaces={
                **base.context_config.surfaces,
                "messages.live_context": replace(
                    surface, selected=selected, policies=definitions
                ),
            },
            trace=trace if trace is not None else TraceSettings(enabled=False),
        ),
    )


def _row(mid: int, role: str, content: str) -> dict[str, Any]:
    """One saved message of the live list, addressed by its row id."""
    return {"_mid": str(mid), "role": role, "content": content}


def _live(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    """The live message list: the fixed head, then the saved rows in hand."""
    return [SYSTEM, OPENING, *rows]


async def _seed(client: Client, agent: str, *exchanges: tuple[str, str]) -> list[int]:
    """Write those exchanges and answer with every stored row id, in order."""
    written: list[int] = []
    for question, answer in exchanges:
        stored = await client.call_tool(
            "remember",
            {
                "agent": agent,
                "messages": [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": answer},
                ],
            },
        )
        written.extend(stored.data["message_ids"])
    return written


async def _rebuild(client: Client, messages: list[dict[str, Any]], kept: list[int]):
    return await client.call_tool(
        "rebuild",
        {"agent": "jack", "messages": messages, "state": {"kept": kept}},
    )


def _trace_events(home: Path) -> list[dict[str, Any]]:
    return read_events(trace_file(home / "runtime" / "context-trace", "jack"))


@pytest.mark.asyncio
async def test_a_traced_rebuild_writes_one_event(isolated_runtime: Path) -> None:
    server = build_server(
        _config(trace=TRACE),
        embedder=EMBEDDER,
        ask=Replies('{"keep": ["1"], "recall": {"query": "trump"}}'),
        screen=Screen(),
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"), ("trump two", "2"))
        answer = await _rebuild(
            client, _live(_row(ids[0], "user", "trump one")), [ids[0]]
        )

    events = _trace_events(isolated_runtime)
    assert len(events) == 1
    event = events[0]
    assert event["v"] == TRACE_VERSION
    assert isinstance(event["id"], str) and event["id"]
    assert event["slife_version"]
    assert event["agent"] == "jack"
    assert event["policy"] == "message_granularity"
    assert event["policy_kind"] == "message_granularity"
    assert event["prompt_window"] == 1000
    assert event["keep"] == [1]
    assert event["recall"]["query"] == "trump"
    assert event["in_hand"] == [1]
    funnel = event["recall_funnel"]
    assert funnel["status"] == "asked"
    assert funnel["question"] is True
    assert funnel["ask"] == "trump"
    assert funnel["embedder"] == "stub:one"
    assert funnel["rerank_model"] == ""
    assert funnel["order"] == [3]
    assert funnel["kept"] == [3]
    assert event["recall_kept"] == [3]
    assert event["recalled"] == [3]
    assert event["budget"] == int(1000 * 0.8) - event["base_cost"]
    assert event["screen_offered"] == [1, 3]
    assert event["final"] == [1, 3]
    assert event["trimmed"] == []
    assert event["changed"] is True
    assert event["tokens"] > 0
    assert answer.data["state"] == {"kept": [1, 3]}
    assert [m.get("_mid") for m in answer.data["messages"]] == [None, None, "1", "3"]


@pytest.mark.asyncio
async def test_injected_decision_seams_are_reported_as_calls(
    isolated_runtime: Path,
) -> None:
    """A test seam answers no usage, but its select and screen calls still count."""
    reports: list[dict[str, Any]] = []

    def note(record: Mapping[str, Any]) -> None:
        reports.append(dict(record))

    server = build_server(
        _config(),
        embedder=EMBEDDER,
        ask=Replies('{"keep": ["1"], "recall": {"query": "trump"}}'),
        screen=Screen(),
        on_decision=note,
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"), ("trump two", "2"))
        await _rebuild(client, _live(_row(ids[0], "user", "trump one")), [ids[0]])

    kinds = [record["kind"] for record in reports]
    assert kinds[0] == "select" and "screen" in kinds
    assert set(kinds) <= {"select", "screen"}
    assert all(record["agent"] == "jack" for record in reports)
    assert all(record["subagent"] == "" for record in reports)
    assert all(record["usage"] is None for record in reports)
    assert all(record["error"] == "" for record in reports)


@pytest.mark.asyncio
async def test_an_unchanged_rebuild_is_traced_as_an_in_hand_exit(
    isolated_runtime: Path,
) -> None:
    server = build_server(
        _config(trace=TRACE),
        embedder=EMBEDDER,
        ask=Replies(),
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        answer = await _rebuild(
            client, _live(_row(ids[0], "user", "trump one")), [ids[0]]
        )

    assert answer.data["changed"] is False
    events = _trace_events(isolated_runtime)
    assert len(events) == 1
    event = events[0]
    assert event["changed"] is False
    assert event["recall"] is None
    assert event["recall_funnel"] is None
    assert event["screen_offered"] == [1]
    assert event["final"] == [1]
    assert (isolated_runtime / "runtime" / "context-trace").exists()


@pytest.mark.asyncio
async def test_no_trace_is_written_without_the_switch(isolated_runtime: Path) -> None:
    server = build_server(
        _config(),
        embedder=EMBEDDER,
        ask=Replies(),
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        await _rebuild(client, _live(_row(ids[0], "user", "trump one")), [ids[0]])
    assert not (isolated_runtime / "runtime" / "context-trace").exists()


@pytest.mark.asyncio
async def test_a_policy_definition_carries_its_own_parameters(
    isolated_runtime: Path,
) -> None:
    """A named definition with its own ceiling and its own arithmetic."""
    tight = MessageGranularityPolicy(
        name="tight", settings=MessageGranularitySettings(ceiling=0.01)
    )
    server = build_server(
        _config(policies={"tight": tight}, selected="tight", trace=TRACE),
        embedder=EMBEDDER,
        ask=Replies(),
        screen=Screen(),
    )
    async with Client(server) as client:
        ids = await _seed(
            client,
            "jack",
            ("trump one", "1"),
            ("trump " + "word " * 30, "2"),
        )
        answer = await _rebuild(
            client,
            _live(
                _row(ids[0], "user", "trump one"),
                _row(ids[1], "assistant", "1"),
            ),
            ids[:2],
        )

    event = _trace_events(isolated_runtime)[0]
    assert event["policy"] == "tight"
    assert event["policy_kind"] == "message_granularity"
    assert event["settings"]["ceiling"] == 0.01
    assert event["budget"] == int(1000 * 0.01) - event["base_cost"]
    assert answer.data["trimmed"] == 1
    assert event["trimmed"] == [ids[0]]
    assert event["final"] == [ids[1]]


@pytest.mark.asyncio
async def test_a_plain_policy_object_is_run_when_selected(
    isolated_runtime: Path,
) -> None:
    plain = MessageGranularityPolicy(
        name="plain", settings=MessageGranularitySettings(ceiling=0.5)
    )
    server = build_server(
        _config(
            policies={"message_granularity": MESSAGE_GRANULARITY, "plain": plain},
            selected="plain",
            trace=TRACE,
        ),
        embedder=EMBEDDER,
        ask=Replies(),
        screen=Screen(),
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        await _rebuild(client, _live(_row(ids[0], "user", "trump one")), [ids[0]])
    event = _trace_events(isolated_runtime)[0]
    assert event["policy"] == "plain"
    assert event["policy_kind"] == "message_granularity"
    assert event["settings"]["ceiling"] == 0.5


@pytest.mark.asyncio
async def test_restore_replays_the_kept_rows_through_the_selected_policy(
    isolated_runtime: Path,
) -> None:
    plain = MessageGranularityPolicy(name="plain")
    server = build_server(
        _config(policies={"plain": plain}, selected="plain"), embedder=EMBEDDER
    )
    async with Client(server) as client:
        ids = await _seed(client, "jack", ("trump one", "1"))
        # Keep only the answer row: the replay follows the stored keep-list,
        # not the rowid order of the file.
        store = MessageStore(agent_dir("jack") / "messages.db")
        store.set_context({"kept": [ids[1]]})
        restored = await client.call_tool(
            "restore", {"agent": "jack", "messages": [SYSTEM, OPENING]}
        )
    assert restored.data["state"] == {"kept": [ids[1]]}
    assert [m.get("_mid") for m in restored.data["messages"]] == [
        None,
        None,
        str(ids[1]),
    ]
    assert restored.data["messages"][-1]["content"] == "1"


def test_an_unknown_selection_is_refused_by_the_config() -> None:
    """The selected name resolves in `context.yaml`; an unknown one is refused."""
    with pytest.raises(ContextConfigError, match="not a defined policy"):
        _ = _config(selected="nope").messages_policy


@pytest.mark.asyncio
async def test_the_reranker_scores_are_recorded(isolated_runtime: Path) -> None:
    server = build_server(
        _config(trace=TRACE),
        embedder=RerankingEmbedder(),
        ask=Replies('{"keep": ["1"], "recall": {"query": "trump high"}}'),
        screen=Screen(),
    )
    async with Client(server) as client:
        ids = await _seed(
            client,
            "jack",
            ("trump one", "1"),
            ("trump two", "2"),
            ("high trump three", "3"),
        )
        await _rebuild(client, _live(_row(ids[0], "user", "trump one")), [ids[0]])
    funnel = _trace_events(isolated_runtime)[0]["recall_funnel"]
    assert funnel["embedder"] == "stub:one"
    assert funnel["rerank_model"] == "stub-rerank"
    assert dict(funnel["reranked"]) == {5: 1.0, 3: 0.1}
    assert set(funnel["gated"]) == {3, 5}
    assert funnel["order"] == [5]
