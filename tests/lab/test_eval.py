"""The eval lane: cases through the real run pipeline, per policy."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from slife.lab import analysis
from slife.lab import cases as case_format
from slife.lab import eval as lab_eval
from slife.lab.labels import load_labels
from slife.lab.trace import read_events
from slife.libs.agent.messages import StreamChatResult, Usage
from slife.libs.host import paths
from slife.libs.host.config import default_config
from slife.libs.host.context_config import load_context_config
from slife.libs.host.runtime import live_clients
from slife.libs.model.base import Chunk, Stream
from slife.libs.store.db import MessageStore, database_path
from tests.fakes import StubEmbedder, plugin_transports

pytestmark = pytest.mark.unit

EMBEDDER = StubEmbedder()

LAB_CONFIG = """\
version: 2
input:
  policy: as_tool_pairs
  policies:
    basic:
      kind: basic
    as_tool_pairs:
      kind: as_tool_pairs
tool_schema:
  tool_load:
    policy: default
    policies:
      default:
        kind: autoload_unload
messages:
  tool_result:
    policy: keep_head_dump
    policies:
      keep_head_dump:
        kind: keep_head_dump
  live_context:
    compact_at: 0.9
    keyword_weight: 1.0
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 80
        min_similarity: 0.52
        rerank_min_score: 0.3
        decision_output: 1024
      message_granularity_tiny:
        kind: message_granularity
        ceiling: 0.0001
      model_managed:
        kind: model_managed
        fit_at: 0.9
trace:
  enabled: false
  path: runtime/context-trace
eval:
  policies: [message_granularity]
  ceiling_sweep: []
  out: runtime/eval-report.json
"""

CASES = """\
version: 1
cases:
  - id: recall-trump
    history:
      - user: "trump one"
        assistant: "answer one trump"
    context: []
    messages: ["what about trump?"]
    expect:
      contains: ["yes"]
    relevant: [1]
    tags: [recall]
  - id: plain
    messages: ["say yes"]
    expect:
      contains: ["YES"]
