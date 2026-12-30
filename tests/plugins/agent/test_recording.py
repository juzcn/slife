"""The run recorder's save point: the annotation a `message_summarize` call captured.

The tool writes nothing for an in-flight annotation; the recorder applies the
captured values when the run is saved.  Those values follow the tool's own
argument rule — `None`/omitted keeps, `""` clears — so a later call in one run
can remove what an earlier call in it set.  The annotation lands on the run's answer row.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from slife.libs.plugin.vocabulary import MESSAGE_SUMMARIZE
from slife.plugins.agent.recording import message_annotation

pytestmark = pytest.mark.unit


def _call(arguments: dict[str, Any], name: str = MESSAGE_SUMMARIZE) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }


def test_a_prefixed_tool_ending_in_the_name_is_not_the_annotation_tool() -> None:
    """`server__message_summarize` is somebody else's tool, not this one's call."""
    assert message_annotation(
        [_call({"summary": "not ours"}, name=f"server__{MESSAGE_SUMMARIZE}")]
    ) == (None, None)


def test_a_captured_empty_field_clears_what_an_earlier_call_set() -> None:
    assert message_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"summary": "", "tags": "b"}),
        ]
    ) == (None, "b")


def test_a_captured_call_keeps_the_field_it_did_not_name() -> None:
    assert message_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"tags": "b"}),
        ]
    ) == ("the first summary", "b")
    assert message_annotation(
        [
            _call({"summary": "the first summary", "tags": "a"}),
            _call({"summary": "the second summary"}),
        ]
    ) == ("the second summary", "a")
