"""Rendering the text this system puts in front of a model.

The shipped prompt templates live in `slife/libs/agent/templates/`.  **The
system prompt and the fixed opening user message are the complete loop
instructions for every run mode**, stacked from parts:

* `system.j2` — the base and assembler of every system prompt: the identity
  line, then `agent.j2` (an agent's own post, staffing and unattended reply
  routing) for an agent's conversation, then the guide (`guide.j2`), then
  `subagent.j2` (whose subagent, its role, the unattended reply tools) for a
  subagent's conversation, then `agent_task.j2` (a background task's one-run
  rules) when the run is an agent task — appended to the agent's or subagent's
  prompt;
* `guide.j2` — the model's guide to its tools, rendered for the conversation's
  selected `input` and `messages.live_context` policies and the home's
  configured sources: the harness tools it names are the ones those policies
  own, the sources are the MCP servers, REST APIs, CLI entries and installed
  skills the home's config enables, and under `basic` it carries the input and
  answer protocol that `user.j2` states for `as_tool_pairs`;
* `user.j2` — the fixed opening user message: the loop protocol — input via
  `_check_new_input`, the recorded final reply via `_check_new_answer`, the
  per-run `[RUN-PROMPT:{…}]` lead (its `now` is the current time) and the
  failure notes.  A task run reads its variant: one run whose input is the
  task description and whose final reply is the task result.
* `agent_task_user.j2` — the agent task's input message: the task's name and
  description, rendered as the one message the task run receives through
  `_check_new_input`.

So the agent loop's system prompt is `system.j2` + `agent.j2` + guide, the
subagent loop's is `system.j2` + guide + `subagent.j2`, and the agent task
loop's is the agent's or subagent's system prompt + `agent_task.j2`.

A `messages.live_context` kind's decision instructions are its own templates
beside its package
(`slife.libs.live_context.kinds.message_granularity/templates/`).  They are all
prompts with holes in them, so they are all templates here rather than one
template and one f-string.

**The two entry points are the difference between the prompt and an
instruction.**  `render_system_prompt` renders the guide (`guide.j2`) for the
conversation's policies and configured sources and puts it into the context as
`guide`, so `system.j2` carries it between the agent part and the
subagent/task parts.
`render_instruction` is for the instruction templates, which are one run's text
and the same in every home; it has no policy context, and a template it renders
may not ask for the guide.

The prompt is a Jinja2 template so the parts of it that depend on *who is
asking* can be written as such: a prompt is text with holes in it, and a
template is the thing that says where the holes are.

**It is rendered when a conversation starts, not once at startup.**  The agent
name is a property of the conversation — `send_message(agent, ...)` names it —
because the server is shared, so two instances on one server are two names asking
the same process.  Rendering once would make the first caller's name everybody's.
Rendering it per *run* would be the same mistake one size smaller: a
conversation's agent cannot change, so there would be nothing to re-render for.
The guide is rendered at that same moment from the policies the conversation
starts under.

Jinja2 caches compiled templates, so rendering per run costs a dict lookup and
a format operation, not a parse.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, TemplateError, select_autoescape

from slife.libs.agent.messages import Message
from slife.libs.host import organization_doc
from slife.libs.host.config import Config, ConfigError, post_for
from slife.libs.host.runtime import read_claim
from slife.libs.host.subagents import SubagentSpec

logger = logging.getLogger(__name__)

#: Where the templates this distribution ships live.
TEMPLATE_DIR = Path(__file__).parent / "templates"

#: The system prompt template: the base and assembler of every system prompt.
DEFAULT_TEMPLATE = "system.j2"

#: The model's guide to its tools, rendered for the selected policies — its
#: harness-tool paragraph follows `model_visible_tools()` and its input
#: protocol follows the selected `input` policy.
GUIDE_TEMPLATE = "guide.j2"

#: The fixed opening user message: the conversation's head after the system
#: prompt, and the loop protocol half of the complete instructions.  The
#: `as_tool_pairs` input policy opens with it for every run mode: input arrives
#: as the result of `_check_new_input`, the run's final reply is recorded as the
#: result of `_check_new_answer`, the per-run `[RUN-PROMPT:{…}]` lead carries
#: the current time and plan, and a run that cannot finish records a failure
#: note.  It is re-rendered at restore so a template edit reaches an existing
#: conversation.
USER_TEMPLATE = "user.j2"

#: The agent task's user message: the task's name and description, rendered as
#: the one input its run receives.  It is the task's own user turn — `user.j2`
#: is the fixed opening message an `as_tool_pairs` conversation has, while this
#: is what the task was asked to do; the rules that make the run a task are the
#: system prompt's `agent_task.j2` section.
AGENT_TASK_USER_TEMPLATE = "agent_task_user.j2"


class _NoGuide:
    """What `render_instruction` puts where the guide would be: a mistake if printed.

    An instruction template has no policy context, and one that asks for
    `guide` anyway is a system prompt rendered through the wrong entry point.
    An empty string would be a prompt silently missing the section it asked for
    — the hidden degrade this codebase refuses — so the value raises when Jinja
    prints it, which is the same `ConfigError` a broken guide template gives.
    """

    def __str__(self) -> str:
        raise ConfigError(
            "guide is in a system prompt's context only; render this template "
            "with render_system_prompt"
        )


def _environment(search: Path) -> Environment:
    """A loader for one directory.

    Autoescaping is off.  These templates render into a model's context, not
    into HTML, and escaping would put `&amp;` in front of a model that has no
    idea what that means.  The `select_autoescape` call is kept for the
    extension check it would do if a template ever *were* HTML — it is a no-op
    here and says so out loud rather than leaving the default to be guessed.
    """
    return Environment(
        loader=FileSystemLoader(str(search)),
        autoescape=select_autoescape(enabled_extensions=()),
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )


#: One environment per directory, built on demand and kept: constructing an
#: `Environment` is the expensive part, and rendering happens every run.
_ENVIRONMENTS: dict[Path, Environment] = {}


def _renderer(directory: Path) -> Environment:
    environment = _ENVIRONMENTS.get(directory)
    if environment is None:
        environment = _environment(directory)
        _ENVIRONMENTS[directory] = environment
    return environment


def render_instruction(template: str | Path, **context: object) -> str:
    """Render an instruction template: one run's text, from the package.

    The callers are the recall instruction (`slife.libs.agent.context`) and
    the agent-task opening (`slife.plugins.agent_task.server`).  A bare name is
    looked up among the shipped templates; a path is looked up beside itself.

    **Nothing from the home is in its context**, and `guide` is a value
    that raises if asked for (`_NoGuide`): these templates say what to do with
    one run, which is the same in every home, and the guide belongs to the
    system prompt rather than to a second kind of prompt.

    Raises:
        ConfigError: If the template is missing or does not render.
    """
    return _render(template, {"guide": _NoGuide(), **context})


def _configured_sources(live: Config) -> dict[str, list[str]]:
    """The sources *live*'s home configures, for the guide's sources section.

    **Read from the conversation's home, not hard-coded**: the enabled MCP
    servers, REST APIs and CLI entries of its config, and the skills installed
    in its skills folder whose `skills:` entry is not switched off.  A missing
    or unreadable skills folder is no skills, the same as an empty one.
    """
    from slife.libs.host.paths import home
    from slife.plugins.skills import playbooks

    skills: list[str] = []
    try:
        installed = playbooks.scan(home() / "skills")
    except OSError:
        installed = []
    for skill in installed:
        entry = playbooks.entry_for(skill, live.skills)
        if entry is not None and not entry.enabled:
            continue
        skills.append(skill.name)
    return {
        "mcp_sources": [name for name, one in live.mcp.items() if one.enabled],
        "rest_sources": [name for name, one in live.rest_apis.items() if one.enabled],
        "cli_sources": [name for name, one in live.cli.items() if one.enabled],
        "skill_sources": skills,
    }


def render_guide(live: Config) -> str:
    """The model's guide to its tools, from `guide.j2` for *live*'s home.

    **The template sees the selected policies and the home's configured
    sources, not the rest of the home.**  *harness_tools* is the `input`
    policy's and the `messages.live_context` policy's `model_visible_tools()`
    — the `_`-prefixed tools the model's list carries for them — and
    *input_policy* / *messages_policy* are their names, so the guide names only
    the harness tools this conversation has and states the input protocol the
    selected input policy uses.  The configured-source lists come from
    `_configured_sources(live)`, so the guide names the sources this home
    actually enables rather than a fixed list.

    Raises:
        ConfigError: If `guide.j2` cannot be read or rendered.
    """
    input_policy = live.input_policy
    messages_policy = live.messages_policy
    return _render(
        GUIDE_TEMPLATE,
        {
            "input_policy": input_policy.name,
            "messages_policy": messages_policy.name,
            "harness_tools": [
                *input_policy.model_visible_tools(),
                *messages_policy.model_visible_tools(),
            ],
            **_configured_sources(live),
        },
    )


def render_system_prompt(
    template: str | Path | None, *, live: Config, **context: object
) -> str:
    """Render the system prompt for one conversation.

    `template` is empty for the shipped default, a bare name for one of the
    packaged templates, or a path to a template of its own.

    **The guide is rendered from *live*'s selected policies and configured
    sources** (`render_guide`) and is in the context as `guide`, so `system.j2`
    carries it between the agent part and the subagent/task parts.

    Raises:
        ConfigError: If the template or `guide.j2` is missing or does not
            render.
    """
    return _render(template, {"guide": render_guide(live), **context})


def _render(template: str | Path | None, context: dict[str, object]) -> str:
    """Render one template with the context its caller supplied."""
    if not template:
        return _renderer(TEMPLATE_DIR).get_template(DEFAULT_TEMPLATE).render(**context)

    path = Path(template)
    if path.parent == Path(""):
        directory, name = TEMPLATE_DIR, path.name
    else:
        directory, name = path.parent, path.name

    try:
        return _renderer(directory).get_template(name).render(**context)
    except TemplateError as exc:
        raise ConfigError(f"cannot render {path}: {exc}") from exc


def organization_domain(
    live: Config, post_profile: str
) -> tuple[str, int, str, str] | None:
    """The domain the taken profile meets in, or None without one.

    The whole domain — broker address and namespace — because the snapshot is
    keyed by it: two homes on one machine may meet in the same `{org}/{unit}`
    on two brokers, and the cards behind the two snapshots are not the same.
    """
    profile = live.organization.profiles.get(post_profile)
    if profile is None:
        return None
    return (
        live.peer_agent.broker_host,
        live.peer_agent.broker_port,
        profile.mesh.org or live.peer_agent.org,
        profile.mesh.unit or live.peer_agent.unit,
    )


def staffing_snapshot(
    live: Config, agent: str
) -> tuple[dict[str, Any] | None, list[str]]:
    """The organization's posts and who is on duty for each, for the prompt.

    **The plugin writes it, the prompt reads it.**  The roster lives with the
    mesh; the agent server is another process, so the snapshot is a file under
    the runtime directory (`organization_doc.write_roster`).  A missing or
    damaged snapshot is "not known yet" — the prompt opens without a staffing
    sentence rather than failing a run over a hint — and the next run reads
    the file the plugin has since rewritten.
    """
    try:
        claim = read_claim(agent)
    except Exception:  # noqa: BLE001 - a hint, not the run's authority
        return None, []
    if claim is None or not claim.post or not claim.post_profile:
        return None, []
    domain = organization_domain(live, claim.post_profile)
    if domain is None:
        return None, []
    host, port, org, unit = domain
    try:
        roster = organization_doc.read_roster(host, port, org, unit, claim.post_profile)
    except organization_doc.DocumentError as exc:
        logger.warning("the staffing snapshot could not be read: %s", exc)
        return None, []
    if roster is None:
        return None, []
    posts = roster["posts"]
    waiting = sorted(
        name
        for name, one in posts.items()
        if not isinstance(one, dict) or one.get("status") != "online"
    )
    return posts, waiting


def opening_messages(
    agent: str,
    subagent: str,
    live: Config,
    spec: SubagentSpec,
    *,
    kind: str = "",
) -> list[Message]:
    """What a conversation starts with: its system prompt, then the fixed
    opening user message (`user.j2`) when the selected `input` policy has one
    — together the complete loop instructions.

    The system prompt is stacked by `system.j2`: an agent's own conversation is
    `system.j2` + `agent.j2` + the guide (`guide.j2`); a subagent's is
    `system.j2` + the guide + `subagent.j2`; a task's is the agent's or
    subagent's prompt with `agent_task.j2` appended last.  The opening user
    message is `user.j2` too: the conversation protocol for a conversation,
    and the one-task-run variant for a task (one input, the final reply is the
    task result).

    `kind` is the run mode: empty (or `agent` / `subagent`) for a conversation,
    or `agent_task` for a background agent task.  A task's opening user
    message is the task variant of `user.j2`.

    Rendered when the conversation starts rather than once at startup,
    because the agent name is a property of the *key* — the server is shared,
    so two agents are two names asking one process — and it is rendered from
    the config a conversation *starts* from, so a prompt edited since boot
    reaches the next one.

    **A subagent is told its own name, its agent's, where its work comes
    from, and that it is unattended.**  Each follows from what it is: the
    name in the prompt is the one it answers to (its agent's alone would be a
    model told it is somebody else), the agent's name is whose subagent it is
    — and with it the member it answers — and a subagent has no window at all,
    not a terminal and not a headless one, so what reaches it comes from
    another member rather than from a person at its own keyboard.  Its
    template states the unattended fact in the same words a headless agent's
    prompt does, because a subagent is a headless agent attached to its maker.

    **It is told which tools carry a reply, not their schema.**  What the
    call takes — `task_response`, `message_type`, the task's id — is what
    the tool's own description says; a prompt that repeated the arguments
    would be a second schema kept in step by hand.  The prompt's job is the
    part no tool can state: what this conversation is.

    **And it is told what it is, from its own file** (`subagent_spec`): the
    `role` the agent named it with is the one thing from that file the prompt
    uses.  Its part is `subagent.j2`, appended after the guide, because an
    agent's own prompt cannot say whose subagent it is.

    **A task appends `agent_task.j2`** to the current
    agent's or subagent's prompt, after every other part: it states the task's
    one-run rules and, being last, overrides the maker prompt's reply routing —
    a task answers with its final reply, not through a reply tool.

    **And an agent's own prompt is rendered with whether anybody is
    watching**, read off the claim the client under that name wrote
    (`AgentClaim.headless`).  A prompt is where a model is told who it is
    talking to, and an unattended agent has nobody: a tool call put up for
    approval is granted without being read, so a model that asks is spending
    the run it was given.  **The unattended sentence names the tools a
    reply leaves by** — the peer network's and the channel's own send tool —
    because nobody is there to read prose.  Two ways for nobody to be there,
    and they are one answer: the instance holding the name has no terminal
    (`slife --headless`), or **no instance is holding it at all** — a peer
    that asks something of an agent nobody is running is told so rather than
    served (`slife.libs.harness.handover`), and a run that runs here
    anyway is unattended for the same reason.  A subagent is not one of
    those cases: it is always unattended, so its prompt has no claim to read —
    `subagent.j2` states the fact itself.
    """
    task = kind == "agent_task"
    if subagent:
        # **The subagent's own part, stacked on the base.**  `system.j2` +
        # the guide + `subagent.j2`: the base is the same template an agent
        # reads, with no claim, post, staffing or unattended reply routing —
        # those belong to an agent's own conversation — and `subagent.j2`
        # adds whose subagent it is, its role and its reply tools.
        system = render_system_prompt(
            None,
            live=live,
            agent_name=subagent,
            agent=agent,
            role=spec.role,
            subagent=subagent,
            task=task,
            headless=False,
            post=None,
            staffing=None,
            waiting=[],
        )
    else:
        claim = read_claim(agent)
        staffing, waiting = staffing_snapshot(live, agent)
        system = render_system_prompt(
            None,
            live=live,
            agent_name=agent,
            subagent="",
            task=task,
            headless=claim is None or claim.headless,
            # **A subagent never reads this.**  A post is a role an agent took
            # for this run, recorded in its claim — never its name, and never
            # the config's default profile.
            post=(
                post_for(live, claim.post, claim.post_profile)
                if claim is not None
                else None
            ),
            # **The organization's staffing is a live fact**, so the prompt
            # carries it: a leader decides whether work can be distributed
            # without asking a tool, and a take/leave re-renders the sentence
            # on the next run (the agent server keys that on the snapshot's
            # stamp).
            staffing=staffing,
            waiting=waiting,
        )
    messages = [Message(role="system", content=system)] if system else []
    # **The opening user message belongs to the selected `input` policy.**
    # `as_tool_pairs` opens with the fixed `user.j2` protocol text (the task
    # variant for a task) — its only `user` message — while `basic` folds
    # nothing and opens on the system prompt alone, so its first `user` message
    # is the first channel input.
    opening = live.input_policy.opening_user_message(task=task)
    if opening:
        messages.append(Message(role="user", content=opening))
    return messages


def render_user_prompt(*, task: bool = False) -> str:
    """The fixed opening user message, rendered from `user.j2` for every mode
    of the `as_tool_pairs` input policy (`basic` opens on the system prompt alone).

    It is the loop-protocol half of the complete instructions — how input
    arrives (`_check_new_input`), how the run's final reply is recorded
    (`_check_new_answer`), the per-run `[RUN-PROMPT:{…}]` lead and the failure
    notes.  No clock is baked into the fixed head: the current time travels in
    each run's lead, which this message explains.

    `task` renders the agent-task variant: one task run, its input the task
    description delivered once, its final reply the task result.
    """
    return render_instruction(USER_TEMPLATE, task=task)


def render_task_user(name: str, description: str) -> str:
    """The agent task's one input, rendered from `agent_task_user.j2`.

    A task run's input arrives like any message — as `_check_new_input`'s
    result under `as_tool_pairs`, as its `user` message under `basic`; what
    arrives is the task's name and description, rendered here.  The rules
    that make the run a task are the system prompt's `agent_task.j2` section,
    not this message.
    """
    return render_instruction(
        AGENT_TASK_USER_TEMPLATE, name=name, description=description
    )
