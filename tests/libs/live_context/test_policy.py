"""The live-context policy seam: the one shipped kind and the registry."""

from __future__ import annotations

import pytest

from slife.libs.agent.messages import Message
from slife.libs.agent.tokens import estimate_message_tokens
from slife.libs.live_context import (
    build_messages_policy,
    messages_policy_kinds,
)
from slife.libs.live_context.kinds.message_granularity import (
    MESSAGE_GRANULARITY,
    MessageGranularityPolicy,
    MessageGranularitySettings,
)

pytestmark = pytest.mark.unit


def test_the_message_granularity_policy_is_the_shipped_arithmetic() -> None:
    """The one kind: a message keep-list over the conversation's messages."""
    policy = MessageGranularityPolicy()
    assert policy.name == "message_granularity"
    assert policy.kind == "message_granularity"
    assert policy.settings.ceiling == 0.8
    assert not hasattr(policy.settings, "compact_at"), "compact_at is the surface's"
    message = {"role": "user", "content": "hello"}
    assert policy.message_cost(message) == estimate_message_tokens(message)


def test_the_policy_owns_the_message_id_scheme() -> None:
    """**The live ids are the policy's, not a caller's convention.**

    A saved message keeps its row id as `mid`; the running run's messages are
    `cur.{index}` from its opening (`opening`); a fixed head message before the
    opening carries no id."""
    policy = MESSAGE_GRANULARITY
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="protocol"),
        Message(role="user", content="old", mid="7"),
        Message(role="user", content="now"),
        Message(role="tool", content="ok", tool_call_id="c1"),
    ]
    opening = 3
    assert policy.live_id(messages, 1, opening) == ""
    assert policy.live_id(messages, 2, opening) == "7"
    assert policy.live_id(messages, 3, opening) == "cur.0"
    assert policy.live_id(messages, 4, opening) == "cur.1"


def test_a_definition_carries_a_name_kind_and_settings() -> None:
    tight = build_messages_policy(
        "message_granularity_tight",
        "message_granularity",
        MessageGranularitySettings(ceiling=0.6),
    )
    assert tight.name == "message_granularity_tight"
    assert tight.kind == "message_granularity"
    assert tight.settings.ceiling == 0.6
    assert isinstance(tight, MessageGranularityPolicy)


def test_the_registry_names_and_builds_kinds() -> None:
    assert messages_policy_kinds() == (
        "message_granularity",
        "model_managed",
        "static_window",
    )
    assert isinstance(
        build_messages_policy("p", "message_granularity", MessageGranularitySettings()),
        MessageGranularityPolicy,
    )


def test_a_removed_kind_is_unknown() -> None:
    with pytest.raises(
        ValueError,
        match="messages.live_context: unknown policy kind 'dual_granularity'.*known kinds",
    ):
        build_messages_policy("p", "dual_granularity", MessageGranularitySettings())


def test_an_unknown_kind_names_the_known_ones() -> None:
    with pytest.raises(
        ValueError,
        match="messages.live_context: unknown policy kind 'nope'.*known kinds",
    ):
        build_messages_policy("p", "nope", MessageGranularitySettings())
