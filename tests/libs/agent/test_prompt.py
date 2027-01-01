"""The guide is a shipped template rendered for the selected policies.

`guide.j2` — the model's guide to its own tools — lives in the packaged
templates, not in the home: its harness-tool list follows the selected `input`
and `messages.live_context` policies' `model_visible_tools()`, and under
`basic` it carries the input protocol `user.j2` states for `as_tool_pairs`.
These tests hold that boundary: the system prompt carries the rendered guide,
an instruction template has no guide to ask for, and the guide names only the
harness tools the conversation actually has.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from slife.libs.agent.prompt import (
    opening_messages,
    render_guide,
    render_instruction,
    render_system_prompt,
    render_task_user,
    render_user_prompt,
)
from slife.libs.host.config import (
    CliToolSettings,
    ConfigError,
    OrganizationSettings,
    PostSettings,
    ProfileSettings,
    SkillSettings,
    ToolServerSettings,
    default_config,
)
from slife.libs.host.subagents import SubagentSpec
from slife.libs.input.kinds.basic import BASIC
from slife.libs.live_context.kinds.model_managed import MODEL_MANAGED
from slife.libs.live_context.kinds.static_window import STATIC_WINDOW
from tests.fakes import with_input

pytestmark = pytest.mark.unit

#: A stable line of `guide.j2`, used to place the guide in a stacked prompt.
GUIDE_LINE = "Tool schemas are in the catalogue."


def _with_messages(config, policy):
    """*config* selecting *policy* on the `messages.live_context` surface."""
    surface = config.context_config.surfaces["messages.live_context"]
    context = replace(
        config.context_config,
        surfaces={
            **config.context_config.surfaces,
            "messages.live_context": replace(
                surface,
                selected=policy.name,
                policies={**surface.policies, policy.name: policy},
            ),
        },
    )
    return replace(config, context_config=context)


def test_the_system_prompt_carries_the_guide_rendered_for_the_policies(
    isolated_runtime: Path,
) -> None:
    """The shipped prompt carries the guide, rendered from `guide.j2`."""
    prompt = render_system_prompt(None, live=default_config(), agent_name="jack")

    assert GUIDE_LINE in prompt
    assert prompt.count(GUIDE_LINE) == 1
    for tool in (
        "_check_new_input",
        "_check_new_answer",
        "_context_select",
        "_context_trim",
    ):
        assert tool in prompt, tool


def test_the_guide_lists_only_the_selected_policies_harness_tools() -> None:
    """**The harness-tool paragraph follows the selected policies.**

    Under `basic` neither input tool exists, so the guide names neither; each
    `messages.live_context` kind names its own pair (and `static_window` none).
    """
    basic = with_input(default_config(), BASIC)
    basic_guide = render_guide(basic)
    assert "_check_new_input" not in basic_guide
    assert "_check_new_answer" not in basic_guide
    assert "_context_select" in basic_guide and "_context_trim" in basic_guide

    managed = render_guide(_with_messages(basic, MODEL_MANAGED))
    assert "_check_new_input" not in managed
    assert "_context_view" in managed and "_context_fit" in managed
    assert "_context_select" not in managed

    fixed = render_guide(_with_messages(basic, STATIC_WINDOW))
    assert "Harness tools" not in fixed
    assert "_context_" not in fixed
    assert "_check_new_" not in fixed


def test_a_basic_conversation_learns_its_input_protocol_from_the_guide() -> None:
    """`user.j2` is absent under `basic`, so the guide carries the protocol."""
    guide = render_guide(with_input(default_config(), BASIC))

    assert "Your input arrives" in guide
    assert "`user` message" in guide
    assert "[RUN-PROMPT:{…}]" in guide
    assert "`assistant` message" in guide
    assert "_check_new_input" not in guide


def test_the_as_tool_pairs_guide_keeps_the_protocol_in_user_j2() -> None:
    """Under `as_tool_pairs` the opening `user.j2` message states the protocol."""
    guide = render_guide(default_config())

    assert "Your input arrives" not in guide


def test_an_instruction_template_needs_no_home(tmp_path: Path) -> None:
    """`render_instruction` is one run's text and touches no home document."""
    template = tmp_path / "instruction.j2"
    template.write_text("one run's text", encoding="utf-8")

    assert render_instruction(template) == "one run's text"


def test_an_instruction_template_that_asks_for_the_guide_is_refused(
    tmp_path: Path,
) -> None:
    """The two entry points are not interchangeable.

    A template rendered through `render_instruction` that asks for `guide` is
    a system prompt rendered the wrong way; an empty string would drop the
    section it asked for without a word, so the value raises instead.
    """
    template = tmp_path / "instruction.j2"
    template.write_text("{{ guide }}", encoding="utf-8")

    with pytest.raises(ConfigError, match="render_system_prompt"):
        render_instruction(template)


