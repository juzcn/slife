"""Rendering the text this system puts in front of a model.

The shipped prompt templates live in `slife/libs/agent/templates/`.  **The
system prompt and the fixed opening user message are the complete loop
instructions for every run mode**, stacked from parts:

* `system.j2` — the base and assembler of every system prompt: the identity
  line, then `agent.j2` (an agent's own post, staffing and unattended reply
  routing) for an agent's conversation, then the home's `AGENTS.md`, then
  `subagent.j2` (whose subagent, its role, the unattended reply tools) for a
  subagent's conversation, then `agent_task.j2` (a background task's one-run
  rules) when the run is an agent task — appended to the agent's or subagent's
  prompt;
* `user.j2` — the fixed opening user message: the loop protocol — input via
  `_check_new_input`, the recorded final reply via `_check_new_answer`, the
  per-run `[RUN-PROMPT:{…}]` lead (its `now` is the current time) and the
  failure notes.
* `agent_task_user.j2` — the agent task's input message: the task's name and
  description, rendered as the one message the task run receives through
  `_check_new_input`.

So the agent loop's system prompt is `system.j2` + `agent.j2` + `AGENTS.md`,
the subagent loop's is `system.j2` + `AGENTS.md` + `subagent.j2`, and the agent
task loop's is the agent's or subagent's system prompt + `agent_task.j2`.

A `messages.live_context` kind's decision instructions are its own templates
beside its package
(`slife.libs.live_context.kinds.message_granularity/templates/`).  They are all
prompts with holes in them, so they are all templates here rather than one
template and one f-string.

**The two entry points are the difference between the prompt and an
instruction.**  `render_system_prompt` puts the home's **`AGENTS.md`** — the
system-delivered guide to the model's tools, beside the config — into the
context as `agents_md`, so `system.j2` carries it between the agent part and
the subagent/task parts.  `render_instruction` is for the instruction
templates, which are one run's text and the same in every home; it reads
nothing from the home, and a template it renders may not ask for the guide.

The prompt is a Jinja2 template so the parts of it that depend on *who is
asking* can be written as such: a prompt is text with holes in it, and a
template is the thing that says where the holes are.

**It is rendered when a conversation starts, not once at startup.**  The agent
name is a property of the conversation — `send_message(agent, ...)` names it —
because the server is shared, so two instances on one server are two names asking
the same process.  Rendering once would make the first caller's name everybody's.
Rendering it per *run* would be the same mistake one size smaller: a
conversation's agent cannot change, so there would be nothing to re-render for.
`AGENTS.md` is read at that same moment, which is what makes a replacement reach
the next conversation rather than the next restart.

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
from slife.libs.host.paths import AGENTS_DOC, agents_doc
from slife.libs.host.runtime import read_claim
from slife.libs.host.subagents import SubagentSpec

logger = logging.getLogger(__name__)

#: Where the templates this distribution ships live.
TEMPLATE_DIR = Path(__file__).parent / "templates"

#: The system prompt template: the base and assembler of every system prompt.
DEFAULT_TEMPLATE = "system.j2"

#: The agent part, included by `system.j2` for an agent's own conversation (and
#: its tasks): the post and principal, approval levels, the staffing snapshot,
#: and the unattended reply routing when nobody is watching.
AGENT_PROMPT = "agent.j2"

#: The fixed opening user message: the conversation's head after the system
#: prompt, and the loop protocol half of the complete instructions.  It is one
#: text for every run mode: input arrives as the result of `_check_new_input`,
#: the run's final reply is recorded as the result of `_check_new_answer`, the
#: per-run `[RUN-PROMPT:{…}]` lead carries the current time and plan, and a run
#: that cannot finish records a failure note.  It is re-rendered at restore so
#: a template edit reaches an existing conversation.
USER_TEMPLATE = "user.j2"

#: The subagent part, included by `system.j2` after `AGENTS.md` for a
#: subagent's conversation (and its tasks): whose subagent it is, its role, the
#: unattended fact and the reply tools that reach whoever asked.  A bare name,
#: so it is looked up among the templates shipped beside `system.j2`.
#:
#: **One template for every role.**  `role` reaches it as a word ("You are one
#: of jill's subagents — your role is code reviewer") and not yet as a choice of
#: *file*: a per-role template is the step this design leaves open, and it is
#: left open on purpose rather than guessed at — a role that selects
#: `prompts/<role>.j2` needs an answer for a role with no file, and that answer
#: is a design decision.
SUBAGENT_PROMPT = "subagent.j2"

#: The agent-task part, included by `system.j2` last for a task run: a
#: background task as the conversation it stands in for, one run, on a copy of
#: the context and tools, with the final reply as the task result and no
#: `_async` or nested task.  Being last, it overrides the maker prompt's reply
#: routing.
AGENT_TASK_PROMPT = "agent_task.j2"

#: The agent task's user message: the task's name and description, rendered as
#: the one input its run receives through `_check_new_input`.  It is the task's
#: own user turn — `user.j2` is the fixed opening message every conversation
#: has, while this is what the task was asked to do; the rules that make the
#: run a task are the system prompt's `agent_task.j2` section.
AGENT_TASK_USER_TEMPLATE = "agent_task_user.j2"


class _NoGuide:
    """What `render_instruction` puts where the guide would be: a mistake if printed.

    An instruction template has no home document in its context, and one that
    asks for `agents_md` anyway is a system prompt rendered through the wrong
    entry point.  An empty string would be a prompt silently missing the section
    it asked for — the hidden degrade this codebase refuses — so the value
    raises when Jinja prints it, which is the same `ConfigError` a missing
    `AGENTS.md` gives.
    """

    def __str__(self) -> str:
        raise ConfigError(
            "agents_md is in a system prompt's context only; render this template "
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

    **Nothing from the home is in its context**, and `agents_md` is a value
    that raises if asked for (`_NoGuide`): these templates say what to do with
    one run, which is the same in every home, and the guide belongs to the
    system prompt rather than to a second kind of prompt.

    Raises:
        ConfigError: If the template is missing or does not render.
    """
    return _render(template, {"agents_md": _NoGuide(), **context})


