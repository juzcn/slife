"""The replay lane: trace events -> counterfactual policies -> metrics."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from slife.lab import replay
from slife.lab.cases import Exchange
from slife.lab.trace import read_events, write_event
from slife.libs.host.context_config import load_context_config
from slife.libs.input import shipped_input_policy
from slife.libs.store.db import MessageStore
from tests.fakes import StubEmbedder

pytestmark = pytest.mark.unit

EMBEDDER = StubEmbedder()

#: The message_granularity definition's settings, as a recorded event holds them.
RECORDED_SETTINGS: dict[str, Any] = {
    "ceiling": 0.8,
    "recall_page_limit": 80,
    "min_similarity": 0.52,
    "rerank_min_score": 0.3,
    "decision_output": 1024,
    "exclude_channels": ["async-tool", "agent-task"],
    "exclude_types": ["task_response", "cancel_task", "broadcast"],
}

#: The surface settings a recorded event holds beside the policy's.
RECORDED_SURFACE_SETTINGS: dict[str, Any] = {"keyword_weight": 1.0}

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
      message_granularity_low_floor:
        kind: message_granularity
        ceiling: 0.8
        rerank_min_score: 0.0
      message_granularity_different_recall:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 40
      message_granularity_tiny:
        kind: message_granularity
        ceiling: 0.0001
trace:
  enabled: true
  path: runtime/context-trace
eval:
  policies: [message_granularity]
  ceiling_sweep: []
  out: runtime/eval-report.json
"""


def _home(home: Path) -> Path:
    (home / "context.yaml").write_text(LAB_CONFIG, encoding="utf-8")
    return home


async def _seed(
    tmp_path: Path, exchanges: list[tuple[str, str]]
) -> tuple[Path, list[list[int]]]:
    """Save history exchanges as one row per message; answer the ids per exchange."""
    path = tmp_path / "messages.db"
    store = MessageStore(path)
    groups: list[list[int]] = []
    for index, (question, answer) in enumerate(exchanges, start=1):
        ids = await store.save_messages(
            embedder=EMBEDDER,
            messages=Exchange(user=question, assistant=answer).rows(
                index, shipped_input_policy()
            ),
        )
        groups.append([int(message_id) for message_id in ids])
    return path, groups


async def _seed_rows(
    tmp_path: Path, messages: list[dict[str, Any]]
) -> tuple[Path, list[int]]:
    path = tmp_path / "messages.db"
    store = MessageStore(path)
    ids = await store.save_messages(embedder=EMBEDDER, messages=messages)
    return path, [int(message_id) for message_id in ids]


def _funnel(
    order: list[int],
    *,
    ranked: list[list[Any]] | None = None,
    reranked: list[list[Any]] | None = None,
    status: str = "asked",
) -> dict[str, Any]:
    ranked = ranked if ranked is not None else [[mid, 0.9] for mid in order]
    reranked = reranked if reranked is not None else [[mid, 0.9] for mid in order]
    return {
        "status": status,
        "question": True,
        "ask": "",
        "embedder": "stub:one",
        "rerank_model": "",
        "ranked": ranked,
        "gated": [pair[0] for pair in ranked],
        "reranked": reranked,
        "order": list(order),
        "kept": list(order),
    }


