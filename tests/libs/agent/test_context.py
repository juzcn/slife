"""The conversation text shared by every context policy: markers, notes and formatters.

`slife.libs.agent.context` renders the run's prompt lead (`[RUN-PROMPT:…]`), the
harness's run-ending notes (`[RUN-FAILED:…]`, `[RUN-INTERRUPTED:…]`), the one
context-usage formatter and report, and the content lead helpers.  The decision
schemas and templates live in the policy package and are tested beside it.
"""

from __future__ import annotations

import json

import pytest

from slife.libs.agent.context import (
    RUN_FAILED_PREFIX,
    RUN_INTERRUPTED_PREFIX,
    RUN_PROMPT_PREFIX,
    context_usage,
    context_usage_report,
    failure_text,
    normalise_ids,
    normalise_mids,
    run_failed_error,
    run_failed_note,
    run_interrupted_note,
    run_interrupted_reason,
    run_prompt_lead,
    run_prompt_note,
    with_lead,
    with_note,
    without_lead,
)

pytestmark = pytest.mark.unit


def test_id_lists_collapse_duplicates_to_their_first_position() -> None:
    assert normalise_ids([3, 1, 3, "2", 1]) == [3, 1, 2]
    assert normalise_mids(["7", "cur.1", "7", 2]) == ["7", "cur.1", "2"]


def test_context_usage_formats_with_and_without_a_window() -> None:
    text, percent = context_usage(600, 8192)
    assert text == "600 (7.3%)"
    assert percent == pytest.approx(600 / 8192 * 100)
    assert context_usage(600, 0) == ("600", 0.0)
    assert context_usage(0, 0) == ("", 0.0)


def test_the_usage_report_is_the_last_measurement_and_the_threshold() -> None:
    """**A measurement, not an estimate.**  The tool answers with the provider's
    own figure for the last completed call — the one the automatic pass compares
    — and names the threshold it will be judged by."""
    text = context_usage_report(600, 8192, compact_at=0.9)

    assert text == (
        "Last model call: token usage 600 (7.3%). The harness compacts "
        "automatically at 90%."
    )


def test_the_usage_report_names_no_figure_or_threshold_it_was_not_given() -> None:
    """A provider that reported nothing and a window nobody declared are
    silence, not a zero and not a made-up deadline."""
    assert context_usage_report(0, 8192, compact_at=0.9) == (
        "The last model call reported no token usage. The harness compacts "
        "automatically at 90%."
    )
    assert "compacts automatically" not in context_usage_report(600, 8192, compact_at=0)
    assert context_usage_report(600, 0, compact_at=0) == (
        "Last model call: token usage 600."
    )


def test_the_run_prompt_lead_carries_now_and_an_optional_plan() -> None:
    bare = run_prompt_lead()
    assert bare.startswith(RUN_PROMPT_PREFIX) and bare.endswith("]")
    payload = json.loads(bare[len(RUN_PROMPT_PREFIX) : -1])
    assert "now" in payload and "plan" not in payload
    with_plan = run_prompt_lead([{"text": "step", "status": "active"}])
    assert json.loads(with_plan[len(RUN_PROMPT_PREFIX) : -1])["plan"] == [
        {"text": "step", "status": "active"}
    ]
    assert run_prompt_note({"now": "t0"}) == '[RUN-PROMPT:{"now": "t0"}]'


def test_a_run_interrupted_note_round_trips_and_refuses_another_marker() -> None:
    """The harness's closing notes read back as their own reason only."""
    cancelled = run_interrupted_note("cancelled")
    assert cancelled.startswith(RUN_INTERRUPTED_PREFIX)
    assert run_interrupted_reason(cancelled) == "cancelled"
    assert run_failed_error(cancelled) is None
    stopped = run_interrupted_note("broken", by="harness")
    assert run_interrupted_reason(stopped) == "broken"
    assert '{"by": "harness", "reason": "broken"}' in stopped
    failed = run_failed_note("RuntimeError: boom")
    assert failed.startswith(RUN_FAILED_PREFIX)
    assert run_failed_error(failed) == "RuntimeError: boom"
    assert run_interrupted_reason(failed) is None
    assert run_interrupted_reason("not a marker") is None
    assert run_interrupted_reason(None) is None


def test_failure_text_names_the_type_and_the_message() -> None:
    assert failure_text(RuntimeError("boom")) == "RuntimeError: boom"


def test_lead_helpers_round_trip_and_keep_the_rest_of_the_content() -> None:
    lead = run_prompt_lead()
    assert with_lead("hello", lead) == f"{lead} hello"
    assert without_lead(with_lead("  hello", lead), lead) == "  hello"
    parts = [{"type": "image_url", "image_url": {"url": "data:,"}}]
    led = with_lead(parts, lead)
    assert led[0] == {"type": "text", "text": lead}
    assert without_lead(led, lead) == parts
    assert with_lead("", lead) == lead
    assert without_lead("untouched", lead) == "untouched"
    assert with_note("hello", "[RUN:{}]") == "hello [RUN:{}]"
    assert with_note(parts, "[note]") == [*parts, {"type": "text", "text": "[note]"}]
    assert with_note("", "only") == "only"
