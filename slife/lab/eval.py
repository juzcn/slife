"""The eval lane: scripted cases through the real run pipeline, per policy.

**What it measures.**  A case file (`slife.lab.cases`) names tasks, optional
conversation histories, success checks and relevant runs.  This module runs the
whole suite under each named `messages.live_context` policy from the home's
`context.yaml`, through the real agent server, the real context plugin and the
real tool hub — so the decision model's keep/recall, the recall funnel, the
screen, the live selector's compaction and the tools are the ones production
runs.  Each condition runs that definition's whole contract — its kind's
rebuild arithmetic with the `messages.live_context` surface's shared
`compact_at` compaction threshold — and the report's provenance records the kind
and settings and every surface's selected policy and surface settings.  Only the
two external edges may be
substituted: an injectable embedding model, decision/screen seams and the
agent's model backend are for tests; the CLI opens the configured model and
embeddings server exactly as a live run does.

**Three metrics, one row per run.**

* *success* — the case's `expect` check over the final answer; a run that
  raised is an error row and counts as not successful, with its error named;
* *context recall* — the fraction of the case's `relevant` history messages in
  the context the last run ended on, with context precision and a hit flag
  beside it (absent when a case declares no relevant messages);
* *cost* — the run loop's measured token usage, model iterations, measured
  context size, rebuild count and wall time, beside the **decision calls'
  cost**: every `select`/`screen`/`trim` call the context plugin made for the
  run is recorded (`decision_calls`) and summed (`decision_usage`), so a
  policy that pays a decision model is not compared as if those calls were
  free.  Each row also keeps every task message's answer in `answers`; the
  final answer stays in `answer`.

**Recording is part of the run.**  Every agent model call goes through
`RecordingBackend`, which writes one JSONL record per call (request messages,
tool names, the reply's text, tool calls, usage and elapsed time) under the
run directory.  Every context decision call is reported by the context
plugin's observer to the same run directory (`decisions-<n>.jsonl`): kind,
agent, model, usage, elapsed time and any error; a test seam that answers
without a measured usage is still counted as a call.  Each policy condition's
rebuild trace is enabled under its own directory
(`runtime/eval-trace/<tag>/<n>-<policy>/`), so the events replay with the
policy's own kind; any case with `relevant` history messages writes a labels
file for that policy's replay.  Cases may declare `tags`; `--tag` keeps the
cases carrying at least one of the named tags, and every row records its
case's tags.

**Paired, like replay.**  Policies are compared over the same `(case, repeat)`
runs: success by exact McNemar; context recall, token cost and the other cost
measures (estimated and measured context size, iterations, rebuilds, wall
time) by a paired bootstrap interval and a sign-flip permutation test
(`slife.lab.analysis`).

**The lane keeps its own tool catalogue.**  Each policy condition builds an
in-process hub, and that hub writes `runtime/eval-runs/<tag>/tools.db` rather
than the home's `agents/tools.db`: the `agent` source's harness tools follow
the condition's policy (`model_managed`: `_context_view`/`_context_fit`;
`static_window`: none; `message_granularity`: `_context_select`/
`_context_trim`), and a merge of that into the home's catalogue would purge
the rows the live hub is serving to a running session.  The eval agents'
`messages.db` still live in the home's `agents/` tree and their tool calls go
through the home's servers.

**The agent's tool list is an allowlist, by default.**  The lane's hub is the
home's real one — the operator's whole catalogue — and an agent holding
`desktop-commander` or a web search answers a question about its history from
the machine's files or the internet rather than from the View.  `EVAL_TOOLS`
is what an eval agent may call (the conversation's message record, the harness
tools and the dump readers), enforced by handing the agent a filtered view of
its hub (`_AllowedHub`); `--tools all` leaves the hub unfiltered.  The
report's provenance records the list.

Run it as `python -m slife.lab.eval --home <data> --cases <cases.yaml>
[--policy NAME ...] [--input-policy NAME ...] [--repeat N] [--tag TAG ...]
[--tools memory|all] [--out FILE]`.  Live runs need the machine's servers;
`main` brings them up with the launcher unless `--no-start` is given.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

from fastmcp import Client

from slife import __version__
from slife.helpers import timeouts as _T
from slife.helpers.clock import now
from slife.libs.agent.messages import Message, StreamChatResult, ToolSpec
from slife.libs.host import config as host_config
from slife.libs.host import paths
from slife.libs.host.config import API_SERVER_NAMES, Config
from slife.libs.host.context_config import (
    CONTEXT_CONFIG_NAME,
    ContextConfigError,
    TraceSettings,
    load_context_config,
)
from slife.libs.input.contract import InputPolicy
from slife.libs.live_context.contract import MessagesPolicy
from slife.libs.live_context.registry import kind_runtime
from slife.libs.model.base import LLMBackend, Stream
from slife.libs.plugin.vocabulary import WINDOW_CHANNEL
from slife.libs.store.db import MessageStore, database_path
from slife.libs.store.index import MAX_PAGE
from slife.plugins.agent.server import build_server as build_agent
from slife.plugins.context.server import build_server as build_context
from slife.plugins.toolhub.server import build_server as build_hub

from . import analysis
from .cases import Case, CaseError, evaluate_expectation, load_cases
from .trace import event_key, read_events, rendered_tokens, trace_file

REPORT_VERSION = 3

_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cache_read", "cache_creation")

#: The per-run cost measures paired across policies, beside success and recall.
_PAIRED_METRICS: tuple[tuple[str, Callable[[Mapping[str, Any]], float]], ...] = (
    (
        "total_tokens",
        lambda row: float((row.get("usage") or {}).get("total_tokens") or 0),
    ),
    (
        "prompt_tokens",
        lambda row: float((row.get("usage") or {}).get("prompt_tokens") or 0),
    ),
    (
        "completion_tokens",
        lambda row: float((row.get("usage") or {}).get("completion_tokens") or 0),
    ),
    (
        "cache_read",
        lambda row: float((row.get("usage") or {}).get("cache_read") or 0),
    ),
    (
        "cache_creation",
        lambda row: float((row.get("usage") or {}).get("cache_creation") or 0),
    ),
    (
        "decision_tokens",
        lambda row: float((row.get("decision_usage") or {}).get("total_tokens") or 0),
    ),
    (
        "all_tokens",
        lambda row: (
            float((row.get("usage") or {}).get("total_tokens") or 0)
            + float((row.get("decision_usage") or {}).get("total_tokens") or 0)
        ),
    ),
    (
        "estimated_context_tokens",
        lambda row: float(row.get("estimated_context_tokens") or 0),
    ),
    (
        "max_context_tokens",
        lambda row: float(row.get("max_context_tokens") or 0),
    ),
    ("iterations", lambda row: float(row.get("iterations") or 0)),
    ("rebuilds", lambda row: float(row.get("rebuilds") or 0)),
    ("wall_seconds", lambda row: float(row.get("wall_seconds") or 0)),
)

#: The tools an evaluation agent may call: the conversation's own message
#: record and the harness tools a live-context kind uses.  **A whitelist**,
#: because the eval lane builds its hub in-process from the home's real
#: config: without one, the model's list is the operator's whole catalogue,
#: and a desktop-commander or a web search reads the sources a case was
#: written from and answers from the environment rather than from the View.
#: The lane hands the agent a filtered view of its hub (see `_AllowedHub`);
#: the hub itself, the other conditions and every live run are untouched.
EVAL_TOOLS: tuple[str, ...] = (
    "message_list",
    "message_read",
    "message_search",
    "message_summarize",
    "_check_new_input",
    "_check_new_answer",
    "context_usage",
    "plan_write",
    "_context_select",
    "_context_trim",
    "_context_view",
    "_context_fit",
    "dump_read",
    "dump_grep",
)


class _AllowedHub:
    """A hub client that serves one condition only the tools it names.

    The agent's tool list is the hub's `list_tools` answer, and a call is the
    hub's `call_tool`; filtering the one and refusing the other is enough to
    make this condition's toolset, with no second hub and no change to the
    hub itself.  Anything else asked of the client (the catalogue lookups the
    harness makes for a name outside the list) is passed through unchanged:
    a lookup says whether a row exists, and a call to one the list never
    showed is refused here with the text the model reads.
    """

    def __init__(self, inner: Any, allowed: frozenset[str]) -> None:
        self._inner = inner
        self._allowed = allowed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        if name == "list_tools":
            return _filtered_listing(
                await self._inner.call_tool(name, arguments, **kwargs), self._allowed
            )
        wanted = (arguments or {}).get("name")
        if name == "call_tool" and wanted not in self._allowed:
            return _answered(
                {
                    "text": (
                        f"{wanted} is not available in this evaluation: answer from "
                        "the conversation record (message_list / message_read / "
                        "message_search)."
                    ),
                    "ok": False,
                }
            )
        return await self._inner.call_tool(name, arguments, **kwargs)


def _answered(payload: dict[str, Any]) -> Any:
    """A hub-shaped result for an answer this module made itself."""
    from fastmcp.client.client import CallToolResult
    from mcp.types import TextContent

    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
        ],
        structured_content=payload,
        meta=None,
        data=payload,
    )


def _filtered_listing(result: Any, allowed: frozenset[str]) -> Any:
    """The hub's `list_tools` answer with only the allowed tools in it."""
    from slife.libs.plugin.protocol import tool_payload

    payload = tool_payload(result)
    rows = payload.get("tools")
    if not isinstance(rows, list):
        # Not this wrapper's to refuse: `remote_catalogue` raises the
        # unreadable-answer error with the sentence that belongs to it.
        return result
    kept = [row for row in rows if isinstance(row, dict) and row.get("name") in allowed]
    return _answered({**payload, "tools": kept})


