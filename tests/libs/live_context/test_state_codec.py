"""The kind's live-state codec: the persisted keep-list of message ids.

**The store is policy-transparent** — it keeps one opaque JSON value in
`context.message_ids` (§8.1).  The single shipped kind encodes its state as
`{"kept": [<message row id>, ...]}` (no envelope), decodes exactly that shape
plus `None` (no context recorded yet), and refuses everything else: the old
an envelope, a dual-kind state or a stringly id is not read as anything.
"""

from __future__ import annotations

import pytest

from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
)
from slife.libs.live_context.kinds.message_granularity.runtime import MGState
from slife.libs.live_context.registry import kind_runtime

pytestmark = pytest.mark.unit


def mg():
    return kind_runtime(MESSAGE_GRANULARITY)


def test_the_payload_is_the_kept_message_ids() -> None:
    runtime = mg()
    state = runtime.fresh_state()
    runtime.on_run_saved(state, [4, 5, 6])
    assert runtime.encode_state(state) == {"kept": [4, 5, 6]}
    assert runtime.decode_state(runtime.encode_state(state)) == MGState(
        kept=[4, 5, 6]
    )
    assert runtime.decode_state({"kept": [4, 6]}) == MGState(kept=[4, 6])
    assert runtime.decode_state(None) == MGState()
    # Duplicates collapse to their first position.
    assert runtime.decode_state({"kept": [4, 4, 5]}) == MGState(kept=[4, 5])
    # Saving the same message twice keeps it once.
    runtime.on_run_saved(state, [6, 7])
    assert state.kept == [4, 5, 6, 7]


def test_the_initial_state_normalises_message_ids() -> None:
    """The eval lane's starting state follows the same id rule as a stored list."""
    runtime = mg()
    assert runtime.initial_state([3, 1, 3]).kept == [3, 1]
    assert runtime.state_messages(runtime.initial_state([3, 1])) == [3, 1]


@pytest.mark.parametrize(
    "damaged",
    [
        {"kept": "[1]"},
        {"kept": ["1"]},
        {"kept": ["cur.0"]},
        {"kept": ["nope"]},
        {"kept": [True]},
        {"kept": [-1]},
        {"kept": [1.5]},
        {"kept": None},
        {"kept": [1], "extra": 1},
        {"kind": "message_granularity"},
        {"kind": "message_granularity", "state": {"kept": []}},
        {"kind": "dual_granularity", "state": {"turn_ids": [1]}},
        {"turn_ids": [1]},
        [1, 2],
        ["1"],
        "not a state",
    ],
)
def test_a_damaged_state_is_refused_rather_than_coerced(damaged) -> None:
    """A parsed value is not yet a list of message ids; coercions would invent rows.

    `bool` is an `int` (`true` would become message 1), a numeric string is not
    what the payload's writer wrote, a negative or fractional number names no
    row, and an envelope or a legacy list is another format.
    """
    with pytest.raises(ValueError, match="kept|state"):
        mg().decode_state(damaged)
