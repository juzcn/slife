"""`[Name:{…}]`: the marker a plugin puts on a message it delivers, and how a
screen takes one back off.

Two exist — WeChat's and an agent task's — and the point of these is that they
are *one mechanism*: `strip` takes the prefixes the caller knows about and
removes whichever one it finds, so a third channel is a line in
`slife.tui.widgets.MARKERS` and nothing here at all.

The names live in `slife.libs.plugin.vocabulary`, which is where a writer and
a reader meet without either loading the other.  Each server imports its
constant from there, and these tests pin the writer, the window and the
vocabulary together — so each constant is asserted **against its own writer**,
not against a literal here.
"""

from __future__ import annotations

import pytest

from slife.libs.harness import markers
from slife.libs.plugin import vocabulary
from slife.plugins.wechat import server as wechat
from slife.tui.widgets import MARKERS, channel_prefix

CHANNEL = vocabulary.AGENT_TASK_CHANNEL
MARKER_PREFIX = vocabulary.AGENT_TASK_MARKER

pytestmark = pytest.mark.unit


def test_wrap_builds_the_shape_the_reader_scans() -> None:
    """**The builder and the reader agree by construction.**  What `wrap` writes,
    `strip` takes back off — including a payload whose own brackets would end a
    naive marker early.
    """
    built = markers.wrap("[Test:", {"name": "parse [draft] config", "n": 1})
    assert built == '[Test:{"name": "parse [draft] config", "n": 1}]'
    assert markers.strip(f"{built} the words", "[Test:") == "the words"


def test_wrap_keeps_non_ascii_as_itself() -> None:
    """A marker is content in a conversation rather than a payload on a progress
    channel: a name that is not ASCII reads as itself in a transcript."""
    assert "你好" in markers.wrap("[Test:", {"name": "你好"})


def test_wrap_takes_a_payload_already_serialised() -> None:
    """`run_prompt_note` hands `wrap` JSON text it serialised itself — the
    envelope is what `wrap` adds."""
    payload = '{"now": "2026-12-29T00:00:00+00:00"}'
    assert markers.wrap("[RUN-PROMPT:", payload) == f"[RUN-PROMPT:{payload}]"


def test_payload_reads_the_object_a_leading_marker_carries() -> None:
    """The shape's third reading: the JSON object a leading marker carries."""
    text = '[PeerAgent:{"from": "jill", "type": "task_response", "task_id": "t"}] done'
    assert markers.payload(text) == {
        "from": "jill",
        "type": "task_response",
        "task_id": "t",
    }
    assert markers.payload('[Name:{"a": "]x"}] rest') == {"a": "]x"}
    assert markers.payload('[Name:{"name": "你好"}]') == {"name": "你好"}
    assert markers.payload('[Name:{"a": 1}] tail') == {"a": 1}
    assert markers.payload("no marker here") is None
    assert markers.payload('[Torn:{"a": 1') is None
    assert markers.payload("[Name:[1, 2]] x") is None
    assert markers.payload('["not a name"] x') is None


def test_both_markers_come_off_and_nothing_else_does() -> None:
    """One call, every prefix — which is what the window does, and what makes
    adding a channel a line in a list rather than a branch in a function."""
    wechat_text = f'{wechat.MARKER_PREFIX}{{"wechat_id": "p"}}] 你好'
    task_text = f'{MARKER_PREFIX}{{"task_id": "x"}}] three tries'
    assert markers.strip(wechat_text, *MARKERS) == "你好"
    assert markers.strip(task_text, *MARKERS) == "three tries"
    # A prefix this window does not know is left alone rather than guessed at.
    assert markers.strip("[Something:{}] hi", *MARKERS) == "[Something:{}] hi"


def test_a_prefix_without_a_closing_bracket_is_left_whole() -> None:
    """A torn row, or a hand-edited file: a display that eats the rest of a
    message is worse than one that shows a marker it could not read."""
    torn = f'{MARKER_PREFIX}{{"task_id": "x"'
    assert markers.strip(torn, *MARKERS) == torn


def test_a_payload_with_a_bracket_in_it_does_not_end_the_marker_early() -> None:
    """**The payload is JSON, and `json.dumps` does not escape `]`.**

    An agent task's name is model-chosen free text and goes into the payload
    verbatim (`slife.plugins.agent_task.server.marker`), so a task named
    `parse [draft] config` would produce a marker whose own payload bracket ends
    it and draw the raw JSON tail over the message.  Both callers are display
    paths, so the damage is a wrong line rather than lost data — exactly the
    kind nobody reports.
    """
    from slife.plugins.agent_task import server as agent_task

    task = agent_task.AgentTask(
        agent="jack",
        name="parse [draft] config",
        description="",
        started_at="2026-08-10T14:03:00+08:00",
    )
    text = f"{agent_task.marker(task)} the answer"

    assert markers.strip(text, *MARKERS) == "the answer"


def test_a_torn_marker_does_not_eat_the_start_of_the_message() -> None:
    """**A bracket in the body is not the marker's end.**

    Treating the first `]` after the prefix as the end would break the promise
    above — a torn row is shown whole, because a display that eats the rest of a
    message is worse than one that shows a marker it could not read: for a
    marker whose JSON is truncated that bracket is inside the person's own
    words.
    """
    torn = f'{MARKER_PREFIX}{{"task_id": "x"'
    body = f"{torn}] the person's words"

    assert markers.strip(body, *MARKERS) == body


def test_a_marker_a_message_only_mentions_is_left_alone() -> None:
    """A marker is a prefix by construction, and only that — so text *about* one
    is somebody's words rather than something to unwrap."""
    inside = f"we discussed {MARKER_PREFIX}{{}} and moved on"
    assert markers.strip(inside, *MARKERS) == inside


