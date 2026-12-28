"""The turn recorder's save point: the annotation a `turn_summarize` call captured.

The tool writes nothing for an in-flight annotation; the recorder applies the
captured values when the turn is saved.  Those values follow the tool's own
argument rule — `None`/omitted keeps, `""` clears — so a later call in one turn
can remove what an earlier call in it set.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from slife2.libs.plugin.vocabulary import TURN_SUMMARIZE
from slife2.plugins.agent.recording import turn_annotation

pytestmark = pytest.mark.unit


def _call(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "function": {
                    "name": TURN_SUMMARIZE,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }


def test_a_captured_empty_field_clears_what_an_earlier_call_set() -> None:
    assert turn_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"summary": "", "tags": "b"}),
        ]
    ) == (None, "b")


def test_a_captured_call_keeps_the_field_it_did_not_name() -> None:
    assert turn_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"tags": "b"}),
        ]
    ) == ("the first summary", "b")
    assert turn_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"summary": "the second summary"}),
        ]
    ) == ("the second summary", "a")