"""


def _home(home: Path) -> Path:
    (home / "context.yaml").write_text(LAB_CONFIG, encoding="utf-8")
    return home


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


class AlwaysAnswer:
    """A stateless agent backend: one text, one model call per run."""

    name = "fake"

    def __init__(self, text: str = "yes 1") -> None:
        self.text = text

    def stream(self, messages: list[Any], tools: list[Any]) -> Stream:
        async def chunks() -> AsyncIterator[Chunk]:
            yield Chunk(text=self.text)

        async def result() -> StreamChatResult:
            return StreamChatResult(
                text=self.text,
                stop_reason="stop",
                usage=Usage(prompt_tokens=10, completion_tokens=2),
            )

        return Stream(chunks=chunks(), result=result())


def _mg_row_ids(messages: list[dict[str, Any]]) -> list[str]:
    """The row ids shown on a message_granularity document page."""
    text = str(messages[-1].get("content") or "")
    return [
        str(json.loads(line)["id"])
        for line in text.splitlines()
        if line.startswith('{"id"')
    ]


class Screen:
    async def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
    ) -> str:
        return json.dumps({"keep": _mg_row_ids(messages)})


async def _decide(
    agent: str,
    subagent: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    usage: str = "",
) -> str:
    text = "\n".join(str(message.get("content") or "") for message in messages)
    recall = {"query": "trump"} if "trump" in text else {}
    return json.dumps({"keep": _mg_row_ids(messages), "recall": recall})


@pytest.mark.asyncio
async def test_the_matrix_measures_success_recall_and_cost(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )
    out = tmp_path / "matrix.json"
    csv_out = tmp_path / "summary.csv"
    rows_out = tmp_path / "rows.csv"
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity", "message_granularity_tiny"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=out,
        csv_out=csv_out,
        rows_out=rows_out,
        seed=7,
        resamples=200,
    )

    assert report["kind"] == "eval"
    assert report["statistics"]["seed"] == 7
    assert report["provenance"]["cases_file"] == str(cases_path)
    assert len(report["provenance"]["cases_digest"]) == 64
    assert report["provenance"]["tags"] == []
    assert report["provenance"]["context_config"] == str(home / "context.yaml")
    assert report["provenance"]["model"]["provider"] == "deepseek"
    assert report["provenance"]["model"]["model"] == "deepseek-flash"
    assert report["provenance"]["model"]["context_window"] == 8000
    assert report["provenance"]["embeddings"]["provider"] == "local"
    assert report["provenance"]["policies"]["message_granularity"]["kind"] == (
        "message_granularity"
    )
    assert (
        report["provenance"]["surfaces"]["messages.live_context"]["surface_settings"][
            "compact_at"
        ]
        == 0.9
    )
    assert (
        report["provenance"]["surfaces"]["messages.live_context"]["surface_settings"][
            "keyword_weight"
        ]
        == 1.0
    )
    assert (
        "compact_at"
        not in report["provenance"]["policies"]["message_granularity"]["settings"]
    )
    assert (
        "keyword_weight"
        not in report["provenance"]["policies"]["message_granularity"]["settings"]
    )
    assert [row["policy"] for row in report["aggregates"]] == [
        "message_granularity",
        "message_granularity_tiny",
    ]
    by_case_policy = {(row["case"], row["policy"]): row for row in report["rows"]}
    assert len(by_case_policy) == 4
    recall_ok = by_case_policy[("recall-trump", "message_granularity")]
    recall_none = by_case_policy[("recall-trump", "message_granularity_tiny")]
    assert recall_ok["status"] == "ok" and recall_ok["success"] is True
    assert recall_ok["context_recall"] == 1.0
    assert recall_ok["context_precision"] == 1.0
    assert recall_ok["context_hit"] is True
    assert recall_ok["answers"] == ["yes 1"]
    assert recall_ok["error"] == ""
    assert recall_ok["tags"] == ["recall"]
    assert recall_none["context_recall"] == 0.0
    assert recall_none["context_precision"] == 0.0
    assert recall_none["context_hit"] is False
    assert recall_ok["usage"]["total_tokens"] == 12
    assert recall_ok["iterations"] == 1
    assert [call["kind"] for call in recall_ok["decision_calls"]] == [
        "select",
        "screen",
    ]
    assert recall_ok["decision_count"] == 2
    assert recall_ok["decision_usage"]["total_tokens"] == 0
    assert all(call["usage"] is None for call in recall_ok["decision_calls"])
    plain = by_case_policy[("plain", "message_granularity")]
    assert plain["success"] is True and plain["context_recall"] is None
    assert plain["context_precision"] is None and plain["context_hit"] is None
    assert plain["answers"] == ["yes 1"]
    assert plain["tags"] == []
    assert [call["kind"] for call in plain["decision_calls"]] == ["select"]
    assert plain["decision_count"] == 1

    whole, tiny = report["aggregates"]
    assert whole["success_rate"] == 1.0 and whole["errors"] == 0
    assert whole["context_recall"] == 1.0 and whole["recall_runs"] == 1
    assert whole["context_precision"] == 1.0 and whole["precision_runs"] == 1
    assert whole["hit_rate"] == 1.0 and whole["hit_runs"] == 1
    assert tiny["context_recall"] == 0.0
    assert tiny["context_precision"] == 0.0 and tiny["hit_rate"] == 0.0
    assert whole["tokens_total"]["total_tokens"] == 24
    assert whole["tokens_total"]["cache_read"] == 0
    assert whole["tokens_mean"]["total_tokens"] == 12.0
    assert whole["tokens_mean"]["cache_creation"] == 0.0
    assert whole["decision_count_mean"] == 1.5
    assert whole["decision_tokens_mean"] == 0.0
    assert whole["decision_tokens_total"]["total_tokens"] == 0
    assert whole["all_tokens_mean"] == 12.0
    for key in (
        "success_rate",
        "context_recall",
        "context_precision",
        "hit_rate",
        "total_tokens_mean",
        "prompt_tokens_mean",
        "completion_tokens_mean",
        "cache_read_mean",
        "cache_creation_mean",
        "decision_tokens_mean",
        "all_tokens_mean",
        "iterations_mean",
        "rebuilds_mean",
        "estimated_context_tokens_mean",
        "wall_seconds_mean",
    ):
        assert key in whole["intervals"], key

    assert len(report["comparisons"]) == 1
    comparison = report["comparisons"][0]
    assert comparison["success"]["events"] == 2
    assert comparison["context_recall"]["mean_diff"] == 1.0
    assert comparison["context_precision"]["mean_diff"] == 1.0
    assert comparison["context_hit"]["events"] == 1
    assert comparison["total_tokens"]["mean_diff"] == 0.0
    assert comparison["prompt_tokens"]["mean_diff"] == 0.0
    assert comparison["completion_tokens"]["mean_diff"] == 0.0
    assert comparison["cache_read"]["mean_diff"] == 0.0
    assert comparison["cache_creation"]["mean_diff"] == 0.0
    assert comparison["decision_tokens"]["mean_diff"] == 0.0
    assert comparison["all_tokens"]["mean_diff"] == 0.0
    assert comparison["estimated_context_tokens"]["events"] == 2
    assert comparison["max_context_tokens"]["events"] == 2
    assert comparison["iterations"]["mean_diff"] == 0.0
    assert comparison["rebuilds"]["mean_diff"] == 0.0
    assert comparison["wall_seconds"]["events"] == 2

    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["aggregates"] == report["aggregates"]
    assert written["report_path"] == str(out)
    assert written["exports"] == {"csv": str(csv_out), "rows": str(rows_out)}
    assert report["provenance"]["cases"] == ["recall-trump", "plain"]
    assert len(report["provenance"]["context_config_digest"]) == 64
    assert csv_out.is_file() and rows_out.is_file()
    summary_header = csv_out.read_text(encoding="utf-8").splitlines()[0]
    assert "context_recall" in summary_header
    assert "context_precision" in summary_header
    assert "hit_rate_ci_high" in summary_header
    assert "prompt_tokens_mean_ci_low" in summary_header
    assert "tokens_total_cache_read" in summary_header
    rows_lines = rows_out.read_text(encoding="utf-8").splitlines()
    assert len(rows_lines) == 5
    assert "tags" in rows_lines[0].split(",")
    assert "answers" in rows_lines[0].split(",")
    assert "context_precision" in rows_lines[0].split(",")
    assert any(line.startswith("recall-trump,recall,") for line in rows_lines[1:])

    run_dir = Path(report["provenance"]["run_dir"])
    recording = Path(report["provenance"]["recordings"]["message_granularity"])
    calls = [
        json.loads(line) for line in recording.read_text(encoding="utf-8").splitlines()
    ]
    assert len(calls) == 2
    assert calls[0]["model"] == "fake"
    assert calls[0]["reply"]["text"] == "yes 1"
    assert calls[0]["reply"]["usage"]["prompt_tokens"] == 10
    trace_dir = Path(report["provenance"]["traces"]["message_granularity"])
    assert any(trace_dir.glob("*.jsonl"))
    assert trace_dir != Path(report["provenance"]["traces"]["message_granularity_tiny"])
    labels_path = Path(report["provenance"]["labels"]["message_granularity"])
    labels = load_labels(labels_path)
    assert len(labels) == 1
    assert labels_path.parent == run_dir
    assert Path(report["provenance"]["labels"]["message_granularity_tiny"]).is_file()
    decisions_path = Path(report["provenance"]["decisions"]["message_granularity"])
    decision_lines = [
        json.loads(line)
        for line in decisions_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["kind"] for entry in decision_lines] == [
        "select",
        "screen",
        "select",
    ]
    assert decisions_path.parent == run_dir
    assert Path(report["provenance"]["decisions"]["message_granularity_tiny"]).is_file()
    events = []
    for file in trace_dir.glob("*.jsonl"):
        events.extend(read_events(file))
    assert {event["id"] for event in events} >= set(labels)


@pytest.mark.asyncio
async def test_the_eval_matrix_compares_the_two_input_strategies(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """**Both input strategies in one matrix**: conditions compare as pairs.

    The same recalled-history case and plain case run under `as_tool_pairs` and
    `basic` with one `messages.live_context` policy, labelled
    `<live>+<input>`.  Both must succeed, recover the recalled exchange, and
    record the strategy that ran — and the report's paired comparison measures
    the difference between the two strategies the way it measures any two
    policies (success, recall, tokens, context size).  The recorded model
    requests prove each strategy really ran its own message shape.
    """
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    loaded = load_context_config(home / "context.yaml")
    config = replace(_config_with_window(8000), context_config=loaded)
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity"],
        input_policies=["as_tool_pairs", "basic"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
    )

    labels = ["message_granularity+as_tool_pairs", "message_granularity+basic"]
    assert sorted(report["provenance"]["input_policies"]) == [
        "as_tool_pairs",
        "basic",
    ]
    assert [row["policy"] for row in report["aggregates"]] == labels
    for aggregate, input_name in zip(
        report["aggregates"], ["as_tool_pairs", "basic"], strict=True
    ):
        assert aggregate["kind"] == "message_granularity"
        assert aggregate["input_policy"] == input_name
        assert aggregate["input_kind"] == input_name
        assert aggregate["runs"] == 2
        assert aggregate["errors"] == 0
        assert aggregate["success_rate"] == 1.0
        assert aggregate["context_recall"] == 1.0
        assert aggregate["context_precision"] == 1.0
        assert aggregate["hit_rate"] == 1.0

    by_case = {(row["case"], row["policy"]): row for row in report["rows"]}
    assert len(by_case) == 4
    for input_name, label in zip(["as_tool_pairs", "basic"], labels, strict=True):
        recall = by_case[("recall-trump", label)]
        assert recall["status"] == "ok" and recall["success"] is True
        assert recall["input_policy"] == input_name
        assert recall["context_recall"] == 1.0 and recall["context_hit"] is True
        assert [call["kind"] for call in recall["decision_calls"]] == [
            "select",
            "screen",
        ]
        plain = by_case[("plain", label)]
        assert plain["status"] == "ok" and plain["success"] is True
        assert plain["input_policy"] == input_name
        assert plain["context_recall"] is None and plain["context_hit"] is None
        assert [call["kind"] for call in plain["decision_calls"]] == ["select"]

    assert len(report["comparisons"]) == 1
    comparison = report["comparisons"][0]
    assert (comparison["a"], comparison["b"]) == (labels[0], labels[1])
    assert comparison["runs"] == 2
    assert comparison["success"]["events"] == 2
    assert comparison["context_recall"]["mean_diff"] == 0.0
    assert comparison["estimated_context_tokens"]["events"] == 2
    assert comparison["total_tokens"]["events"] == 2

    # **The recorded model requests prove the strategy ran**, not only that
    # the metrics did: `basic` sends the prompt as a user message with no
    # input/answer pair in the tools or the history, while `as_tool_pairs`
    # opens on `user.j2` and folds the prompt into a `_check_new_input` pair.
    for input_name, label in zip(["as_tool_pairs", "basic"], labels, strict=True):
        recording = Path(report["provenance"]["recordings"][label])
        calls = [
            json.loads(line)
            for line in recording.read_text(encoding="utf-8").splitlines()
        ]
        assert len(calls) == 2
        prompts = [("what about trump?", "trump one"), ("say yes", None)]
        for call, (prompt_text, history_text) in zip(calls, prompts, strict=True):
            messages, tools = call["messages"], call["tools"]
            called = [
                entry["function"]["name"]
                for message in messages
                for entry in (message.get("tool_calls") or ())
            ]
            assert messages[0]["role"] == "system"
            if input_name == "basic":
                assert (
                    "_check_new_input" not in tools and "_check_new_answer" not in tools
                )
                assert "_check_new_input" not in called
                assert "_check_new_answer" not in called
                assert not any(
                    message["role"] == "user"
                    and str(message.get("content") or "").startswith(
                        "This is a continuous conversation"
                    )
                    for message in messages
                ), "basic has no fixed user.j2 opening"
                shown = [
                    str(message["content"])
                    for message in messages
                    if message["role"] == "user"
                ]
                assert any(
                    text.startswith("[RUN-PROMPT:") and text.endswith(prompt_text)
                    for text in shown
                )
                if history_text is not None:
                    assert history_text in shown, "recalled history as plain user rows"
            else:
                assert "_check_new_input" in tools and "_check_new_answer" in tools
                assert "_check_new_input" in called
                assert messages[1]["role"] == "user"
                assert messages[1]["content"].startswith(
                    "This is a continuous conversation"
                )
                assert messages[2]["role"] == "assistant"
                assert (
                    messages[2]["tool_calls"][0]["function"]["name"]
                    == "_check_new_input"
                )
                if history_text is not None:
                    assert any(
                        message["role"] == "tool"
                        and message.get("content") == history_text
                        for message in messages
                    ), "recalled history as harness pairs"


def test_cases_load_history_context_and_checks(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    path.write_text(CASES, encoding="utf-8")
    suite = case_format.load_cases(path)
    assert [case.id for case in suite] == ["recall-trump", "plain"]
    first, second = suite
    assert first.history_ids == (1,)
    assert first.initial_context() == ()
    assert first.context == ()
    assert first.relevant == (1,)
    assert first.tags == ("recall",)
    assert second.initial_context() == ()
    assert second.context is None
    assert case_format.evaluate_expectation(first.expect, "YES, it is 1") == (
        True,
        [],
    )
    ok, failed = case_format.evaluate_expectation(first.expect, "no")
    assert not ok and failed == ["missing 'yes'"]


def test_a_bad_case_file_is_refused_naming_the_place(tmp_path: Path) -> None:
    path = tmp_path / "cases.yaml"
    bad = """\