def test_the_window_takes_off_exactly_what_the_plugins_write() -> None:
    """The pair held together across the seam: what a plugin writes is what the
    screen removes, character for character — the same property
    `tests/plugins/wechat/test_wechat.py` asserts for its own marker.  The two
    ends meet in `libs.plugin.vocabulary`, so the writers are checked against
    the same constants the window reads."""
    from slife.plugins.agent_task import server as agent_task

    assert agent_task.CHANNEL == CHANNEL
    assert agent_task.MARKER_PREFIX == MARKER_PREFIX
    assert wechat.CONFIG_KEY == vocabulary.WECHAT_CHANNEL
    assert wechat.MARKER_PREFIX == vocabulary.WECHAT_MARKER
    assert wechat.MARKER_PREFIX in MARKERS
    assert MARKER_PREFIX in MARKERS


def test_an_agent_tasks_answer_wears_the_task_it_came_from() -> None:
    """The bubble is built from the channel and nothing else, so the task's name
    has to *be* in the channel — and the bubble is deliberately not the key
    spelled again: `agent-task:research` is an address, and what a person is
    being told is who answered."""
    assert channel_prefix(f"{CHANNEL}:research") == "AsyncTask(research)> "
    # A key with no name is shown as it is, like any other channel this window
    # does not have a spelling for.
    assert channel_prefix(CHANNEL) == f"{CHANNEL}> "


def test_a_background_calls_result_wears_the_tool_that_produced_it() -> None:
    """The other half of the pair above, and built the same way: several calls of
    one conversation can be in the background at once (`slife.libs.harness.async_tasks`), so
    the tool's name is what the channel has to carry."""
    from slife.libs.harness.async_tasks import CHANNEL as ASYNC_TOOL_CHANNEL
    from slife.libs.harness.async_tasks import channel_for

    assert channel_for("pdf_to_md") == f"{ASYNC_TOOL_CHANNEL}:pdf_to_md"
    assert channel_prefix(channel_for("pdf_to_md")) == "AsyncTool(pdf_to_md)> "


def test_one_of_the_agents_own_subagents_is_drawn_as_a_subagent() -> None:
    """`Subagent(name)> ` — the word the window and the envelope both use.

    A bubble is read by the agent that made the subagent, so the relationship is
    what a person needs; and the envelope beside the same message says
    `[Subagent:` because it names the network the message came over, which is the
    same word for the same reason (`slife.plugins.a2a.server.describe_tool` is
    the other half of this pair).
    """
    from slife.libs.host.config import LOCAL

    assert channel_prefix(f"{LOCAL.channel}:researcher") == "Subagent(researcher)> "
    assert channel_prefix(LOCAL.channel) == f"{LOCAL.channel}> "


def test_the_agent_speaking_in_a_subagents_conversation_is_drawn_as_an_agent() -> None:
    """`Agent(name)> ` — the local network's other speaker.

    A subagent's conversation is entered by its maker and by a sibling, and the
    channel carries the sender's kind so the two can be told apart: `agent:` for
    the maker, `subagent:` for a sibling (`slife.libs.host.config.LOCAL_AGENT`).
    The envelope on the same message opens with the matching word, and the
    window has to know both to take either back off.
    """
    from slife.libs.host.config import LOCAL_AGENT

    assert channel_prefix(f"{LOCAL_AGENT.channel}:jack") == "Agent(jack)> "
    assert channel_prefix(LOCAL_AGENT.channel) == f"{LOCAL_AGENT.channel}> "
    assert markers.strip('[Agent:{"from": "jack"}] hello', *MARKERS) == "hello"
    assert LOCAL_AGENT.marker in MARKERS


def test_a_group_message_names_its_sender_and_its_group() -> None:
    """**The group word and the sender, because a group message is either.**

    A group's channel is `<group_channel>:<group>:<sender>` and the marker is
    stripped before drawing, so the channel is the only place the window can
    recover who in the group spoke.  The sender is `@`-named inside the word
    the *network* owns: a maker and its subagents both read `SubagentGroup`.
    """
    from slife.libs.host.config import LOCAL, REMOTE

    assert (
        channel_prefix("peer_agent_group:builders:alice")
        == "PeerAgentGroup(alice@builders)> "
    )
    assert (
        channel_prefix("subagent_group:builders:jack")
        == "SubagentGroup(jack@builders)> "
    )
    # The group name is validated to exclude `:`; a sender may contain one and
    # keeps everything after the group's colon.
    assert (
        channel_prefix("peer_agent_group:builders:a:b")
        == "PeerAgentGroup(a:b@builders)> "
    )
    assert REMOTE.group_marker in MARKERS
    assert LOCAL.group_marker in MARKERS
    assert (
        markers.strip(
            '[PeerAgentGroup:{"from": "alice", "group": "builders", '
            '"owner": "alice", "type": "group_message"}] hi',
            *MARKERS,
        )
        == "hi"
    )
    assert (
        markers.strip(
            '[SubagentGroup:{"from": "jack", "group": "builders", '
            '"owner": "jack", "type": "group_message"}] hi',
            *MARKERS,
        )
        == "hi"
    )


def test_the_two_channels_a_window_already_knew_are_unchanged() -> None:
    """The window's own messages are the person's, and WeChat keeps its
    `Wechat> ` spelling — one less thing to relearn."""
    assert channel_prefix("") == "You> "
    assert channel_prefix("tui") == "You> "
    assert channel_prefix("wechat") == "Wechat> "