def _event(
    database: Path,
    *,
    keep: Sequence[int] = (),
    final: Sequence[int] = (),
    recall: dict[str, Any] | None = None,
    funnel: dict[str, Any] | None = None,
    recall_kept: Sequence[int] = (),
    screen_pages: int = 0,
    screen_offered: Sequence[Any] = (),
    screen_kept: Sequence[Any] = (),
    prompt_window: int = 4000,
    head_tokens: int = 0,
    carried_tokens: int = 0,
    tokens: int = 0,
    changed: bool = True,
    event_id: str = "evt-1",
) -> dict[str, Any]:
    """One message_granularity trace event v2, in the shape the runtime writes."""
    return {
        "v": 2,
        "id": event_id,
        "at": "2026-01-01T00:00:00+00:00",
        "agent": "jack",
        "subagent": "",
        "database": str(database),
        "prompt_window": prompt_window,
        "policy": "message_granularity",
        "policy_kind": "message_granularity",
        "settings": dict(RECORDED_SETTINGS),
        "surface_settings": dict(RECORDED_SURFACE_SETTINGS),
        "head_tokens": head_tokens,
        "carried_tokens": carried_tokens,
        "base_cost": head_tokens + carried_tokens,
        "keep": list(keep),
        "recall": recall,
        "recall_funnel": funnel,
        "recall_status": (funnel or {}).get("status", ""),
        "recall_kept": list(recall_kept),
        "screen_pages": screen_pages,
        "screen_offered": list(screen_offered),
        "screen_kept": list(screen_kept),
        "final": list(final),
        "trimmed": [],
        "tokens": tokens,
        "changed": changed,
    }


def _write_events(home: Path, *events: dict[str, Any]) -> None:
    root = home / "runtime" / "context-trace"
    for event in events:
        write_event(root, "jack", "", event)


@pytest.mark.asyncio
async def test_replaying_the_recorded_policy_reproduces_the_selection(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    every = [*groups[0], *groups[1]]
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=every,
        screen_kept=every,
        final=every,
    )
    store = MessageStore(database)
    loaded = load_context_config(home / "context.yaml")
    recorded = replay.replay_event(
        event, store, loaded.messages_named("message_granularity")
    )
    assert recorded.target == every and recorded.matches_recorded
    event["tokens"] = recorded.rendered_tokens
    _write_events(home, event)
    out = tmp_path / "report.json"
    report = replay.run(home, out=out)

    assert report["events"] == 1
    assert report["decisions"]["keep_listed"] == 1
    assert report["decisions"]["recall_asked"] == 1
    assert report["decisions"]["recall_found"] == 1
    assert report["decisions"]["screen_ran"] == 1
    assert report["decisions"]["changed"] == 1
    assert report["decisions"]["recall_status_asked"] == 1

    assert len(report["policies"]) == 1
    row = report["policies"][0]
    assert row["policy"] == "message_granularity"
    assert row["ceiling"] == "policy"
    assert row["replayed"] == 1 and row["unreplayable"] == 0
    assert row["matches_recorded"] == 1
    assert row["matches_recorded_rate"] == 1.0
    assert row["overflow"] == 0
    assert row["messages"]["max"] == len(every)
    assert row["over_budget_messages"] == 0
    assert row["tokens"]["max"] == event["tokens"]

    corpus = next(iter(report["corpus"].values()))
    assert corpus["messages"] == len(every)
    assert corpus["message_tokens"]["max"] > 0
    assert corpus["messages_over_window_count"] == 0
    shares = [part["share"] for part in corpus["composition"].values()]
    assert abs(sum(shares) - 1.0) < 0.01

    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["events"] == 1
    assert written["policies"] == report["policies"]


