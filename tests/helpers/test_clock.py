"""The clock's one display cut of a recorded time."""

from __future__ import annotations

from slife.helpers.clock import shown


def test_shown_cuts_a_recorded_moment_to_the_minute() -> None:
    assert shown("2026-12-30T20:06:21+08:00") == "2026-12-30T20:06+08:00"


def test_shown_leaves_empty_and_unreadable_values_as_they_stand() -> None:
    assert shown("") == ""
    assert shown("not a time") == "not a time"