class RecordingBackend:
    """An :class:`~slife.libs.model.base.LLMBackend` that records every call.

    Wraps the backend the real run pipeline uses and appends one JSONL record
    per `stream` call: the request messages, the tool names, the complete
    reply's text, tool calls and usage, and the elapsed milliseconds.  A call
    that fails records its error instead of losing the attempt.  `path=None`
    keeps the records in `calls` only, which is what a unit test wants.
    """

    def __init__(self, inner: LLMBackend, *, path: Path | None = None) -> None:
        self.inner = inner
        self.path = path
        self.calls: list[dict[str, Any]] = []
        self.name = str(getattr(inner, "name", "recording"))

    def _write(self, record: Mapping[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )

    def stream(self, messages: list[Message], tools: list[ToolSpec]) -> Stream:
        sequence = len(self.calls) + 1
        started = time.monotonic()
        record: dict[str, Any] = {
            "seq": sequence,
            "at": now(),
            "model": self.name,
            "messages": [message.to_wire() for message in messages],
            "tools": [tool.name for tool in tools],
        }
        self.calls.append(record)
        try:
            raw = self.inner.stream(messages, tools)
        except Exception as exc:  # noqa: BLE001 — a recorded failed call
            record["error"] = str(exc)
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            self._write(record)
            raise

        async def result() -> StreamChatResult:
            try:
                outcome = await raw.result
            except Exception as exc:  # noqa: BLE001 — a recorded failed call
                record["error"] = str(exc)
                record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
                self._write(record)
                raise
            record["reply"] = {
                "text": outcome.text,
                "thinking_chars": len(outcome.thinking or ""),
                "tool_calls": [call.to_wire() for call in outcome.tool_calls],
                "usage": outcome.usage.to_wire(),
                "stop_reason": outcome.stop_reason,
            }
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            self._write(record)
            return outcome

        async def chunks() -> AsyncIterator[Any]:
            async for chunk in raw.chunks:
                yield chunk

        return Stream(chunks=chunks(), result=result())


def _zero_usage() -> dict[str, int]:
    return dict.fromkeys(_USAGE_KEYS, 0) | {"total_tokens": 0}


def _sum_usage(usages: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    totals = _zero_usage()
    for usage in usages:
        for key in _USAGE_KEYS:
            totals[key] += int(usage.get(key) or 0)
    totals["total_tokens"] = totals["prompt_tokens"] + totals["completion_tokens"]
    return totals


def _read_messages(store: MessageStore) -> list[Any]:
    records: list[Any] = []
    offset = 0
    while True:
        page, total = store.messages(limit=MAX_PAGE, offset=offset)
        records.extend(page)
        offset += len(page)
        if not page or offset >= total:
            break
    return records


def _agent_decisions(
    decisions: Sequence[Mapping[str, Any]], agent: str
) -> list[dict[str, Any]]:
    """The decision calls one run's agent made, as the row keeps them."""
    return [dict(entry) for entry in decisions if entry.get("agent") == agent]


def _decision_usage(decisions: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The summed usage of the measured decision calls; unmeasured seams add 0."""
    measured = [
        entry["usage"] for entry in decisions if isinstance(entry.get("usage"), Mapping)
    ]
    return _sum_usage(measured)


async def _run_case(
    agent_client: Client,
    ctx_client: Client,
    case: Case,
    *,
    agent: str,
    trace_dir: Path,
    policy: MessagesPolicy,
    input_policy: InputPolicy,
    decisions: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run one case in a fresh conversation named *agent*.

    Returns the result row and the trace events the case wrote, so the caller
    can write relevance labels for replay.  *decisions* is the condition's
    decision-call log; the row keeps the entries naming this run's agent.
    """
    history_ids: list[list[int]] = []
    for index, exchange in enumerate(case.history, start=1):
        arguments: dict[str, Any] = {
            "agent": agent,
            "messages": exchange.rows(index, input_policy),
        }
        if exchange.at:
            arguments["created_at"] = exchange.at
            arguments["completed_at"] = exchange.at
        stored = await ctx_client.call_tool("remember", arguments)
        payload = (
            stored.data if isinstance(getattr(stored, "data", None), Mapping) else {}
        )
        ids = payload.get("message_ids")
        if not isinstance(ids, list) or not ids:
            raise RuntimeError("remember answered without message ids")
        history_ids.append([int(message_id) for message_id in ids])
    runtime = kind_runtime(policy)
    if case.history:
        store = MessageStore(database_path(agent))
        wanted = [
            message_id
            for index in case.initial_context()
            for message_id in history_ids[index - 1]
        ]
        state = runtime.initial_state(wanted)
        store.set_context(runtime.encode_state(state))
    # Wall time is the task messages' loop, not the history seeding before it.
    started = time.monotonic()
    answers: list[str] = []
    usages: list[dict[str, Any]] = []
    iterations = 0
    stop_reason = ""
    model = ""
    for prompt in case.messages:
        # The case's prompt is a person's message: it arrives on the window's
        # own channel, which the live context treats as real input.
        result = await agent_client.call_tool(
            "send_message",
            {
                "agent": agent,
                "prompt": prompt,
                "channel": WINDOW_CHANNEL,
                "watched": False,
            },
        )
        payload = (
            result.data if isinstance(getattr(result, "data", None), Mapping) else {}
        )
        answers.append(str(payload.get("text") or ""))
        usage = payload.get("usage")
        if isinstance(usage, Mapping):
            usages.append(dict(usage))
        iterations += int(payload.get("iterations") or 0)
        stop_reason = str(payload.get("stop_reason") or "")
        model = str(payload.get("model") or "")
    answer = answers[-1] if answers else ""
    success, failed = evaluate_expectation(case.expect, answer)
    store = MessageStore(database_path(agent))
    stored_context = store.context()
    final_context: list[int] = []
    if stored_context is not None:
        final_context = runtime.state_messages(runtime.decode_state(stored_context))
    records = _read_messages(store)
    history_set = {message_id for group in history_ids for message_id in group}
    task_records = [
        record for record in records if record.message_id not in history_set
    ]
    max_context = max(
        (int(record.context_tokens) for record in task_records), default=0
    )
    events = read_events(trace_file(trace_dir, agent))
    estimated = max((rendered_tokens(event) for event in events), default=0)
    relevant_ids = [
        message_id for index in case.relevant for message_id in history_ids[index - 1]
    ]
    final_set = set(final_context)
    wanted = set(relevant_ids)
    hits = len(wanted & final_set)
    context_recall = hits / len(wanted) if wanted else None
    held_history = final_set & history_set
    context_precision = (
        hits / len(held_history)
        if wanted and held_history
        else (0.0 if wanted else None)
    )
    context_hit = bool(hits) if wanted else None
    agent_decisions = _agent_decisions(decisions, agent)
    row = {
        "case": case.id,
        "tags": list(case.tags),
        "policy": "",
        "repeat": 0,
        "agent": agent,
        "status": "ok",
        "success": success,
        "failed_checks": failed,
        "answer": answer,
        "answers": answers,
        "messages": len(case.messages),
        "iterations": iterations,
        "model": model,
        "stop_reason": stop_reason,
        "usage": _sum_usage(usages),
        "decision_calls": agent_decisions,
        "decision_count": len(agent_decisions),
        "decision_usage": _decision_usage(agent_decisions),
        "context_recall": (
            round(context_recall, 4) if context_recall is not None else None
        ),
        "context_precision": (
            round(context_precision, 4) if context_precision is not None else None
        ),
        "context_hit": context_hit,
        "relevant": relevant_ids,
        "final_context": final_context,
        "rebuilds": len(events),
        "estimated_context_tokens": estimated,
        "max_context_tokens": max_context,
        "wall_seconds": round(time.monotonic() - started, 3),
        "error": "",
    }
    return row, events


def _aggregate(
    rows: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
    *,
    confidence: float,
    resamples: int,
    seed: int,
) -> dict[str, Any]:
    runs = len(rows)
    errors = sum(1 for row in rows if row.get("status") != "ok")
    completed = [row for row in rows if row.get("status") == "ok"]
    successes = sum(1 for row in rows if row.get("success"))
    recalls = [
        float(row["context_recall"])
        for row in completed
        if row.get("context_recall") is not None
    ]
    precisions = [
        float(row["context_precision"])
        for row in completed
        if row.get("context_precision") is not None
    ]
    hits = [
        1.0 if row.get("context_hit") else 0.0
        for row in completed
        if row.get("context_hit") is not None
    ]
    totals = [
        float((row.get("usage") or {}).get("total_tokens") or 0) for row in completed
    ]
    prompt = [
        float((row.get("usage") or {}).get("prompt_tokens") or 0) for row in completed
    ]
    completion = [
        float((row.get("usage") or {}).get("completion_tokens") or 0)
        for row in completed
    ]
    cache_read = [
        float((row.get("usage") or {}).get("cache_read") or 0) for row in completed
    ]
    cache_creation = [
        float((row.get("usage") or {}).get("cache_creation") or 0) for row in completed
    ]
    decisions: list[Mapping[str, Any]] = []
    for row in completed:
        usage = row.get("decision_usage")
        decisions.append(usage if isinstance(usage, Mapping) else {})
    decision_prompt = [float(usage.get("prompt_tokens") or 0) for usage in decisions]
    decision_completion = [
        float(usage.get("completion_tokens") or 0) for usage in decisions
    ]
    decision_cache_read = [float(usage.get("cache_read") or 0) for usage in decisions]
    decision_cache_creation = [
        float(usage.get("cache_creation") or 0) for usage in decisions
    ]
    decision_totals = [float(usage.get("total_tokens") or 0) for usage in decisions]
    decision_counts = [float(row.get("decision_count") or 0) for row in completed]
    all_totals = [
        total + decision
        for total, decision in zip(totals, decision_totals, strict=True)
    ]
    iterations = [float(row.get("iterations") or 0) for row in completed]
    rebuilds = [float(row.get("rebuilds") or 0) for row in completed]
    estimated = [float(row.get("estimated_context_tokens") or 0) for row in completed]
    walls = [float(row.get("wall_seconds") or 0.0) for row in completed]
    intervals: dict[str, list[float]] = {}
    for key, values in (
        ("success_rate", [1.0 if row.get("success") else 0.0 for row in rows]),
        ("context_recall", recalls),
        ("context_precision", precisions),
        ("hit_rate", hits),
        ("total_tokens_mean", totals),
        ("prompt_tokens_mean", prompt),
        ("completion_tokens_mean", completion),
        ("cache_read_mean", cache_read),
        ("cache_creation_mean", cache_creation),
        ("decision_tokens_mean", decision_totals),
        ("all_tokens_mean", all_totals),
        ("iterations_mean", iterations),
        ("rebuilds_mean", rebuilds),
        ("estimated_context_tokens_mean", estimated),
        ("wall_seconds_mean", walls),
    ):
        interval = analysis.bootstrap_interval(
            values, confidence=confidence, resamples=resamples, seed=seed
        )
        if interval is not None:
            intervals[key] = interval
    return {
        "policy": policy["name"],
        "kind": policy["kind"],
        "input_policy": policy.get("input_policy", ""),
        "input_kind": policy.get("input_kind", ""),
        "runs": runs,
        "errors": errors,
        "successes": successes,
        "success_rate": round(successes / runs, 4) if runs else 0.0,
        "recall_runs": len(recalls),
        "context_recall": round(analysis.mean(recalls), 4) if recalls else None,
        "precision_runs": len(precisions),
        "context_precision": (
            round(analysis.mean(precisions), 4) if precisions else None
        ),
        "hit_runs": len(hits),
        "hit_rate": round(analysis.mean(hits), 4) if hits else None,
        "tokens_total": {
            "prompt_tokens": int(sum(prompt)),
            "completion_tokens": int(sum(completion)),
            "cache_read": int(sum(cache_read)),
            "cache_creation": int(sum(cache_creation)),
            "total_tokens": int(sum(totals)),
        },
        "tokens_mean": {
            "prompt_tokens": round(analysis.mean(prompt), 1) if prompt else 0.0,
            "completion_tokens": (
                round(analysis.mean(completion), 1) if completion else 0.0
            ),
            "cache_read": (round(analysis.mean(cache_read), 1) if cache_read else 0.0),
            "cache_creation": (
                round(analysis.mean(cache_creation), 1) if cache_creation else 0.0
            ),
            "total_tokens": round(analysis.mean(totals), 1) if totals else 0.0,
        },
        "decision_count_mean": (
            round(analysis.mean(decision_counts), 2) if completed else 0.0
        ),
        "decision_tokens_total": {
            "prompt_tokens": int(sum(decision_prompt)),
            "completion_tokens": int(sum(decision_completion)),
            "cache_read": int(sum(decision_cache_read)),
            "cache_creation": int(sum(decision_cache_creation)),
            "total_tokens": int(sum(decision_totals)),
        },
        "decision_tokens_mean": (
            round(analysis.mean(decision_totals), 1) if decision_totals else 0.0
        ),
        "all_tokens_mean": (round(analysis.mean(all_totals), 1) if all_totals else 0.0),
        "iterations_mean": round(analysis.mean(iterations), 2) if completed else 0.0,
        "rebuilds_mean": round(analysis.mean(rebuilds), 2) if completed else 0.0,
        "max_context_tokens": max(
            (int(row.get("max_context_tokens") or 0) for row in completed),
            default=0,
        ),
        "estimated_context_tokens_mean": (
            round(analysis.mean(estimated), 1) if completed else 0.0
        ),
        "wall_seconds_mean": (round(analysis.mean(walls), 3) if walls else 0.0),
        "intervals": intervals,
    }


def _pair(
    rows_by_policy: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    confidence: float,
    resamples: int,
    seed: int,
) -> list[dict[str, Any]]:
    names = list(rows_by_policy)
    found: list[dict[str, Any]] = []
    for left_index in range(len(names)):
        left_name = names[left_index]
        left = {(row["case"], row["repeat"]): row for row in rows_by_policy[left_name]}
        for right_index in range(left_index + 1, len(names)):
            right_name = names[right_index]
            right = {
                (row["case"], row["repeat"]): row for row in rows_by_policy[right_name]
            }
            keys = [key for key in left if key in right]
            if not keys:
                continue
            a = [left[key] for key in keys]
            b = [right[key] for key in keys]
            entry: dict[str, Any] = {
                "a": left_name,
                "b": right_name,
                "runs": len(keys),
                "success": analysis.paired_binary(
                    [bool(row.get("success")) for row in a],
                    [bool(row.get("success")) for row in b],
                ),
            }
            both_ok = [
                (first, second)
                for first, second in zip(a, b, strict=True)
                if first.get("status") == "ok" and second.get("status") == "ok"
            ]
            if both_ok:
                for metric, measure in _PAIRED_METRICS:
                    entry[metric] = analysis.paired_continuous(
                        [measure(first) for first, _ in both_ok],
                        [measure(second) for _, second in both_ok],
                        confidence=confidence,
                        resamples=resamples,
                        seed=seed,
                    )
            recalled = [
                (first, second)
                for first, second in both_ok
                if first.get("context_recall") is not None
                and second.get("context_recall") is not None
            ]
            if recalled:
                entry["context_recall"] = analysis.paired_continuous(
                    [float(first["context_recall"]) for first, _ in recalled],
                    [float(second["context_recall"]) for _, second in recalled],
                    confidence=confidence,
                    resamples=resamples,
                    seed=seed,
                )
            precise = [
                (first, second)
                for first, second in both_ok
                if first.get("context_precision") is not None
                and second.get("context_precision") is not None
            ]
            if precise:
                entry["context_precision"] = analysis.paired_continuous(
                    [float(first["context_precision"]) for first, _ in precise],
                    [float(second["context_precision"]) for _, second in precise],
                    confidence=confidence,
                    resamples=resamples,
                    seed=seed,
                )
            hit = [
                (first, second)
                for first, second in both_ok
                if first.get("context_hit") is not None
                and second.get("context_hit") is not None
            ]
            if hit:
                entry["context_hit"] = analysis.paired_binary(
                    [bool(first["context_hit"]) for first, _ in hit],
                    [bool(second["context_hit"]) for _, second in hit],
                )
            found.append(entry)
    return found


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, list):
        return ";".join(str(item) for item in value)
    return value


def _write_summary_csv(aggregates: Sequence[Mapping[str, Any]], path: Path) -> None:
    columns = (
        "policy",
        "kind",
        "input_policy",
        "input_kind",
        "runs",
        "errors",
        "successes",
        "success_rate",
        "success_rate_ci_low",
        "success_rate_ci_high",
        "recall_runs",
        "context_recall",
        "context_recall_ci_low",
        "context_recall_ci_high",
        "precision_runs",
        "context_precision",
        "context_precision_ci_low",
        "context_precision_ci_high",
        "hit_runs",
        "hit_rate",
        "hit_rate_ci_low",
        "hit_rate_ci_high",
        "tokens_total_prompt",
        "tokens_total_completion",
        "tokens_total_cache_read",
        "tokens_total_cache_creation",
        "tokens_total",
        "tokens_mean_prompt",
        "tokens_mean_completion",
        "tokens_mean_cache_read",
        "tokens_mean_cache_creation",
        "tokens_mean_total",
        "total_tokens_mean_ci_low",
        "total_tokens_mean_ci_high",
        "prompt_tokens_mean_ci_low",
        "prompt_tokens_mean_ci_high",
        "completion_tokens_mean_ci_low",
        "completion_tokens_mean_ci_high",
        "cache_read_mean_ci_low",
        "cache_read_mean_ci_high",
        "cache_creation_mean_ci_low",
        "cache_creation_mean_ci_high",
        "decision_count_mean",
        "decision_tokens_total_prompt",
        "decision_tokens_total_completion",
        "decision_tokens_total_cache_read",
        "decision_tokens_total_cache_creation",
        "decision_tokens_total",
        "decision_tokens_mean",
        "decision_tokens_mean_ci_low",
        "decision_tokens_mean_ci_high",
        "all_tokens_mean",
        "all_tokens_mean_ci_low",
        "all_tokens_mean_ci_high",
        "iterations_mean",
        "iterations_mean_ci_low",
        "iterations_mean_ci_high",
        "rebuilds_mean",
        "rebuilds_mean_ci_low",
        "rebuilds_mean_ci_high",
        "max_context_tokens",
        "estimated_context_tokens_mean",
        "estimated_context_tokens_mean_ci_low",
        "estimated_context_tokens_mean_ci_high",
        "wall_seconds_mean",
        "wall_seconds_mean_ci_low",
        "wall_seconds_mean_ci_high",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for row in aggregates:
            intervals = row.get("intervals") or {}
            total = row.get("tokens_total") or {}
            mean = row.get("tokens_mean") or {}
            decision_total = row.get("decision_tokens_total") or {}
            flat = {
                **row,
                "success_rate_ci_low": intervals.get("success_rate", [None, None])[0],
                "success_rate_ci_high": intervals.get("success_rate", [None, None])[1],
                "context_recall_ci_low": intervals.get("context_recall", [None, None])[
                    0
                ],
                "context_recall_ci_high": intervals.get("context_recall", [None, None])[
                    1
                ],
                "context_precision_ci_low": intervals.get(
                    "context_precision", [None, None]
                )[0],
                "context_precision_ci_high": intervals.get(
                    "context_precision", [None, None]
                )[1],
                "hit_rate_ci_low": intervals.get("hit_rate", [None, None])[0],
                "hit_rate_ci_high": intervals.get("hit_rate", [None, None])[1],
                "tokens_total_prompt": total.get("prompt_tokens"),
                "tokens_total_completion": total.get("completion_tokens"),
                "tokens_total_cache_read": total.get("cache_read"),
                "tokens_total_cache_creation": total.get("cache_creation"),
                "tokens_total": total.get("total_tokens"),
                "tokens_mean_prompt": mean.get("prompt_tokens"),
                "tokens_mean_completion": mean.get("completion_tokens"),
                "tokens_mean_cache_read": mean.get("cache_read"),
                "tokens_mean_cache_creation": mean.get("cache_creation"),
                "tokens_mean_total": mean.get("total_tokens"),
                "total_tokens_mean_ci_low": intervals.get(
                    "total_tokens_mean", [None, None]
                )[0],
                "total_tokens_mean_ci_high": intervals.get(
                    "total_tokens_mean", [None, None]
                )[1],
                "prompt_tokens_mean_ci_low": intervals.get(
                    "prompt_tokens_mean", [None, None]
                )[0],
                "prompt_tokens_mean_ci_high": intervals.get(
                    "prompt_tokens_mean", [None, None]
                )[1],
                "completion_tokens_mean_ci_low": intervals.get(
                    "completion_tokens_mean", [None, None]
                )[0],
                "completion_tokens_mean_ci_high": intervals.get(
                    "completion_tokens_mean", [None, None]
                )[1],
                "cache_read_mean_ci_low": intervals.get(
                    "cache_read_mean", [None, None]
                )[0],
                "cache_read_mean_ci_high": intervals.get(
                    "cache_read_mean", [None, None]
                )[1],
                "cache_creation_mean_ci_low": intervals.get(
                    "cache_creation_mean", [None, None]
                )[0],
                "cache_creation_mean_ci_high": intervals.get(
                    "cache_creation_mean", [None, None]
                )[1],
                "decision_tokens_total_prompt": decision_total.get("prompt_tokens"),
                "decision_tokens_total_completion": decision_total.get(
                    "completion_tokens"
                ),
                "decision_tokens_total_cache_read": decision_total.get("cache_read"),
                "decision_tokens_total_cache_creation": decision_total.get(
                    "cache_creation"
                ),
                "decision_tokens_total": decision_total.get("total_tokens"),
                "decision_tokens_mean_ci_low": intervals.get(
                    "decision_tokens_mean", [None, None]
                )[0],
                "decision_tokens_mean_ci_high": intervals.get(
                    "decision_tokens_mean", [None, None]
                )[1],
                "all_tokens_mean_ci_low": intervals.get(
                    "all_tokens_mean", [None, None]
                )[0],
                "all_tokens_mean_ci_high": intervals.get(
                    "all_tokens_mean", [None, None]
                )[1],
                "iterations_mean_ci_low": intervals.get(
                    "iterations_mean", [None, None]
                )[0],
                "iterations_mean_ci_high": intervals.get(
                    "iterations_mean", [None, None]
                )[1],
                "rebuilds_mean_ci_low": intervals.get("rebuilds_mean", [None, None])[0],
                "rebuilds_mean_ci_high": intervals.get("rebuilds_mean", [None, None])[
                    1
                ],
                "estimated_context_tokens_mean_ci_low": intervals.get(
                    "estimated_context_tokens_mean", [None, None]
                )[0],
                "estimated_context_tokens_mean_ci_high": intervals.get(
                    "estimated_context_tokens_mean", [None, None]
                )[1],
                "wall_seconds_mean_ci_low": intervals.get(
                    "wall_seconds_mean", [None, None]
                )[0],
                "wall_seconds_mean_ci_high": intervals.get(
                    "wall_seconds_mean", [None, None]
                )[1],
            }
            writer.writerow([_cell(flat.get(column)) for column in columns])


def _write_rows_csv(rows: Sequence[Mapping[str, Any]], path: Path) -> None:
    columns = (
        "case",
        "tags",
        "policy",
        "input_policy",
        "input_kind",
        "repeat",
        "agent",
        "status",
        "success",
        "failed_checks",
        "answer",
        "answers",
        "messages",
        "iterations",
        "model",
        "stop_reason",
        "prompt_tokens",
        "completion_tokens",
        "cache_read",
        "cache_creation",
        "total_tokens",
        "decision_count",
        "decision_tokens",
        "context_recall",
        "context_precision",
        "context_hit",
        "relevant",
        "final_context",
        "rebuilds",
        "estimated_context_tokens",
        "max_context_tokens",
        "wall_seconds",
        "error",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(columns)
        for row in rows:
            usage = row.get("usage") or {}
            decisions = row.get("decision_usage") or {}
            flat = {
                **row,
                **{key: usage.get(key) for key in (*_USAGE_KEYS, "total_tokens")},
                "decision_count": row.get("decision_count"),
                "decision_tokens": decisions.get("total_tokens"),
            }
            writer.writerow([_cell(flat.get(column)) for column in columns])


async def _open_live_backend(
    config: Config, *, recording: Path
) -> tuple[RecordingBackend, Any]:
    """Open the configured default model as a recording backend."""
    from slife.clients.model import open_backend

    name, provider, settings = config.resolve()
    url = config.server(provider.api).url
    client, backend = await open_backend(
        url,
        settings.model,
        provider=name,
        name=f"{name}/{settings.model}",
        server_name=API_SERVER_NAMES[provider.api],
    )
    return RecordingBackend(backend, path=recording), client


async def _settle_hub(client: Client, *, timeout: float | None = None) -> None:
    """Wait until every source the hub requires is ready.

    The in-process hub asks its sources asynchronously; a test's in-memory
    plugins and the machine's daemons alike need a moment before the model's
    tool list is complete.  Asking `servers` is also what starts the attempts.
    """
    budget = _T.timeouts.work.hub if timeout is None else timeout
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        answer = await client.call_tool("servers", {})
        rows = answer.data.get("servers") if isinstance(answer.data, dict) else []
        waiting = [
            row
            for row in rows or []
            if row.get("required") and row.get("state") != "ready"
        ]
        if not waiting:
            return
        await asyncio.sleep(_T.timeouts.pacing.probe_poll)
    raise RuntimeError("a required hub source did not become ready")


async def _run_condition(
    cond_config: Config,
    policy_name: str,
    cases: Sequence[Case],
    *,
    trace_dir: Path,
    recording_path: Path,
    decisions_path: Path,
    agent_prefix: str,
    run_tag: str,
    repeat: int,
    embedder: Any,
    ask: Any,
    screen: Any,
    backend: Any,
    hub_transports: Mapping[str, Any] | None,
    policy_index: int,
    labels: list[dict[str, Any]],
    allowed_tools: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    close_backend: Any = None
    if backend is None:
        recorded, close_backend = await _open_live_backend(
            cond_config, recording=recording_path
        )
        live_backend: LLMBackend = recorded
    elif isinstance(backend, RecordingBackend):
        live_backend = backend
    else:
        live_backend = RecordingBackend(backend, path=recording_path)
    rows: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []

    def record_decision(facts: Mapping[str, Any]) -> None:
        """Append one context decision call to the condition's record."""
        entry = {"policy": policy_name, "at": now(), **facts}
        decisions.append(entry)
        decisions_path.parent.mkdir(parents=True, exist_ok=True)
        with decisions_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            )

    holder: dict[str, Any] = {}
    transports: dict[str, Any] = dict(hub_transports or {})
    transports["agent"] = lambda _settings: holder["agent"]
    ctx_client = Client(
        build_context(
            cond_config,
            embedder=embedder,
            ask=ask,
            screen=screen,
            on_decision=record_decision,
        )
    )
    hub_client = Client(
        build_hub(
            cond_config,
            transports=transports,
            embedder=embedder,
            # This condition's hub writes a catalogue of its own beside the
            # recordings: the home's `agents/tools.db` belongs to the live hub,
            # and a merge here (the `agent` source's harness tools follow the
            # condition's policy) must not purge the live policy's rows.
            catalogue_path=recording_path.parent / "tools.db",
        )
    )
    agent_server = build_agent(
        cond_config,
        backend=live_backend,
        context_client=ctx_client,
        # `_AllowedHub` is a duck-typed proxy over the real client: every method
        # but the filtered `call_tool` is forwarded by `__getattr__`, so the
        # runtime's use of it is a hub client's.
        hub_client=cast(
            Client,
            hub_client
            if allowed_tools is None
            else _AllowedHub(hub_client, allowed_tools),
        ),
    )
    holder["agent"] = agent_server
    try:
        async with ctx_client, hub_client:
            await _settle_hub(hub_client)
            async with Client(agent_server) as agent_client:
                for case_index, case in enumerate(cases, start=1):
                    for repeat_index in range(1, repeat + 1):
                        agent = (
                            f"{agent_prefix}-{run_tag}-{policy_index}-"
                            f"{case_index}-{repeat_index}"
                        )
                        try:
                            row, events = await _run_case(
                                agent_client,
                                ctx_client,
                                case,
                                agent=agent,
                                trace_dir=trace_dir,
                                policy=cond_config.messages_policy,
                                input_policy=cond_config.input_policy,
                                decisions=decisions,
                            )
                        except Exception as exc:  # noqa: BLE001 — one failed run is a row
                            agent_decisions = _agent_decisions(decisions, agent)
                            row = {
                                "case": case.id,
                                "tags": list(case.tags),
                                "policy": policy_name,
                                "repeat": repeat_index,
                                "agent": agent,
                                "status": "error",
                                "success": False,
                                "failed_checks": [],
                                "answer": "",
                                "answers": [],
                                "messages": len(case.messages),
                                "iterations": 0,
                                "model": "",
                                "stop_reason": "",
                                "usage": _zero_usage(),
                                "decision_calls": agent_decisions,
                                "decision_count": len(agent_decisions),
                                "decision_usage": _decision_usage(agent_decisions),
                                "context_recall": None,
                                "context_precision": None,
                                "context_hit": None,
                                "relevant": [],
                                "final_context": [],
                                "rebuilds": 0,
                                "estimated_context_tokens": 0,
                                "max_context_tokens": 0,
                                "wall_seconds": 0.0,
                                "error": str(exc),
                            }
                            events = []
                        row["policy"] = policy_name
                        row["repeat"] = repeat_index
                        rows.append(row)
                        if events and case.relevant and row.get("status") == "ok":
                            relevant = list(row.get("relevant") or [])
                            for event in events:
                                labels.append(
                                    {
                                        "event": event_key(event),
                                        "relevant": relevant,
                                    }
                                )
    finally:
        if close_backend is not None:
            from slife.libs.plugin.protocol import close_server

            await close_server(close_backend)
    return rows


def _slug(text: str) -> str:
    """A filename-fit spelling of *text*: unsafe characters become `-`."""
    return "".join(
        character if character.isalnum() or character in "-_." else "-"
        for character in text
    ).strip("-.")


async def run(
    home_dir: Path,
    cases: Sequence[Case] | Path,
    *,
    cases_path: Path | None = None,
    policies: Sequence[str] | None = None,
    input_policies: Sequence[str] | None = None,
    repeat: int = 1,
    agent_prefix: str = "eval",
    tags: Sequence[str] | None = None,
    config: Config | None = None,
    embedder: Any = None,
    ask: Any = None,
    screen: Any = None,
    backend: Any = None,
    hub_transports: Mapping[str, Any] | None = None,
    allowed_tools: Collection[str] | None = None,
    out: Path | None = None,
    csv_out: Path | None = None,
    rows_out: Path | None = None,
    confidence: float = 0.95,
    resamples: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Run *cases* through the real run pipeline under each named policy.

    *policies* names `messages.live_context` definitions and *input_policies*
    names `input` definitions; the matrix runs every pair of them (with no
    explicit list, `eval.input_policies` when non-empty, otherwise the selected
    `input.policy` alone).  When more than one input policy is given — or the
    named one is not the selected one — each condition is labelled
    `<live>+<input>` so the two strategies compare as paired conditions with
    the same `comparisons` statistics.  A policy name containing `+` that
    makes two conditions share a label is refused.

    Writes the JSON matrix report to *out* (default `runtime/eval-matrix.json`),
    and optional summary/row CSV files.  The run directory
    `runtime/eval-runs/<tag>/` keeps each policy's backend recording and
    labels file; each policy's context trace is written under its own
    `runtime/eval-trace/<tag>/<n>-<policy>/` directory so it replays with the
    policy's kind.  *cases_path* names the file a pre-loaded *cases* suite came
    from, for the report's provenance.
    """
    home_dir = Path(home_dir)
    source: Path | None = Path(cases_path) if cases_path is not None else None
    if isinstance(cases, (str, Path)):
        source = Path(cases)
        suite = load_cases(source)
    else:
        suite = tuple(cases)
    if source is not None and not source.is_file():
        raise ValueError(f"no cases file at {source}")
    if not suite:
        raise ValueError("the case suite is empty")
    if tags:
        wanted = set(tags)
        suite = tuple(case for case in suite if wanted & set(case.tags))
        if not suite:
            raise ValueError(
                "no case carries any of the tags: " + ", ".join(sorted(wanted))
            )
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        raise ValueError(f"repeat {repeat!r} is not a positive integer")
    if not 0 < confidence < 1:
        raise ValueError(
            f"confidence {confidence!r} is not a fraction (0 < confidence < 1)"
        )
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError(f"resamples {resamples!r} is not a positive integer")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"seed {seed!r} is not an integer")
    prefix = _slug(agent_prefix)
    if not prefix:
        raise ValueError(f"agent prefix {agent_prefix!r} is empty")
    if config is None:
        config = host_config.load(home_dir / "slife.yaml")
    loaded = config.context_config
    if loaded.path is None:
        loaded = load_context_config(home_dir / CONTEXT_CONFIG_NAME)
    names = list(loaded.eval.policies) if policies is None else list(policies)
    if not names:
        raise ValueError(
            "no live_context policies selected: name one with --policy or eval.policies"
        )
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"policy name(s) repeated: {', '.join(repeated)}")
    resolved = {name: loaded.messages_named(name) for name in names}
    selected_input = loaded.input_policy().name
    if input_policies is None:
        input_names = list(loaded.eval.input_policies) or [selected_input]
    else:
        input_names = list(input_policies)
    if not input_names:
        input_names = [selected_input]
    repeated_inputs = sorted(
        {name for name in input_names if input_names.count(name) > 1}
    )
    if repeated_inputs:
        raise ValueError(f"input policy name(s) repeated: {', '.join(repeated_inputs)}")
    resolved_inputs = {name: loaded.input_named(name) for name in input_names}
    # **A condition is one (live_context, input) pair.**  A single input policy
    # — the selected one when none was named — keeps the old plain label; more
    # than one (or one that is not the selection) labels the condition
    # `<live>+<input>` so the input strategies compare as paired conditions.
    conditions: list[tuple[str, str, str]] = []
    for live_name in names:
        for input_name in input_names:
            label = (
                live_name
                if input_names == [selected_input]
                else f"{live_name}+{input_name}"
            )
            conditions.append((label, live_name, input_name))
    labels_seen = [label for label, _live, _input in conditions]
    repeated_labels = sorted(
        {label for label in labels_seen if labels_seen.count(label) > 1}
    )
    if repeated_labels:
        raise ValueError(
            "condition label(s) repeat: "
            + ", ".join(repeated_labels)
            + " — a policy name containing '+' collides with the <live>+<input> "
            "label"
        )
    run_tag = uuid.uuid4().hex[:8]
    trace_root = home_dir / "runtime" / "eval-trace" / run_tag
    run_dir = home_dir / "runtime" / "eval-runs" / run_tag
    run_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    recordings: dict[str, str] = {}
    traces: dict[str, str] = {}
    decision_paths: dict[str, str] = {}
    labels_by_policy: dict[str, list[dict[str, Any]]] = {}
    with paths.in_home(home_dir):
        for policy_index, (label, live_name, input_name) in enumerate(
            conditions, start=1
        ):
            recording_path = run_dir / f"recording-{policy_index}.jsonl"
            recordings[label] = str(recording_path)
            decisions_path = run_dir / f"decisions-{policy_index}.jsonl"
            policy_trace = trace_root / f"{policy_index}-{_slug(label) or 'policy'}"
            traces[label] = str(policy_trace)
            policy_labels: list[dict[str, Any]] = []
            labels_by_policy[label] = policy_labels
            chosen = loaded.selecting("messages.live_context", live_name).selecting(
                "input", input_name
            )
            cond_config = replace(
                config,
                context_config=replace(
                    chosen,
                    trace=TraceSettings(enabled=True, path=str(policy_trace)),
                ),
            )
            condition_rows = await _run_condition(
                cond_config,
                label,
                suite,
                trace_dir=policy_trace,
                recording_path=recording_path,
                decisions_path=decisions_path,
                agent_prefix=prefix,
                run_tag=run_tag,
                repeat=repeat,
                embedder=embedder,
                ask=ask,
                screen=screen,
                backend=backend,
                hub_transports=hub_transports,
                policy_index=policy_index,
                labels=policy_labels,
                allowed_tools=(
                    frozenset(allowed_tools) if allowed_tools is not None else None
                ),
            )
            for row in condition_rows:
                row["input_policy"] = input_name
                row["input_kind"] = resolved_inputs[input_name].kind
            rows.extend(condition_rows)
            if decisions_path.is_file():
                decision_paths[label] = str(decisions_path)
    label_paths: dict[str, str] = {}
    for policy_index, (label, _live_name, _input_name) in enumerate(
        conditions, start=1
    ):
        if not labels_by_policy[label]:
            continue
        path = run_dir / f"labels-{policy_index}.jsonl"
        path.write_text(
            "".join(
                json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                for item in labels_by_policy[label]
            ),
            encoding="utf-8",
        )
        label_paths[label] = str(path)
    by_policy: dict[str, list[dict[str, Any]]] = {
        label: [row for row in rows if row["policy"] == label]
        for label, _live_name, _input_name in conditions
    }
    policy_meta = {
        label: {
            "name": label,
            "kind": resolved[live_name].kind,
            "settings": asdict(cast(Any, resolved[live_name].settings)),
            "input_policy": input_name,
            "input_kind": resolved_inputs[input_name].kind,
        }
        for label, live_name, input_name in conditions
    }
    aggregates = [
        _aggregate(
            by_policy[label],
            policy_meta[label],
            confidence=confidence,
            resamples=resamples,
            seed=seed,
        )
        for label, _live_name, _input_name in conditions
    ]
    provider_name, _, model_settings = config.resolve()
    embedding = config.embeddings.active_provider()
    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "kind": "eval",
        "generated_at": now(),
        "home": str(home_dir),
        "provenance": {
            "slife_version": __version__,
            "report_version": REPORT_VERSION,
            "context_config": str(loaded.path) if loaded.path is not None else "",
            "context_config_digest": (
                _digest(Path(loaded.path))
                if loaded.path is not None and Path(loaded.path).is_file()
                else ""
            ),
            "cases_file": str(source) if source is not None else "",
            "cases_digest": _digest(source) if source is not None else "",
            "tags": sorted(set(tags)) if tags else [],
            "cases": [case.id for case in suite],
            "allowed_tools": (
                sorted(allowed_tools) if allowed_tools is not None else None
            ),
            "model": {
                "provider": provider_name,
                "model": model_settings.model,
                "context_window": model_settings.context_window,
                "max_tokens": model_settings.max_tokens,
            },
            "embeddings": {
                "provider": embedding.name,
                "model": embedding.model,
                "rerank_model": embedding.rerank_model,
            },
            "policies": {
                name: {
                    "kind": policy.kind,
                    "settings": asdict(cast(Any, policy.settings)),
                }
                for name, policy in resolved.items()
            },
            "input_policies": {
                name: {
                    "kind": policy.kind,
                    "settings": asdict(cast(Any, policy.settings)),
                }
                for name, policy in resolved_inputs.items()
            },
            "surfaces": {
                path: {
                    "policy": surface.policy().name,
                    "kind": surface.policy().kind,
                    "settings": asdict(cast(Any, surface.policy().settings)),
                    "surface_settings": (
                        asdict(cast(Any, surface.settings))
                        if surface.settings is not None
                        else {}
                    ),
                }
                for path, surface in sorted(loaded.surfaces.items())
            },
            "traces": traces,
            "run_dir": str(run_dir),
            "recordings": recordings,
            "decisions": decision_paths,
            "labels": label_paths,
        },
        "statistics": {
            "confidence": confidence,
            "resamples": resamples,
            "seed": seed,
            "repeat": repeat,
        },
        "aggregates": aggregates,
        "comparisons": _pair(
            by_policy, confidence=confidence, resamples=resamples, seed=seed
        ),
        "rows": rows,
    }
    report_path = (
        Path(out) if out is not None else home_dir / "runtime" / "eval-matrix.json"
    )
    report["report_path"] = str(report_path)
    exports: dict[str, str] = {}
    if csv_out is not None:
        _write_summary_csv(aggregates, Path(csv_out))
        exports["csv"] = str(csv_out)
    if rows_out is not None:
        _write_rows_csv(rows, Path(rows_out))
        exports["rows"] = str(rows_out)
    if exports:
        report["exports"] = exports
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def _print_report(report: Mapping[str, Any]) -> None:
    print(
        f"cases={len({row['case'] for row in report.get('rows') or []})} "
        f"runs={len(report.get('rows') or [])}"
    )
    for row in report.get("aggregates") or []:
        recall = row.get("context_recall")
        print(
            f"policy={row.get('policy')} runs={row.get('runs')} "
            f"errors={row.get('errors')} success={row.get('successes')}/"
            f"{row.get('runs')} ({row.get('success_rate')}) "
            f"recall={recall} "
            f"tokens_mean={row.get('tokens_mean', {}).get('total_tokens')} "
            f"decision_tokens_mean={row.get('decision_tokens_mean')} "
            f"all_tokens_mean={row.get('all_tokens_mean')} "
            f"wall_mean={row.get('wall_seconds_mean')}"
        )
    for pair in report.get("comparisons") or []:
        success = pair.get("success") or {}
        recall = pair.get("context_recall") or {}
        tokens = pair.get("total_tokens") or {}
        decisions = pair.get("decision_tokens") or {}
        all_tokens = pair.get("all_tokens") or {}
        estimated = pair.get("estimated_context_tokens") or {}
        print(
            f"compare {pair.get('a')} vs {pair.get('b')} "
            f"runs={pair.get('runs')} success_p={success.get('p_value')} "
            f"recall_diff={recall.get('mean_diff')} p={recall.get('p_value')} "
            f"tokens_diff={tokens.get('mean_diff')} p={tokens.get('p_value')} "
            f"decision_diff={decisions.get('mean_diff')} "
            f"all_diff={all_tokens.get('mean_diff')} "
            f"context_diff={estimated.get('mean_diff')} "
            f"p={estimated.get('p_value')}"
        )
    print(f"report: {report.get('report_path')}")


def _ensure_stack(config: Config, config_path: Path) -> list[str]:
    """Bring up what is missing quietly; answer the failed servers' names."""
    from slife.libs.host.launcher import ensure_all

    failed: list[str] = []
    for outcome in ensure_all(config, config_path=config_path):
        if not outcome.ok:
            failed.append(f"{outcome.spec.name}: {outcome.status.value}")
    return failed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m slife.lab.eval",
        description="Run evaluation cases through the real run pipeline per policy.",
    )
    parser.add_argument("--home", default=None, help="the home to evaluate in")
    parser.add_argument("--cases", required=True, help="the YAML case file")
    parser.add_argument(
        "--policy",
        action="append",
        dest="policies",
        default=None,
        help="a live_context policy name; repeat to compare "
        "(default: context.yaml's eval.policies)",
    )
    parser.add_argument(
        "--input-policy",
        action="append",
        dest="input_policies",
        default=None,
        help="an input-folding policy name; repeat to compare "
        "(default: the selected input.policy, or context.yaml's eval.input_policies)",
    )
    parser.add_argument(
        "--repeat", type=int, default=1, help="runs per case per policy (default: 1)"
    )
    parser.add_argument(
        "--tag",
        action="append",
        dest="tags",
        default=None,
        help="keep cases carrying at least one of these tags; repeatable",
    )
    parser.add_argument(
        "--agent-prefix", default="eval", help="prefix for the evaluation agents"
    )
    parser.add_argument(
        "--tools",
        choices=("memory", "all"),
        default="memory",
        help=(
            "which hub tools the eval agents may call: `memory` (default) is "
            "the conversation record and the harness tools only, so an agent "
            "cannot answer from the machine's files or the web; `all` leaves "
            "the hub unfiltered"
        ),
    )
    parser.add_argument("--out", default=None, help="where the JSON report goes")
    parser.add_argument("--csv", default=None, help="write the summary CSV here")
    parser.add_argument("--rows", default=None, help="write the per-run CSV here")
    parser.add_argument("--confidence", type=float, default=0.95)
    parser.add_argument("--resamples", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="do not bring up the machine's servers before running",
    )
    args = parser.parse_args(argv)
    home_dir = Path(args.home) if args.home else paths.home()
    from slife.libs.host.launcher import register_client, unregister_client

    # **A home named here is the data directory this run goes through.**  The
    # servers this process starts are spawned with `--data-dir` taken from
    # `paths.data_dir()` (`launcher._argv`), and a process whose working
    # directory is not a checkout reads that from `~/.slife` — a directory a
    # machine with no installation has no `slife.yaml` in.  Setting the
    # documented override for the length of the call makes `--home` mean the
    # same thing from any directory, and the previous value is put back so a
    # caller who embedded `main` keeps its own.
    previous_data_dir = os.environ.get(paths.DATA_ENV_VAR)
    if args.home:
        os.environ[paths.DATA_ENV_VAR] = str(home_dir.resolve())
    client: Any = None
    try:
        config = host_config.load(home_dir / "slife.yaml")
        suite = load_cases(Path(args.cases))
        # **This process is a client of the shared servers while it runs.**
        # Without the record the last other client out stops the machine's
        # daemons under a live evaluation, and the next embeddings or model
        # call fails mid-run; the launcher's client books are what
        # `others_running()` counts.
        client = register_client(args.agent_prefix or "eval")
        if not args.no_start:
            failed = _ensure_stack(config, home_dir / "slife.yaml")
            if failed:
                print("error: could not start: " + "; ".join(failed), file=sys.stderr)
                return 2
        report = asyncio.run(
            run(
                home_dir,
                suite,
                cases_path=Path(args.cases),
                policies=args.policies,
                input_policies=args.input_policies,
                repeat=args.repeat,
                agent_prefix=args.agent_prefix,
                tags=args.tags,
                config=config,
                allowed_tools=EVAL_TOOLS if args.tools == "memory" else None,
                out=Path(args.out) if args.out else None,
                csv_out=Path(args.csv) if args.csv else None,
                rows_out=Path(args.rows) if args.rows else None,
                confidence=args.confidence,
                resamples=args.resamples,
                seed=args.seed,
            )
        )
    except (
        CaseError,
        ContextConfigError,
        host_config.ConfigError,
        RuntimeError,
        ValueError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        if client is not None:
            unregister_client(client)
        if args.home:
            if previous_data_dir is None:
                os.environ.pop(paths.DATA_ENV_VAR, None)
            else:
                os.environ[paths.DATA_ENV_VAR] = previous_data_dir
    _print_report(report)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