def render_system_prompt(template: str | Path | None, **context: object) -> str:
    """Render the system prompt for one conversation.

    `template` is empty for the shipped default, a bare name for one of the
    packaged templates, or a path to a template of its own.

    **The home's `AGENTS.md` is in the context as `agents_md`**, and it is
    required: a home has one beside `slife.yaml`, exactly as it has the config,
    and a missing one is a `ConfigError` naming the file rather than a prompt
    rendered without the guide.  It is read here rather than once at
    startup because it is the installer's to replace — a reinstalled guide
    reaches the next conversation.

    Raises:
        ConfigError: If the template or `AGENTS.md` is missing, unreadable, or
            does not render.
    """
    return _render(template, {"agents_md": _agents_md(), **context})


def _agents_md() -> str:
    """The home's guide to the model's tools, or the `ConfigError` saying why not.

    **A missing file and an unreadable one are different answers**, the rule the
    config loader states (`slife.libs.host.config._config_file`, SDD Appendix
    C): only "no such file" is missing; a directory where the document should be,
    or a read the filesystem refused, is named as that rather than read as a home
    without a guide.
    """
    path = agents_doc()
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            f"no {AGENTS_DOC} in {path.parent}: a home has one beside "
            "slife.yaml — the model's guide to its tools, which ends the "
            "system prompt — and slife has none built in. The installer "
            "writes it; run the installer again to restore it."
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        # `UnicodeDecodeError` is a `ValueError`; without it here a guide saved
        # in another encoding escaped the named refusal and failed the run with
        # the codec's message about a byte.
        raise ConfigError(f"cannot read {path}: {exc}") from exc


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
    `system.j2` + `agent.j2` + `AGENTS.md`; a subagent's is `system.j2` +
    `AGENTS.md` + `subagent.j2`; a task's is the agent's or subagent's prompt
    with `agent_task.j2` appended last.  The user message is the same text for
    every mode; what differs by mode is the appended part of the system prompt.

    `kind` is the run mode: empty (or `agent` / `subagent`) for a conversation,
    or `agent_task` for a background agent task.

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
    uses.  Its part is `subagent.j2` (`SUBAGENT_PROMPT`), appended after
    `AGENTS.md`, because an agent's own prompt cannot say whose subagent it is.

    **A task appends `agent_task.j2`** (`AGENT_TASK_PROMPT`) to the current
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
        # `AGENTS.md` + `subagent.j2`: the base is the same template an agent
        # reads, with no claim, post, staffing or unattended reply routing —
        # those belong to an agent's own conversation — and `subagent.j2`
        # adds whose subagent it is, its role and its reply tools.
        system = render_system_prompt(
            None,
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
    # `as_tool_pairs` opens with the fixed `user.j2` protocol text — its only
    # `user` message — while `basic` folds nothing and opens on the system
    # prompt alone, so its first `user` message is the first channel input.
    opening = live.input_policy.opening_user_message()
    if opening:
        messages.append(Message(role="user", content=opening))
    return messages


def render_user_prompt() -> str:
    """The fixed opening user message, rendered from `user.j2` for every mode.

    It is the loop-protocol half of the complete instructions — how input
    arrives (`_check_new_input`), how the run's final reply is recorded
    (`_check_new_answer`), the per-run `[RUN-PROMPT:{…}]` lead and the failure
    notes.  No clock is baked into the fixed head: the current time travels in
    each run's lead, which this message explains.
    """
    return render_instruction(USER_TEMPLATE)


def render_task_user(name: str, description: str) -> str:
    """The agent task's one input, rendered from `agent_task_user.j2`.

    A task run's input arrives through `_check_new_input` like any message;
    what arrives is the task's name and description, rendered here.  The rules
    that make the run a task are the system prompt's `agent_task.j2` section,
    not this message.
    """
    return render_instruction(
        AGENT_TASK_USER_TEMPLATE, name=name, description=description
    )