def test_a_post_charter_is_rendered_into_the_system_prompt(
    isolated_runtime: Path,
) -> None:
    post = PostSettings(
        description="the finance post",
        principal="ceo",
        approvals={"default": "human", "expense": "machine"},
    )

    prompt = render_system_prompt(
        None, live=default_config(), agent_name="jack", post=post
    )

    assert "the finance post" in prompt
    assert 'Your principal is "ceo"' in prompt
    assert "expense=machine" in prompt
    assert "default=human" in prompt


def test_without_a_post_the_prompt_has_no_charter(isolated_runtime: Path) -> None:
    """The classic profile's prompt is the one every existing agent reads."""
    prompt = render_system_prompt(None, live=default_config(), agent_name="jack")

    assert "Your principal" not in prompt
    assert "Approval rules" not in prompt


def _org_config(agent: str, description: str):
    """A home whose agent took the post `release` in profile `acme`."""
    from slife.libs.host.runtime import AgentClaim, write_claim

    write_claim(AgentClaim.now(agent, post="release", post_profile="acme"))
    return replace(
        default_config(),
        organization=OrganizationSettings(
            profiles={
                "acme": ProfileSettings(
                    posts={"release": PostSettings(description=description)}
                )
            },
        ),
    )


def test_an_agents_opening_prompt_carries_its_post(isolated_runtime: Path) -> None:
    live = _org_config("jack", "the release post")

    messages = opening_messages("jack", "", live, SubagentSpec())

    assert messages
    assert "the release post" in messages[0].content


def test_the_prompt_carries_the_organizations_staffing(isolated_runtime: Path) -> None:
    """**The staffing snapshot is a prompt fact, not a tool call.**

    A leader has to know whether every post has somebody on duty before it can
    distribute work; the sentence names the holders and what is still waiting.
    """
    from slife.libs.host import organization_doc

    live = _org_config("jack", "the release post")
    organization_doc.write_roster(
        "localhost",
        1883,
        "default",
        "default",
        "acme",
        {
            "release": {"agent": "jack", "status": "online"},
            "open": {"agent": "", "status": "unfilled"},
        },
    )

    messages = opening_messages("jack", "", live, SubagentSpec())

    assert messages
    prompt = messages[0].content
    assert "The organization's posts:" in prompt
    assert "jack (online)" in prompt
    assert "unfilled" in prompt
    assert "Waiting for: open" in prompt


def test_a_subagent_never_reads_a_post(isolated_runtime: Path) -> None:
    """**A subagent keeps today's prompt**, even when a post has its name.

    The post is a top-level agent's charter; a subagent's prompt is the shipped
    `subagent.j2`, and the name collision must not leak the charter into it.
    """
    live = _org_config("researcher", "A POST FOR THE SUBAGENT")

    messages = opening_messages(
        "jack", "researcher", live, SubagentSpec(role="research")
    )

    assert messages
    assert "A POST FOR THE SUBAGENT" not in messages[0].content
    assert "research" in messages[0].content


def test_opening_messages_lead_with_the_system_prompt_and_the_fixed_user_message(
    isolated_runtime: Path,
) -> None:
    """The opening user message is the fixed protocol text from `user.j2`."""
    live = default_config()

    messages = opening_messages("jack", "", live, SubagentSpec())

    assert [m.role for m in messages] == ["system", "user"]
    user = str(messages[1].content or "")
    assert "_check_new_input" in user
    assert "_check_new_answer" in user
    assert "[RUN-PROMPT:" in user
    assert "current time" in user
    assert "Your input arrives" in user


def test_the_opening_user_message_has_a_task_variant() -> None:
    """`user.j2` is the loop protocol; a task reads the one-run variant."""
    user = render_user_prompt()
    task = render_user_prompt(task=True)

    for text in (user, task):
        assert "_check_new_input" in text and "_check_new_answer" in text
        assert "[RUN-PROMPT:" in text and "current time" in text
    assert "continuous conversation" in user and "message is waiting" in user
    assert "continuous conversation" not in task
    assert "one task run" in task and "final reply is the task result" in task
    assert "message is waiting" not in task
    for phrase in ("a task, a reply, or a note", "from the user"):
        assert phrase not in user and phrase not in task, phrase


def test_the_guide_lists_this_homes_configured_sources(
    isolated_runtime: Path,
) -> None:
    """**The guide's sources section follows the home**, not a fixed list:
    enabled config entries and installed skills that are not switched off."""
    for name, description in (("demo", "a demo skill"), ("hidden", "off")):
        folder = isolated_runtime / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
            encoding="utf-8",
        )
    live = replace(
        default_config(),
        mcp={
            "serper": ToolServerSettings(name="serper"),
            "off": ToolServerSettings(name="off", enabled=False),
        },
        rest_apis={"github": ToolServerSettings(name="github", kind="rest")},
        cli={"rg": CliToolSettings(name="rg", command="rg")},
        skills={"hidden": SkillSettings(enabled=False)},
    )

    guide = render_guide(live)

    assert "- **MCP** (`{server}__{tool}`): serper.\n" in guide
    assert "- **REST API** (`{server}__{operation}`): github.\n" in guide
    assert "- **CLI** (`cli:<name>`): rg.\n" in guide
    assert "- **Skills** (`skill:<name>`): demo.\n" in guide
    assert "hidden" not in guide