def test_replay_with_no_trace_directory_reports_no_events(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """A home that never enabled tracing has no trace directory to open.

    Replay on a fresh home with no recorded events is the empty report — not
    an attempt to open the missing directory as a trace file.
    """
    home = _home(isolated_runtime)
    out = tmp_path / "report.json"
    report = replay.run(home, out=out)
    assert report["events"] == 0
    assert report["trace_files"] == []
    assert report["policies"][0]["replayed"] == 0
    assert json.loads(out.read_text(encoding="utf-8"))["events"] == 0


def test_an_explicit_missing_trace_is_refused(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(isolated_runtime)
    missing = tmp_path / "missing.jsonl"
    code = replay.main(
        [
            "--home",
            str(home),
            "--trace",
            str(missing),
            "--out",
            str(tmp_path / "r.json"),
        ]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "no trace" in err and str(missing) in err


def test_a_bad_ceiling_is_a_clean_cli_refusal(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(isolated_runtime)
    for ceiling in ("0", "2"):
        code = replay.main(
            [
                "--home",
                str(home),
                "--ceiling",
                ceiling,
                "--out",
                str(tmp_path / "r.json"),
            ]
        )
        assert code == 2
        err = capsys.readouterr().err
        assert "ceiling" in err and "window fraction" in err


@pytest.mark.asyncio
async def test_a_budget_below_the_kept_cost_trims_the_selection(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """A ceiling leaving a non-positive budget drops every saved message.

    The recorded final is the empty list, so the tiny-ceiling replay of the
    same pool reproduces it and reports what the budget trim removed.
    """
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1")])
    event = _event(
        database,
        keep=groups[0],
        final=[],
        prompt_window=1000,
        head_tokens=10,
        carried_tokens=10,
    )
    _write_events(home, event)
    report = replay.run(
        home, policies=["message_granularity_tiny"], out=tmp_path / "report.json"
    )
    row = report["policies"][0]
    assert row["replayed"] == 1
    assert row["over_budget_messages"] == len(groups[0])
    assert row["over_budget_events"] == 1
    assert row["messages"]["max"] == 0
    assert row["recalled"]["n"] == 1 and row["recalled"]["max"] == 0
    assert row["matches_recorded"] == 1


@pytest.mark.asyncio
async def test_a_damaged_message_body_is_reported_not_replayed(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """A row whose body cannot be read fails the replay, as it fails the rebuild.

    Reading it as an empty message would silently drop it from the rendered
    estimate while still counting the event as a match.
    """
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=groups[1],
        screen_kept=groups[1],
        final=groups[1],
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE message SET message = ? WHERE rowid = 2", ('"not messages"',)
        )
    _write_events(home, event)
    report = replay.run(home, out=tmp_path / "report.json")
    row = report["policies"][0]
    assert row["replayed"] == 0
    assert row["unreplayable"] == 1
    assert any("unreadable" in failure for failure in row["failures"])


@pytest.mark.asyncio
async def test_two_named_definitions_are_compared_by_name(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    every = [*groups[0], *groups[1]]
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=every,
        screen_kept=every,
        final=every,
    )
    _write_events(home, event)
    report = replay.run(
        home,
        policies=["message_granularity", "message_granularity_tiny"],
        out=tmp_path / "report.json",
    )
    assert [row["policy"] for row in report["policies"]] == [
        "message_granularity",
        "message_granularity_tiny",
    ]
    assert report["policies"][0]["matches_recorded"] == 1
    assert report["policies"][1]["matches_recorded"] == 0
    assert report["policies"][1]["messages"]["max"] == 0
    assert report["policies"][1]["over_budget_messages"] == len(every)


@pytest.mark.asyncio
async def test_a_replay_with_no_selected_policy_is_refused(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    with pytest.raises(ValueError, match="no live_context policies selected"):
        replay.run(home, policies=[], out=tmp_path / "report.json")


def test_an_undefined_policy_name_is_a_clean_cli_refusal(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(isolated_runtime)
    code = replay.main(
        ["--home", str(home), "--policy", "nope", "--out", str(tmp_path / "r.json")]
    )
    assert code == 2
    assert "not a defined policy" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_ceiling_sweep_replays_the_same_pool_under_each_ceiling(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    every = [*groups[0], *groups[1]]
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=every,
        screen_kept=every,
        final=every,
    )
    _write_events(home, event)
    report = replay.run(home, ceilings=[0.0001, 0.8], out=tmp_path / "report.json")
    low, high = report["policies"]
    assert low["ceiling"] == 0.0001
    assert low["matches_recorded"] == 0
    assert low["over_budget_messages"] == len(every)
    assert low["messages"]["max"] == 0
    assert high["ceiling"] == 0.8
    assert high["matches_recorded"] == 1
    assert high["over_budget_messages"] == 0


@pytest.mark.asyncio
async def test_a_missing_message_store_is_reported_not_hidden(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1")])
    event = _event(database, keep=groups[0], final=groups[0])
    event["database"] = str(tmp_path / "no-such-store.db")
    orphan = tmp_path / "orphan.jsonl"
    orphan.write_text(json.dumps(event) + "\n", encoding="utf-8")
    report = replay.run(home, trace=orphan, out=tmp_path / "report.json")
    row = report["policies"][0]
    assert row["events"] == 1
    assert row["replayed"] == 0
    assert row["unreplayable"] == 1
    assert row["failures"] == ["the message store is missing"]


def test_a_damaged_trace_line_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not JSON"):
        read_events(path)


@pytest.mark.asyncio
async def test_the_corpus_composition_separates_thinking_from_text(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, _ids = await _seed_rows(
        tmp_path,
        [
            {"role": "user", "content": "trump one"},
            {"role": "assistant", "content": "1", "thinking": "trump " * 40},
        ],
    )
    event = _event(database, keep=[], final=[], prompt_window=1000)
    _write_events(home, event)
    report = replay.run(home, out=tmp_path / "report.json")
    corpus = next(iter(report["corpus"].values()))
    assert corpus["messages"] == 2
    assert corpus["message_tokens"]["max"] > 0
    assert corpus["messages_over_window_count"] == 0
    composition = corpus["composition"]
    assert composition["thinking"]["tokens"] > composition["assistant"]["tokens"]
    assert composition["user"]["tokens"] > 0


@pytest.mark.asyncio
async def test_the_cli_writes_the_report(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1")])
    event = _event(database, keep=groups[0], final=groups[0])
    _write_events(home, event)
    out = tmp_path / "cli-report.json"
    code = replay.main(
        [
            "--home",
            str(home),
            "--policy",
            "message_granularity",
            "--ceiling",
            "0.8",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    assert out.is_file()
    printed = capsys.readouterr().out
    assert "events=1" in printed
    assert "policy=message_granularity ceiling=0.8" in printed
    assert "report:" in printed


FLOOR_CONFIG = """\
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
      low_floor:
        kind: message_granularity
        ceiling: 0.8
        rerank_min_score: 0.0
      different_recall:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 40
trace:
  enabled: true
  path: runtime/context-trace
eval:
  policies: [message_granularity]
  ceiling_sweep: []
  out: runtime/eval-report.json
"""


def _floor_event(database: Path) -> dict[str, Any]:
    funnel = {
        "status": "asked",
        "ranked": [[1, 0.9], [2, 0.95], [3, 0.9]],
        "gated": [1, 2, 3],
        "reranked": [[1, 0.2], [2, 0.9], [3, 0.1]],
        "order": [2],
        "kept": [2],
    }
    return _event(
        database,
        keep=[],
        recall={"query": "trump important"},
        funnel=funnel,
        recall_kept=[2],
        screen_pages=1,
        screen_offered=[2],
        screen_kept=[2],
        final=[2],
    )


async def _floor_store(tmp_path: Path) -> tuple[Path, list[int]]:
    return await _seed_rows(
        tmp_path,
        [
            {"role": "user", "content": "trump one"},
            {"role": "user", "content": "trump important two"},
            {"role": "user", "content": "trump three"},
        ],
    )


@pytest.mark.asyncio
async def test_replay_reapplies_the_recorded_score_floors(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """A counterfactual floor selects from the recorded funnel, not its result.

    The live rebuild kept only the reranked message above `0.3`; replaying the
    same funnel with `rerank_min_score: 0.0` brings the below-floor candidates
    back, while the recorded definition still reproduces the live selection.
    """
    home = isolated_runtime
    (home / "context.yaml").write_text(FLOOR_CONFIG, encoding="utf-8")
    database, _ids = await _floor_store(tmp_path)
    event = _floor_event(database)
    _write_events(home, event)
    store = MessageStore(database)
    loaded = load_context_config(home / "context.yaml")

    recorded = replay.replay_event(
        event,
        store,
        loaded.messages_named("message_granularity"),
        keyword_weight=loaded.messages_keyword_weight(),
    )
    loosened = replay.replay_event(event, store, loaded.messages_named("low_floor"))
    assert recorded.target == [2] and recorded.matches_recorded
    assert loosened.target == [1, 2, 3]
    assert not loosened.matches_recorded
    reweighted = replay.replay_event(
        event,
        store,
        loaded.messages_named("message_granularity"),
        keyword_weight=0.5,
    )
    assert reweighted.matches_recorded
    assert reweighted.inherited == ("keyword_weight", "recall_page_limit")
    assert reweighted.mismatches == ("keyword_weight",)

    report = replay.run(
        home,
        policies=["message_granularity", "low_floor", "different_recall"],
        out=tmp_path / "report.json",
    )
    rows = {row["policy"]: row for row in report["policies"]}
    assert rows["message_granularity"]["matches_recorded"] == 1
    assert rows["message_granularity"]["inherited_differences"] == []
    assert rows["message_granularity"]["inherited_settings"] == [
        "keyword_weight",
        "recall_page_limit",
    ]
    assert rows["low_floor"]["matches_recorded"] == 0
    assert rows["different_recall"]["matches_recorded"] == 1
    assert rows["different_recall"]["inherited_differences"] == ["recall_page_limit"]
    assert rows["message_granularity"]["replayed_settings"] == [
        "ceiling",
        "min_similarity",
        "rerank_min_score",
    ]


@pytest.mark.asyncio
async def test_labels_score_the_funnel_and_each_policy(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = isolated_runtime
    (home / "context.yaml").write_text(FLOOR_CONFIG, encoding="utf-8")
    database, _ids = await _floor_store(tmp_path)
    event = _floor_event(database)
    _write_events(home, event)
    labels = tmp_path / "labels.jsonl"
    labels.write_text(
        json.dumps({"event": event["id"], "relevant": [2]})
        + "\n"
        + json.dumps({"event": "not-an-event", "relevant": [1]})
        + "\n",
        encoding="utf-8",
    )
    report = replay.run(
        home,
        policies=["message_granularity", "low_floor"],
        labels=labels,
        out=tmp_path / "report.json",
    )
    recall = report["recall"]
    assert recall["labels"] == 2
    assert recall["matched"] == 1
    assert recall["unmatched"] == ["not-an-event"]
    selected = recall["stages"]["selected"]
    assert selected["events"] == 1
    assert selected["recall_at"]["1"] == 1.0
    assert selected["mrr"] == 1.0
    assert recall["selection"]["pre_screen_recall"] == 1.0
    assert recall["selection"]["final_recall"] == 1.0
    assert recall["selection"]["final_precision"] == 1.0

    rows = {row["policy"]: row for row in report["policies"]}
    assert rows["message_granularity"]["labeled_events"] == 1
    assert rows["message_granularity"]["context_recall"] == 1.0
    assert rows["message_granularity"]["context_precision"] == 1.0
    assert rows["message_granularity"]["hit_rate"] == 1.0
    assert rows["low_floor"]["context_recall"] == 1.0
    assert rows["low_floor"]["context_precision"] == 0.3333
    assert "context_recall" in rows["message_granularity"]["intervals"]
    comparison = report["comparisons"][0]
    assert comparison["context_recall"]["events"] == 1
    assert comparison["context_recall"]["mean_diff"] == 0.0


def test_trace_files_walk_nested_eval_directories(tmp_path: Path) -> None:
    """A trace root may hold one directory per policy condition, each with files."""
    from slife.lab.trace import trace_files

    root = tmp_path / "eval-trace"
    first = root / "1-message_granularity" / "jack.jsonl"
    second = root / "2-message_granularity_tiny" / "jill.jsonl"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_text("{}\n", encoding="utf-8")
    second.write_text("{}\n", encoding="utf-8")

    assert trace_files(root) == [first, second]


@pytest.mark.asyncio
async def test_a_labels_file_and_csv_exports_are_validated_and_written(
    isolated_runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    every = [*groups[0], *groups[1]]
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=every,
        screen_kept=every,
        final=every,
    )
    _write_events(home, event)
    labels = tmp_path / "labels.jsonl"
    labels.write_text(
        json.dumps({"event": event["id"], "relevant": [2]}) + "\n",
        encoding="utf-8",
    )
    csv_out = tmp_path / "summary.csv"
    outcomes = tmp_path / "outcomes.csv"
    code = replay.main(
        [
            "--home",
            str(home),
            "--policy",
            "message_granularity",
            "--policy",
            "message_granularity_tiny",
            "--labels",
            str(labels),
            "--csv",
            str(csv_out),
            "--outcomes",
            str(outcomes),
            "--seed",
            "3",
            "--resamples",
            "100",
            "--out",
            str(tmp_path / "report.json"),
        ]
    )
    assert code == 0
    assert "recall labels=1/1" in capsys.readouterr().out
    header = csv_out.read_text(encoding="utf-8").splitlines()
    assert len(header) == 3
    assert header[0].startswith("policy,kind,ceiling,events,replayed")
    assert "context_recall" in header[0]
    outcome_lines = outcomes.read_text(encoding="utf-8").splitlines()
    assert len(outcome_lines) == 3
    assert outcome_lines[0].startswith("policy,ceiling,event_index,event_id")
    written = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert written["report_path"] == str(tmp_path / "report.json")
    assert written["exports"] == {
        "csv": str(csv_out),
        "outcomes": str(outcomes),
    }

    bad = tmp_path / "bad-labels.jsonl"
    bad.write_text('{"event": "x", "relevant": []}\n', encoding="utf-8")
    code = replay.main(
        [
            "--home",
            str(home),
            "--labels",
            str(bad),
            "--out",
            str(tmp_path / "bad.json"),
        ]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "relevant" in err


@pytest.mark.asyncio
async def test_the_report_records_provenance_intervals_and_comparisons(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    home = _home(isolated_runtime)
    database, groups = await _seed(tmp_path, [("trump one", "1"), ("trump two", "2")])
    every = [*groups[0], *groups[1]]
    event = _event(
        database,
        keep=groups[0],
        recall={"query": "trump"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=every,
        screen_kept=every,
        final=every,
    )
    _write_events(home, event)
    report = replay.run(
        home,
        ceilings=[0.0001, 0.8],
        out=tmp_path / "report.json",
        seed=5,
        resamples=50,
    )
    assert report["version"] == 3
    provenance = report["provenance"]
    assert provenance["slife_version"]
    assert provenance["trace_version"] == 2
    assert (
        provenance["policies"]["message_granularity"]["kind"] == "message_granularity"
    )
    assert provenance["policies"]["message_granularity"]["settings"]["ceiling"] == 0.8
    assert (
        provenance["surfaces"]["messages.live_context"]["surface_settings"][
            "compact_at"
        ]
        == 0.9
    )
    assert (
        provenance["surfaces"]["messages.live_context"]["surface_settings"][
            "keyword_weight"
        ]
        == 1.0
    )
    assert len(next(iter(provenance["trace_digests"].values()))) == 64
    assert report["statistics"] == {
        "confidence": 0.95,
        "resamples": 50,
        "seed": 5,
    }
    low, high = report["policies"]
    assert "overflow_rate" in low["intervals"]
    assert low["intervals"]["overflow_rate"] == [0.0, 0.0]
    assert len(report["comparisons"]) == 1
    comparison = report["comparisons"][0]
    assert comparison["events"] == 1
    assert comparison["tokens"]["mean_diff"] < 0
    assert comparison["overflow"]["events"] == 1
    assert comparison["overflow"]["p_value"] == 1.0


@pytest.mark.asyncio
async def test_replaying_message_granularity_reproduces_and_sweeps_ceilings(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """The message kind's recorded rebuild is replayable, ceiling included.

    The recorded policy reproduces the recorded final selection and token
    estimate; a tiny ceiling leaves nothing historical and `matches_recorded`
    says so.  The event carries the fields the replay needs (head/tail tokens,
    base cost, budget, the recall funnel and the screen's offer/keep).
    """
    home = isolated_runtime
    _home(home)
    database, groups = await _seed(
        tmp_path,
        [("trump one", "1"), ("trump important two", "2"), ("trump three", "3")],
    )
    event = _event(
        database,
        keep=[],
        recall={"query": "trump important"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=groups[1],
        screen_kept=groups[1],
        final=groups[1],
        head_tokens=10,
    )
    assert event["policy_kind"] == "message_granularity"
    assert event["recall_funnel"]["order"] == groups[1]
    assert event["final"] == groups[1]
    store = MessageStore(database)
    loaded = load_context_config(home / "context.yaml")

    recorded = replay.replay_event(
        event, store, loaded.messages_named("message_granularity")
    )
    assert recorded.target == groups[1] and recorded.matches_recorded
    event["tokens"] = recorded.rendered_tokens
    assert recorded.rendered_tokens == event["tokens"]
    tiny = replay.replay_event(
        event, store, loaded.messages_named("message_granularity_tiny")
    )
    assert tiny.target == []
    assert not tiny.matches_recorded
    assert tiny.budget < 0 <= recorded.budget


@pytest.mark.asyncio
async def test_message_granularity_replay_reapplies_floors_and_labels(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """The replay re-gates the recorded funnel and scores labels against messages.

    A zero rerank floor selects the message the recorded floor excluded; a
    changed `recall_page_limit` is inherited and flagged.  Labels name message
    ids, the same unit the trace's ids and the replay's target use.  The rows
    are plain messages, not harness pairs, so a recalled row has no exchange
    partner to join it.
    """
    home = isolated_runtime
    _home(home)
    database, ids = await _seed_rows(
        tmp_path,
        [
            {"role": "user", "content": "trump one"},
            {"role": "assistant", "content": "1"},
            {"role": "user", "content": "trump important two"},
            {"role": "assistant", "content": "2"},
        ],
    )
    hit, other = ids[2], ids[3]
    funnel = {
        "status": "asked",
        "ranked": [[hit, 0.95], [other, 0.9]],
        "gated": [hit, other],
        "reranked": [[hit, 0.9], [other, 0.2]],
        "order": [hit],
        "kept": [hit],
    }
    event = _event(
        database,
        keep=[],
        recall={"query": "trump important"},
        funnel=funnel,
        recall_kept=[hit],
        screen_pages=1,
        screen_offered=[hit],
        screen_kept=[hit],
        final=[hit],
    )
    _write_events(home, event)
    labels = tmp_path / "labels.jsonl"
    labels.write_text(
        json.dumps({"event": event["id"], "relevant": [hit]}) + "\n",
        encoding="utf-8",
    )
    report = replay.run(
        home,
        policies=[
            "message_granularity",
            "message_granularity_low_floor",
            "message_granularity_different_recall",
        ],
        labels=labels,
        out=tmp_path / "report.json",
    )
    decisions = report["decisions"]
    assert decisions["recall_asked"] == 1
    assert decisions["recall_status_asked"] == 1
    assert decisions["recall_found"] == 1
    assert decisions["screen_ran"] == 1
    rows = {row["policy"]: row for row in report["policies"]}
    assert rows["message_granularity"]["matches_recorded"] == 1
    assert rows["message_granularity"]["inherited_differences"] == []
    assert rows["message_granularity_low_floor"]["matches_recorded"] == 0
    assert rows["message_granularity_different_recall"]["matches_recorded"] == 1
    assert rows["message_granularity_different_recall"]["inherited_differences"] == [
        "recall_page_limit"
    ]
    assert rows["message_granularity"]["replayed_settings"] == [
        "ceiling",
        "min_similarity",
        "rerank_min_score",
    ]
    recall = report["recall"]
    assert recall["matched"] == 1
    assert recall["stages"]["selected"]["recall_at"]["1"] == 1.0
    assert recall["selection"]["final_recall"] == 1.0
    assert rows["message_granularity"]["context_recall"] == 1.0
    assert rows["message_granularity"]["context_precision"] == 1.0
    assert rows["message_granularity_low_floor"]["context_precision"] == 0.5
    comparison = next(
        item
        for item in report["comparisons"]
        if item["a"]["policy"] == "message_granularity"
        and item["b"]["policy"] == "message_granularity_low_floor"
    )
    assert comparison["events"] == 1
    assert comparison["tokens"]["mean_diff"] < 0


@pytest.mark.asyncio
async def test_an_event_recorded_by_another_kind_is_refused(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """An event is replayed only by its own kind; another kind is unreplayable."""
    home = isolated_runtime
    _home(home)
    database, groups = await _seed(tmp_path, [("trump one", "1")])
    event = _event(database, keep=groups[0], final=groups[0])
    event["policy_kind"] = "other_kind"
    _write_events(home, event)
    report = replay.run(
        home,
        policies=["message_granularity"],
        out=tmp_path / "report.json",
    )
    row = report["policies"][0]
    assert row["replayed"] == 0 and row["unreplayable"] == 1
    assert "message_granularity" in row["failures"][0]


@pytest.mark.asyncio
async def test_message_granularity_replay_applies_the_recorded_screen_drops(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """The screen's drops are a recorded input the replay keeps.

    The screen drops the answer pair of the recalled exchange; the recorded
    final and the replay both have the input pair only, and the token estimate
    matches the trace.
    """
    home = isolated_runtime
    _home(home)
    database, groups = await _seed(
        tmp_path, [("trump one", "1"), ("trump important two", "2")]
    )
    event = _event(
        database,
        keep=[],
        recall={"query": "trump important"},
        funnel=_funnel(groups[1]),
        recall_kept=groups[1],
        screen_pages=1,
        screen_offered=groups[1],
        screen_kept=groups[1][:2],
        final=groups[1][:2],
    )
    assert event["final"] == [5, 6]
    store = MessageStore(database)
    loaded = load_context_config(home / "context.yaml")
    recorded = replay.replay_event(
        event, store, loaded.messages_named("message_granularity")
    )
    event["tokens"] = recorded.rendered_tokens
    assert recorded.target == [5, 6] and recorded.matches_recorded
    assert recorded.rendered_tokens == event["tokens"]


@pytest.mark.asyncio
async def test_a_recalled_half_exchange_brings_its_partner_into_the_replay(
    isolated_runtime: Path, tmp_path: Path
) -> None:
    """**A recalled message may be half a tool exchange.**

    The live rebuild adds the exchange's partners before closure
    (`store.exchange_partners`); the replay has to derive the same partners
    from the replayed recall order, or closure cannot keep the exchange whole
    and the recorded final looks unmatched.
    """
    home = isolated_runtime
    _home(home)
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "echo", "arguments": "{}"},
    }
    database, ids = await _seed_rows(
        tmp_path,
        [
            {"role": "user", "content": "an earlier question"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c1", "content": "the result"},
        ],
    )
    _, result_id = ids[1], ids[2]
    event = _event(
        database,
        keep=[],
        recall={"query": "result"},
        funnel=_funnel([result_id]),
        recall_kept=[result_id],
        screen_pages=1,
        screen_offered=[ids[1], result_id],
        screen_kept=[ids[1], result_id],
        final=[ids[1], result_id],
    )
    recorded = replay.replay_event(
        event,
        MessageStore(database),
        load_context_config(home / "context.yaml").messages_named(
            "message_granularity"
        ),
    )
    assert recorded.target == [ids[1], result_id]
    assert recorded.matches_recorded
    assert sorted(recorded.kept) == [ids[1], result_id], (
        "the partner joined the recalled set as it does live"
    )


def test_a_screen_that_leaves_the_running_rows_out_is_not_reduced() -> None:
    """The offered/kept sets carry the running run's `cur.N` rows.

    The screen only chooses among saved messages: a model that keeps every
    saved message and leaves the `cur.*` rows out of its keep-list reduced
    nothing.
    """
    event = {
        "keep": ["1"],
        "screen_pages": 1,
        "screen_offered": ["1", "cur.0", "cur.1"],
        "screen_kept": ["1"],
    }
    assert replay.decision_summary([event]).get("screen_reduced", 0) == 0
    reduced = replay.decision_summary([{**event, "screen_kept": []}])
    assert reduced["screen_reduced"] == 1