version: 1
cases:
  - id: one
    messages: ["go"]
    expect:
      contains: ["x"]
      extra: 1
"""
    path.write_text(bad, encoding="utf-8")
    with pytest.raises(case_format.CaseError, match="unknown key"):
        case_format.load_cases(path)
    path.write_text(
        """\
version: 1
cases:
  - id: one
    history:
      - user: "q"
        assistant: "a"
    context: [2]
    messages: ["go"]
    expect:
      contains: ["x"]
""",
        encoding="utf-8",
    )
    with pytest.raises(case_format.CaseError, match="not in the 1-exchange history"):
        case_format.load_cases(path)
    path.write_text(
        """\
version: 1
cases:
  - id: one
    messages: ["go"]
    expect:
      regex: "["
""",
        encoding="utf-8",
    )
    with pytest.raises(case_format.CaseError, match="regex"):
        case_format.load_cases(path)
    path.write_text(
        """\
version: 1
cases:
  - id: one
    history:
      - user: "q"
        assistant: "a"
        at: 5
    messages: ["go"]
    expect:
      contains: ["x"]
""",
        encoding="utf-8",
    )
    with pytest.raises(case_format.CaseError, match="\\.at:"):
        case_format.load_cases(path)


def test_analysis_reports_paired_intervals_and_ranking_metrics() -> None:
    interval = analysis.bootstrap_interval(
        [0.0, 0.0, 1.0, 1.0], confidence=0.95, resamples=200, seed=3
    )
    assert interval == [0.0, 1.0]
    assert analysis.bootstrap_interval([], resamples=10) is None

    binary = analysis.paired_binary(
        [True, True, False, False], [False, False, False, False]
    )
    assert binary["a_only"] == 2 and binary["b_only"] == 0
    assert binary["a_rate"] == 0.5 and binary["b_rate"] == 0.0
    assert binary["p_value"] == 0.5
    reverse = analysis.paired_binary(
        [False, False, False, False], [True, True, False, False]
    )
    assert reverse["a_rate"] == 0.0 and reverse["b_rate"] == 0.5
    assert reverse["b_only"] == 2

    paired = analysis.paired_continuous([10.0, 20.0, 30.0], [8.0, 18.0, 28.0])
    assert paired["mean_diff"] == 2.0
    assert paired["events"] == 3
    assert paired["p_value"] < 0.5
    unpaired = analysis.paired_continuous([1.0, None, 3.0], [0.0, 5.0, None])
    assert unpaired["events"] == 1
    assert unpaired["a_mean"] == 1.0 and unpaired["b_mean"] == 0.0

    assert analysis.recall_at([3, 1, 2], [1, 2], 1) == 0.0
    assert analysis.recall_at([1, 3, 2], [1, 2], 1) == 0.5
    assert analysis.recall_at([3, 1, 2], [1, 2], 3) == 1.0
    assert analysis.mrr([3, 1], [1]) == 0.5
    assert analysis.ndcg_at([1, 2], [1], 2) == 1.0
    metrics = analysis.ranking_metrics([3, 1, 2], [1, 2])
    assert metrics["recall_at"]["1"] == 0.0
    assert metrics["recall_at"]["3"] == 1.0
    assert metrics["mrr"] == 0.5


@pytest.mark.asyncio
async def test_a_case_keeps_its_history_in_hand_by_default(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    path = tmp_path / "cases.yaml"
    path.write_text(
        """\