def test_the_agent_system_prompt_stacks_system_agent_and_the_guide(
    isolated_runtime: Path,
) -> None:
    live = default_config()

    messages = opening_messages("jack", "", live, SubagentSpec())
    system = str(messages[0].content or "")

    assert system.startswith("You are jack, a terminal agent. Be concise.")
    assert "▸ Subagent" not in system and "▸ Agent task" not in system
    assert system.index("You are jack,") < system.index(GUIDE_LINE)


def test_the_subagent_system_prompt_stacks_the_subagent_part_after_the_guide(
    isolated_runtime: Path,
) -> None:
    live = default_config()

    messages = opening_messages(
        "jack", "researcher", live, SubagentSpec(role="research")
    )

    assert [m.role for m in messages] == ["system", "user"]
    system = str(messages[0].content or "")
    base = system.index("You are researcher. Be concise.")
    guide = system.index(GUIDE_LINE)
    part = system.index("▸ Subagent")
    assert base < guide < part
    assert "a terminal agent" not in system
    assert "one of jack's subagents — your role is research" in system
    assert "Nobody is watching this conversation" in system
    assert "subagent_task_response" in system
    # The subagent reads the same fixed user message as every conversation.
    assert messages[1].content == render_user_prompt()


def test_an_agent_task_appends_the_task_part_to_the_makers_prompt(
    isolated_runtime: Path,
) -> None:
    from slife.libs.host.runtime import AgentClaim, write_claim

    write_claim(AgentClaim.now("jack"))
    live = default_config()

    messages = opening_messages("jack", "", live, SubagentSpec(), kind="agent_task")
    agent_task = str(messages[0].content or "")
    assert messages[1].content == render_user_prompt(task=True)
    assert "▸ Agent task" in agent_task and "▸ Subagent" not in agent_task
    assert agent_task.index(GUIDE_LINE) < agent_task.index("▸ Agent task")
    assert "do not use `_async`" in agent_task
    assert "The task description is your input" in agent_task
    assert "Nobody is waiting and nobody can answer a question." in agent_task
    assert "`_approve` is not a question" in agent_task
    assert "Answer with the result itself" in agent_task

    subagent_task = str(
        opening_messages(
            "jack", "researcher", live, SubagentSpec(role="research"), kind="agent_task"
        )[0].content
    )
    assert subagent_task.index(GUIDE_LINE) < subagent_task.index("▸ Subagent")
    assert subagent_task.index("▸ Subagent") < subagent_task.index("▸ Agent task")
    # Being last, the task part explicitly overrides the maker prompt's reply
    # routing.
    assert "Ignore the reply-routing instructions above" in subagent_task
    assert "any reply tool in this task" in subagent_task
    assert "Nobody is waiting" not in subagent_task


def test_a_headless_agents_task_keeps_the_agents_prompt_and_appends_the_task(
    isolated_runtime: Path,
) -> None:
    from slife.libs.host.runtime import AgentClaim, write_claim

    write_claim(AgentClaim.now("jack", headless=True))
    live = default_config()

    system = str(
        opening_messages("jack", "", live, SubagentSpec(), kind="agent_task")[0].content
    )

    assert "Nobody is watching this conversation" in system
    assert system.rindex(
        "Answer with the tool that reaches whoever asked"
    ) < system.rindex("▸ Agent task")
    assert "Ignore the reply-routing instructions above" in system
    assert "Nobody is waiting" not in system


def test_the_task_part_is_an_identity_section_not_the_task_input() -> None:
    """`agent_task.j2` is appended to the system prompt; the input is
    `agent_task_user.j2`."""
    task = render_instruction("agent_task.j2")

    assert task.lstrip().startswith("▸ Agent task")
    assert "one background task as yourself" in task
    assert "Ignore the reply-routing instructions above" in task
    assert "Answer with the result itself" in task
    assert "do not use `_async`" in task
    for protocol in ("_check_new_input", "_check_new_answer", "RUN-PROMPT"):
        assert protocol not in task, protocol


def test_the_task_user_message_carries_the_name_and_the_description() -> None:
    """`agent_task_user.j2` is the task's one input: its name and its
    description; the rules are the system prompt's `agent_task.j2` section."""
    message = render_task_user("research", "DESC")

    assert message.startswith("▸ Agent task: research")
    assert "DESC" in message
    for rule in ("do not use `_async`", "Nobody is waiting", "The task description"):
        assert rule not in message, rule