version: 1
cases:
  - id: continue
    history:
      - user: "trump one"
        assistant: "answer one"
    messages: ["hello"]
    expect:
      contains: ["yes"]
    relevant: [1]
""",
        encoding="utf-8",
    )
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )

    async def keep_history(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        return json.dumps({"keep": _mg_row_ids(messages), "recall": {}})

    suite = case_format.load_cases(path)
    report = await lab_eval.run(
        home,
        suite,
        cases_path=path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=keep_history,
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
    )
    row = report["rows"][0]
    assert row["success"] is True
    assert row["context_recall"] == 1.0
    assert 1 in row["final_context"]
    assert row["rebuilds"] == 1
    assert report["provenance"]["cases_file"] == str(path)
    assert (
        report["provenance"]["cases_digest"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )


@pytest.mark.asyncio
async def test_a_history_exchange_carries_its_write_time(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """A case's `at` is the time its seeded messages are stored with."""
    home = _home(isolated_runtime)
    path = tmp_path / "cases.yaml"
    path.write_text(
        """\
version: 1
cases:
  - id: written-time
    history:
      - user: "trump one"
        assistant: "answer one"
        at: "2026-11-01T09:30:12+08:00"
    context: []
    messages: ["what about trump?"]
    expect:
      contains: ["yes"]
    relevant: [1]
""",
        encoding="utf-8",
    )
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )

    async def keep_history(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        return json.dumps({"keep": _mg_row_ids(messages), "recall": {}})

    suite = case_format.load_cases(path)
    assert suite[0].history[0].at == "2026-11-01T09:30:12+08:00"
    report = await lab_eval.run(
        home,
        suite,
        cases_path=path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=keep_history,
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
    )
    row = report["rows"][0]
    with paths.in_home(home):
        records, _total = MessageStore(database_path(row["agent"])).messages(
            limit=20, offset=0
        )
    history_records = [record for record in records if record.message_id <= 4]
    assert len(history_records) == 4
    assert {record.created_at for record in history_records} == {
        "2026-11-01T09:30:12+08:00"
    }


@pytest.mark.asyncio
async def test_a_multi_message_case_labels_every_trace_event(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    path = tmp_path / "cases.yaml"
    path.write_text(
        """\
version: 1
cases:
  - id: multi-message
    history:
      - user: "trump one"
        assistant: "answer one"
    context: []
    messages: ["remember trump", "what about trump?"]
    expect:
      contains: ["yes"]
    relevant: [1]
""",
        encoding="utf-8",
    )
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )

    async def keep_history(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        return json.dumps({"keep": _mg_row_ids(messages), "recall": {}})

    report = await lab_eval.run(
        home,
        path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=keep_history,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
    )
    row = report["rows"][0]
    assert row["answers"] == ["yes 1", "yes 1"]
    assert row["messages"] == 2 and row["rebuilds"] >= 2
    labels_path = Path(report["provenance"]["labels"]["message_granularity"])
    labels = load_labels(labels_path)
    events = []
    for file in Path(report["provenance"]["traces"]["message_granularity"]).rglob(
        "*.jsonl"
    ):
        events.extend(read_events(file))
    assert len(labels) == len(events) >= 2
    assert {event["id"] for event in events} == set(labels)


def test_main_refuses_a_missing_case_file(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _home(isolated_runtime)
    code = lab_eval.main(
        [
            "--home",
            str(isolated_runtime),
            "--cases",
            str(tmp_path / "missing.yaml"),
            "--no-start",
        ]
    )
    assert code == 2
    assert "no cases file" in capsys.readouterr().err


def test_main_hands_the_cases_file_and_tags_to_the_run(
    isolated_runtime: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    captured: dict[str, Any] = {}

    async def fake_run(home_dir: Path, cases: Any, **kwargs: Any) -> dict[str, Any]:
        captured["home"] = home_dir
        captured["cases"] = cases
        captured.update(kwargs)
        captured["clients"] = [
            record.agent for record in live_clients() if record.pid == os.getpid()
        ]
        return {
            "rows": [],
            "aggregates": [],
            "comparisons": [],
            "report_path": "matrix.json",
        }

    monkeypatch.setattr(lab_eval, "run", fake_run)
    code = lab_eval.main(
        [
            "--home",
            str(isolated_runtime),
            "--cases",
            str(cases_path),
            "--no-start",
            "--tag",
            "recall",
            "--policy",
            "message_granularity",
        ]
    )
    assert code == 0
    assert Path(captured["cases_path"]) == cases_path
    assert [case.id for case in captured["cases"]] == ["recall-trump", "plain"]
    assert captured["tags"] == ["recall"]
    assert captured["policies"] == ["message_granularity"]
    assert captured["clients"] == ["eval"], (
        "the eval keeps the shared daemons up while it runs"
    )
    assert [record for record in live_clients() if record.pid == os.getpid()] == [], (
        "the client record is released when the run ends"
    )


def test_main_with_another_home_sets_the_data_dir_the_servers_would_get(
    isolated_runtime: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--home` also says which home this process runs for.

    The launcher spawns every server with `--data-dir` from `paths.data_dir()`,
    which is `~/.slife` outside a checkout — a directory a machine with no
    installation has no config in.  A home named on the command line has to
    mean the same thing from any working directory, and be put back after.
    """
    other = tmp_path / "another-home"
    other.mkdir()
    (other / "slife.yaml").write_text(
        (isolated_runtime / "slife.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (other / "context.yaml").write_text(LAB_CONFIG, encoding="utf-8")
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    seen: list[str | None] = []

    async def fake_run(home_dir: Path, cases: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(os.environ.get(paths.DATA_ENV_VAR))
        return {
            "rows": [],
            "aggregates": [],
            "comparisons": [],
            "report_path": "matrix.json",
        }

    monkeypatch.setattr(lab_eval, "run", fake_run)
    code = lab_eval.main(
        [
            "--home",
            str(other),
            "--cases",
            str(cases_path),
            "--no-start",
            "--policy",
            "message_granularity",
        ]
    )
    assert code == 0
    assert seen == [str(other.resolve())]
    assert os.environ.get(paths.DATA_ENV_VAR) == str(isolated_runtime)


@pytest.mark.asyncio
async def test_the_matrix_filters_by_tag_and_refuses_bad_policy_lists(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )
    with pytest.raises(ValueError, match="no live_context policies"):
        await lab_eval.run(home, cases_path, policies=[], config=config)
    with pytest.raises(ValueError, match="repeated"):
        await lab_eval.run(
            home,
            cases_path,
            policies=["message_granularity", "message_granularity"],
            config=config,
        )
    with pytest.raises(ValueError, match="no case carries"):
        await lab_eval.run(
            home,
            cases_path,
            policies=["message_granularity"],
            tags=["absent"],
            config=config,
        )
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity"],
        tags=["recall"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
        resamples=100,
    )
    assert [row["case"] for row in report["rows"]] == ["recall-trump"]
    assert report["rows"][0]["tags"] == ["recall"]
    assert report["provenance"]["tags"] == ["recall"]


def test_pair_passes_statistics_and_pairs_cost_measures() -> None:
    def row(case: str, tokens: int, context: int) -> dict[str, Any]:
        return {
            "case": case,
            "repeat": 1,
            "status": "ok",
            "success": True,
            "usage": {"total_tokens": tokens},
            "estimated_context_tokens": context,
            "max_context_tokens": context * 2,
            "iterations": 1,
            "rebuilds": 1,
            "wall_seconds": 1.0,
            "context_recall": 1.0,
        }

    a = [row("one", 10, 100), row("two", 20, 200), row("three", 30, 300)]
    b = [row("one", 12, 110), row("two", 18, 220), row("three", 26, 330)]
    entry = lab_eval._pair({"a": a, "b": b}, confidence=0.5, resamples=50, seed=9)[0]
    assert entry["total_tokens"] == analysis.paired_continuous(
        [10.0, 20.0, 30.0],
        [12.0, 18.0, 26.0],
        confidence=0.5,
        resamples=50,
        seed=9,
    )
    assert entry["estimated_context_tokens"]["mean_diff"] == -20.0
    assert entry["max_context_tokens"]["mean_diff"] == -40.0
    assert entry["iterations"]["mean_diff"] == 0.0
    assert entry["rebuilds"]["mean_diff"] == 0.0
    assert entry["wall_seconds"]["mean_diff"] == 0.0
    assert entry["context_recall"]["mean_diff"] == 0.0


@pytest.mark.asyncio
async def test_the_matrix_runs_message_granularity_and_a_tiny_ceiling(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """Two message_granularity definitions run through the eval lane in one matrix.

    `selecting` keeps the selected policy's harness tools in `autoload`, so
    each condition reaches its own decision tools; recall, the cost estimate
    from the trace and the tiny-ceiling counterfactual are measured beside the
    recorded condition's.
    """
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    config = replace(
        _config_with_window(4000),
        context_config=load_context_config(home / "context.yaml"),
    )
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity", "message_granularity_tiny"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
        seed=7,
        resamples=100,
    )
    assert report["provenance"]["policies"]["message_granularity"]["kind"] == (
        "message_granularity"
    )
    by_case_policy = {(row["case"], row["policy"]): row for row in report["rows"]}
    mg = by_case_policy[("recall-trump", "message_granularity")]
    tiny = by_case_policy[("recall-trump", "message_granularity_tiny")]
    assert mg["status"] == "ok" and mg["success"] is True
    assert mg["context_recall"] == 1.0
    assert mg["rebuilds"] >= 1
    assert mg["estimated_context_tokens"] > 0
    assert tiny["context_recall"] == 0.0
    assert by_case_policy[("plain", "message_granularity")]["context_recall"] is None
    aggregates = {row["policy"]: row for row in report["aggregates"]}
    assert aggregates["message_granularity"]["context_recall"] == 1.0
    assert aggregates["message_granularity_tiny"]["context_recall"] == 0.0


@pytest.mark.asyncio
async def test_the_matrix_runs_model_managed_beside_message_granularity(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """The model-managed kind runs in the same matrix and pairs with the old one.

    The stateless backend never calls `_context_view` or `message_search`, so
    the model-managed condition keeps the view the case started with (no
    automatic recall: recall-trump scores 0) while `message_granularity`'s
    automatic recall brings the relevant history in (1).  Both policies
    produce rows, aggregates and a paired comparison.
    """
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity", "model_managed"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
        seed=7,
        resamples=100,
    )
    assert report["provenance"]["policies"]["model_managed"]["kind"] == "model_managed"
    assert report["provenance"]["policies"]["model_managed"]["settings"] == {
        "fit_at": 0.9,
    }
    by_case_policy = {(row["case"], row["policy"]): row for row in report["rows"]}
    managed = by_case_policy[("recall-trump", "model_managed")]
    assert managed["status"] == "ok" and managed["success"] is True
    assert managed["context_recall"] == 0.0
    assert managed["error"] == ""
    assert by_case_policy[("plain", "model_managed")]["context_recall"] is None
    aggregates = {row["policy"]: row for row in report["aggregates"]}
    assert aggregates["model_managed"]["errors"] == 0
    assert aggregates["model_managed"]["context_recall"] == 0.0
    assert aggregates["message_granularity"]["context_recall"] == 1.0
    assert [(pair["a"], pair["b"]) for pair in report["comparisons"]] == [
        ("message_granularity", "model_managed")
    ]


@pytest.mark.asyncio
async def test_the_eval_lane_writes_its_catalogue_beside_the_recordings(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """An eval hub's catalogue is its own, not the home's `agents/tools.db`.

    The condition's hub merges the `agent` source's harness tools for its own
    policy; writing that into the home's catalogue would purge the rows the
    live hub serves (`_context_select`/`_context_trim` for `model_managed`).
    """
    home = _home(isolated_runtime)
    path = tmp_path / "cases.yaml"
    path.write_text(
        """\
version: 1
cases:
  - id: plain
    messages: ["say yes"]
    expect:
      contains: ["YES"]
""",
        encoding="utf-8",
    )
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )

    async def plain(
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> str:
        return json.dumps({"keep": _mg_row_ids(messages), "recall": {}})

    report = await lab_eval.run(
        home,
        path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=plain,
        backend=AlwaysAnswer(),
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix.json",
    )
    run_dir = Path(report["provenance"]["recordings"]["message_granularity"]).parent
    assert (run_dir / "tools.db").is_file()
    assert not (home / "agents" / "tools.db").exists()


class ToolWatcher(AlwaysAnswer):
    """An `AlwaysAnswer` that keeps the tool names each request carried."""

    def __init__(self) -> None:
        super().__init__("yes 1")
        self.seen: list[list[str]] = []

    def stream(self, messages: list[Any], tools: list[Any]) -> Stream:
        self.seen.append([str(getattr(tool, "name", "")) for tool in tools])
        return super().stream(messages, tools)


@pytest.mark.asyncio
async def test_the_eval_lane_offers_only_the_allowed_tools(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """The agent's tool list is the allowlist, not the home's whole catalogue.

    The lane's hub is the home's real one.  Without the filter the model is
    sent everything the hub offers (the hub's own `tool_search`, `skill_use`,
    anything under `mcp:`); `allowed_tools` hands the agent a filtered view so
    an agent holding a file or web tool cannot answer from the machine instead
    of from the View.
    """
    home = _home(isolated_runtime)
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(CASES, encoding="utf-8")
    config = replace(
        _config_with_window(8000),
        context_config=load_context_config(home / "context.yaml"),
    )
    watcher = ToolWatcher()
    report = await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=watcher,
        hub_transports=plugin_transports(config),
        allowed_tools=lab_eval.EVAL_TOOLS,
        out=tmp_path / "matrix.json",
    )
    assert report["provenance"]["allowed_tools"] == sorted(lab_eval.EVAL_TOOLS)
    seen = {name for batch in watcher.seen for name in batch}
    assert seen, "no request reached the backend"
    assert seen <= set(lab_eval.EVAL_TOOLS)
    assert "_context_select" in seen

    full = ToolWatcher()
    await lab_eval.run(
        home,
        cases_path,
        policies=["message_granularity"],
        config=config,
        embedder=EMBEDDER,
        ask=_decide,
        screen=Screen(),
        backend=full,
        hub_transports=plugin_transports(config),
        out=tmp_path / "matrix-open.json",
    )
    unfiltered = {name for batch in full.seen for name in batch}
    assert unfiltered - set(lab_eval.EVAL_TOOLS), "the filter removed nothing"
