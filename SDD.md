# slife — Software Design Description

| | |
|---|---|
| **Document** | Software Design Description (SDD) |
| **Version** | 2027.1.2 |
| **Date** | 2027-01-02 |
| **Status** | Normative |
| **Audience** | Developers, operators, and reviewers of slife |

This document is the design of slife: what each subsystem is, the contract it
implements, and the constraints that bind it. It is normative for the design.
The source code is normative for every implementation detail; where the two
disagree, the code is authoritative and this document is corrected to state the
rule again.

The user manual is [README.md](README.md). Implementation mechanics — call
order, private helpers, literal values — belong in the code and its comments.

## Contents

1. [Introduction](#1-introduction)
2. [System overview](#2-system-overview)
3. [Plugin contract](#3-plugin-contract)
4. [Machine and agent lifecycle](#4-machine-and-agent-lifecycle)
5. [Run execution](#5-run-execution)
6. [Model backends](#6-model-backends)
7. [Tool system](#7-tool-system)
8. [Memory and indexing](#8-memory-and-indexing)
9. [Inbound work](#9-inbound-work)
10. [Terminal](#10-terminal)
11. [Configuration and environment](#11-configuration-and-environment)
12. [Operations](#12-operations)
13. [Project structure and development](#13-project-structure-and-development)
14. [Open issues and deferred capabilities](#14-open-issues-and-deferred-capabilities)
15. [Subtraction candidates](#15-subtraction-candidates)
- [Appendix A. Invariants](#appendix-a-invariants)
- [Appendix B. Plugin registry](#appendix-b-plugin-registry)
- [Appendix C. Fallback register](#appendix-c-fallback-register)

---

## 1. Introduction

### 1.1 Purpose

This document defines the design of slife version 2027.1.2 for a person who will
change the code or operate the system: the architecture and process model, the
plugin contract, the run loop, model backends, the tool system and memory, the
interfaces between terminal, plugins and configuration, and the invariants a
change must preserve.

### 1.2 Scope

The scope is the slife package, its plugins, its command-line entry point, its
terminal application, its configuration, and its data and runtime directories.
External components appear only where slife depends on their behavior: model
provider APIs, other parties' MCP servers, MQTT brokers, tunnel providers, and
the WeChat bridge.

### 1.3 Intended audience

Developers changing the agent loop, a plugin, the tool system, memory, or the
terminal; operators deploying slife and diagnosing the shared server stack;
reviewers checking a change against the invariants.

### 1.4 Definitions and abbreviations

| Term | Definition |
|---|---|
| **Agent** | An identity named by `--agent NAME`, claimed once per machine. It is not a process, a port, or a data directory. |
| **Post** | A role in an organization profile, defined by its charter (§4.3) — the unit of the organization model. An agent takes one for a run; its name, memory and mesh identity stay its own. A subagent is not a post. |
| **Charter** | A post's `organization.profiles.<profile>.posts.<post>` entry: `description`, `principal`, and `approvals`. |
| **Staffing** | Whether a person is at a post: `attended` (a live claim that is not headless), `unattended` (headless or no claim), or `unknown` (a claim that cannot be read). |
| **Approval level** | `machine` or `human`, per action class; a class nobody writes takes the default, and a missing default is `human`. |
| **Conversation id** | The pair `(agent, subagent)` identifying the conversation a call is for; the subagent component is empty for an agent's own conversation. |
| **Conversation key** | `(home, agent, subagent)`: the identity a shared server keys per-conversation state by; unique on a machine. |
| **Home** | A data directory holding `slife.yaml`, `context.yaml`, `skills/`, `jobs/`, and `agents/`. A home may contain several agents. |
| **Plugin** | One of slife's own MCP servers, started and shared by the launcher. An external MCP server is not a plugin. |
| **Family** | A plugin that owns one configuration section or folder and declares the rows it holds to the hub. |
| **Source** | The name a plugin files rows under: an `mcp:` server, a `rest-api:` document, or the whole of a `skills`, `cli`, or `job` collection. |
| **Catalogue** | The tool catalogue: one SQLite file per home holding every row the model may discover. |
| **Conversation** | One agent's own history, or one of its subagents', stored by the context plugin. It is the unit every shared server addresses and keys state by. |
| **Run** | One execution of the conversation loop: the delivered input, the model's tool calls, and the final answer (written as `_check_new_input`/`_check_new_answer` harness pairs under the `as_tool_pairs` input policy, or as plain `user`/assistant messages under `basic`). A conversation has no session and no turn boundary — it is one continuous stream of message rows. |
| **Channel** | The origin of a message: `tui`, `wechat`, `peer_agent:<peer>`, `peer_agent_group:<group>:<sender>`, `agent:<name>`, `subagent:<name>`, `subagent_group:<group>:<sender>`, `agent-task:<name>`, or `async-tool:<name>`. |
| **Marker** | A machine-readable prefix on a delivered message, of the form `[Name:{…}]`; content stored with the message. |
| **Dump** | A tool output stored whole in the cabinet because it was too large for the conversation. |
| **Runtime directory** | The machine-wide directory holding server records, locks, logs, and agent-name claims. |
| **MCP** | Model Context Protocol. |
| **A2A** | Agent-to-Agent, carried over MQTT using the published A2A-over-MQTT profile. |
| **SSE** | Server-Sent Events, used by the MCP Streamable HTTP transport. |

### 1.5 References

| Reference | Use |
|---|---|
| [README.md](README.md) | User manual; normative for user-facing behavior. |
| Model Context Protocol specification | Wire protocol implemented by every server. |
| A2A-over-MQTT profile 0.1 (`emqx/mqtt-for-ai`, `specification/0.1/basic/mqtt_transport.md`, over A2A v1.0.0) | Wire protocol of the peer and subagent networks; §9.2 states the conformance claim. |
| OpenAI Chat Completions, OpenAI Responses, and Anthropic Messages APIs | Model wire protocols. |
| `slife.yaml` | Annotated configuration reference shipped with the project. |
| `context.yaml` | Annotated reference of the context surfaces and their policies, shipped beside `slife.yaml` and installed into every home. |
| `slife/libs/agent/templates/guide.j2` | The model's guide to its tools: a packaged template rendered per conversation for the selected `input` and `messages.live_context` policies and the home's configured sources — its harness-tool paragraph lists only their `model_visible_tools()`, its sources list names the enabled MCP servers, REST APIs and CLI entries of the home's config and the installed skills not switched off, and under `basic` it states the input/answer protocol `user.j2` carries for `as_tool_pairs`. |

### 1.6 Document conventions

- **MUST**, **MUST NOT**, **SHOULD**, and **MAY** are used as in RFC 2119. A
  **MUST** violation is a defect; a **SHOULD** may be departed from only with a
  stated reason.
- Module and tool names are written in `code font`. `<data>` paths are relative
  to a home; `<runtime>` paths are relative to the runtime directory.
- **Why** paragraphs are explanatory: the decision, the rejected alternative,
  and the fact that settled it. They are not normative. A Why that no longer
  decides anything is deleted: this document states the design, not its
  history.
- "The system" means the slife package and all processes it starts.

### 1.7 Document structure

Sections 2–4 describe the architecture and lifecycle. Sections 5–10 describe the
runtime subsystems. Sections 11–12 describe configuration, storage, and
operations. Section 13 describes the project structure and development process.
Section 14 records open issues, deferred capabilities and candidate
capabilities. Section 15 records subtraction candidates. Appendix A states the
invariants, Appendix B points at the plugin registry, and Appendix C is the
fallback register.

## 2. System overview

### 2.1 Purpose

slife is a terminal-based general-purpose AI agent. It runs a conversation with
a language model, exposes tools to that model, and reaches the outside world
through local processes. The terminal window is a client; the agent loop, tool
hub, model backends, memory, and every capability are MCP servers.

**The project's goal is a long-horizon agent with no session and no turn.**
A conversation is one continuous stream of messages that survives restarts,
interruptions and cut-ins: there is no turn boundary to close a run's input, and
no session to discard a conversation's history. This is the core constraint on
every strategy design in the system: a context policy — input folding, live
context selection, tool-result fitting, tool loading, prompt assembly — may
choose how the stream is represented, kept or recalled, but it must preserve
the single stream and must never reinstate a session or turn boundary.

The same agent is a context-engineering research and experimentation platform:
its context pipeline is driven by per-surface policies (`context.yaml`), and it
exposes rebuild traces, offline counterfactual replay, relevance-labeled recall
metrics, paired statistics, and a live eval lane over those policies running
through the real run pipeline (§5.5, §13.5).

### 2.2 Operating context

slife runs on a user's machine and talks to model providers over their HTTP
APIs; external MCP servers over stdio or Streamable HTTP; OpenAPI documents
through an MCP proxy; a local or remote MQTT broker for peer agents and
subagents; the WeChat iLink bridge; tunnel providers (ngrok, localhost.run,
Cloudflare Quick Tunnel); and the user, through a terminal UI.

All internal server-to-server communication is MCP over Streamable HTTP on
loopback. The terminal is an MCP client of the agent server and the terminal
inbox plugin and serves nothing; the agent server is both an MCP server to the
terminal and an MCP client of the tool hub and the model backends.

### 2.3 Design goals

**The core constraint: no session, no turn.** Every design goal and every context
strategy below is judged against one requirement — a long-horizon agent that
works on one continuous message stream. Strategies differ in how messages are
folded, kept and recalled; none of them introduces a session, a turn boundary,
or a reset that drops the continuity of the conversation.

1. **Credential isolation.** A credential exists only in the process that uses
   it. The agent loop and terminal hold no provider credential and import no
   provider SDK.
2. **Provider and tool independence.** Switching providers changes a URL and a
   configuration entry, not the loop. Adding a tool adds an entry or a plugin,
   not a branch in the conversation code.
3. **One description of the machine.** `slife.yaml` is the only statement of
   which providers, servers, sections and capabilities exist; `context.yaml`
   beside it is the only statement of the context surfaces and their policies.
4. **Explicit failure.** A missing plugin fails the run; a malformed
   configuration fails the start; a refusal is a failure, not a silently
   degraded success.
5. **Testability without a stack.** The loop is a pure function over a message
   list; servers run over an in-memory MCP transport without binding a port.
6. **Minimum harness; trust the agent.** The model chooses what to call; the
   harness enforces only the invariants that hold for every choice — identity,
   isolation, budgets, delivery — never a tool-choice preference.
7. **Schema over prompt.** A tool's arguments, types and required fields are its
   JSON schema, checked on the call. Prose carries intent; a constraint that
   fits a schema is not a prompt sentence.
8. **No arbitrary fallback.** A fallback is a designed, temporary behaviour,
   registered in Appendix C: it either heals by itself and is said, or the
   operation that needs the damage repaired hard-fails. A failure read as a
   success is a bug; a degraded mode that never heals is a defect with a log
   line.

### 2.4 Constraints

- Python 3.13 or newer, on an interpreter that can load SQLite extensions
  (`sqlite-vec`).
- A plugin is a process. A capability that holds a credential, an SDK, or
  another party's connection MUST be a plugin. One that holds only a file MAY be
  a library; if it must also be a tool, the process is a plugin and the file
  handling is a library or private module.
- Internal state is addressed by a conversation key, not a session. The MCP
  transport must preserve conversation identity on every call.
- The model's context window is a hard bound, declared by every model entry.
  Every mechanism that adds text to a request needs a bound or eviction rule.

**Why.** The error boundary decides. A missing plugin fails the run with a
named peer, while a file that will not open raises where it is used. A store has
one writer, which is what a SQLite file already is; a plugin around it would add
a hop without an isolation boundary. So the message store is a library opened by
the context plugin, the tool catalogue a library opened by the hub, and the
cabinet store private to the cabinet plugin.

### 2.5 Architecture summary

Five layers:

| Layer | Contents | Rule |
|---|---|---|
| `slife/plugins/` | One process per plugin, one directory each | A plugin has a `main` and a `SERVER_NAME`; the launcher starts it. |
| `slife/clients/` | The client half of an MCP hop | It dials a server this system or another party runs. |
| `slife/libs/` | Libraries | More than one component imports them. |
| `slife/helpers/` | Stateless helpers | They depend on the standard library and other helpers only. |
| `slife/tui/` | The terminal application | It is a client and serves nothing. |

A plugin directory MAY contain private libraries, such as
`plugins/cabinet/store.py` or `plugins/schedule/expressions.py`. The dependency
direction is:

```text
tui/ -> MCP -> plugins/agent/ -> libs/agent/loop.py
     -> {libs/model/base.py, libs/agent/tools.py, libs/agent/events.py,
         libs/agent/messages.py} -> libs/host/config.py
```

The loop imports neither the agent server nor the terminal. It receives a
backend and a coroutine returning a tool registry; the agent server supplies
them, and the loop does not know where they came from.

### 2.6 Process model

- **One process per plugin.** The launcher derives the set from the
  configuration and starts each plugin at its configured or default address.
- **One process per wire protocol, not per provider.** Providers speaking the
  same protocol share a model server.
- **Shared servers.** Every server is machine-wide infrastructure. A second
  slife instance attaches to the running servers rather than starting a second
  set. The last client to exit stops every server record on the machine —
  including a backend another configuration started — unless `--keep-servers`
  is used.
- **One mesh per agent.** The peer network and the subagent network are separate
  namespaces, but each agent has one MQTT identity per network.
- **Daemons are reconstructible.** The runtime directory can be deleted; the
  next start rebuilds what it needs.

Each plugin has one job:

| Plugin | Job |
|---|---|
| `agent` | The conversation loops |
| `context` | The message log and the context decisions |
| `toolhub` | The tool set |
| `slife-llm-*` | One wire protocol each |
| `mcp-tools`, `restapi-tools` | Outward connections for `mcp:` and `rest-api:` |
| `skills-server`, `cli-server` | Playbooks and the command registry |
| `job-server` | The home's Python functions as tools |
| `a2ui` | The A2UI catalog and the `ui_surface` tool |
| `cabinet`, `media` | Documents and dumps; images, video, speech, transcription |
| `file-tunnel`, `wechat` | A public file URL; one WeChat login per agent |
| `agent-task`, `schedule` | Background runs; timers and the run ledger |
| `peer-agent`, `subagent` | The peer and local networks |
| `tui` | The terminal inbox |

A provider is a configuration row rather than a process, which is why one
process can serve many providers.

A `SKILL.md` is a manifest this system authors and reads. Its header MUST parse
to a mapping; `install`, `scan` and `skill_draft` run the same parser, so a draft
is either a `SKILL.md` `install` would accept or a refusal. `install` replaces a
skill whole; `edit` writes only the files it names; `remove` deletes the folder
and its entry.

A **job** is one Python function in `<data>/jobs/<name>.py`, exposed as
`job__<name>`; the docstring and typed signature are the definition, and
`job_set` loads the file before swapping it in, so a broken write restores the
previous version. **The job runtime enumerates no capabilities**: `call_tool`
reaches the hub's catalogue, `call` reaches any server in `servers:` by its key,
and `servers()` reads that table. The code runs in the jobs plugin with the
caller's identity, holds no credential, and is not sandboxed; the top-level tool
call is the approval point.

### 2.7 Key design decisions

| Decision | Choice | Consequence |
|---|---|---|
| Prompt and harness | Trust the model; keep the harness small | The harness adds a marked address and tool pairs, not instructions or hidden policy. |
| Context | Choose the context a run runs on | A decision call after every delivered message decides what to keep and what to recall — and, when a recall returns candidates, one internal authoritative second keep over the complete context; the log is the permanent record. |
| Person work vs machine work | Conversation for model work; code for deterministic work | Scheduling is an expression code reads; delegation is a tool the model calls. |
| Plugin vs library | A process if it holds a credential, SDK, or connection | The agent loop never holds a provider key; files are opened in-process. |
| Configuration | Two files (`slife.yaml`, `context.yaml`), read per call | An edit to `slife.yaml` reaches the next call rather than the next restart; `context.yaml` is read at start, so a policy switch or edit takes a restart. |
| Names | Model-facing names are semantic, never protocol names | `peer_agent_*`, `subagent_*`, `message_read`; no `a2a` in anything the model reads. |
| Failures | Raise or fail the run; no silent fallbacks | A fallback heals or hard-fails, is registered, and is said. |

### 2.8 Quality attributes

| Attribute | Mechanism |
|---|---|
| **Isolation** | Credentials stay in the consuming process; state is keyed by conversation key. |
| **Recoverability** | Messages, the live-context list, the cabinet, the schedule ledger, and the loaded tool set are persisted; a restart restores the conversation and the model's list. |
| **Testability** | The loop is pure; servers run over in-memory transports in tests. |
| **Extensibility** | A plugin is a module plus one row in `PLUGINS`; an external tool is one configuration entry. |
| **Observability** | Startup reports each server as it lands; `slife status` probes each one; every run, foreground tool call, and model call leaves one line with its duration, naming the conversation and the run. |
| **Portability** | Tested on Windows, macOS, and Linux; the runtime has no POSIX-only dependency beyond a documented fallback. |

## 3. Plugin contract

### 3.1 Protocol and transport

A plugin is an MCP server over Streamable HTTP. It MUST answer the standard
JSON-RPC methods, including `tools/list` and `tools/call`; put its MCP name on
the wire; serve a probe tool whose presence identifies it; start through the
shared scaffold `serve_plugin`; accept the common flags (`--data-dir`, `--host`,
`--port`, `--path`); and resolve its own address from the configuration or the
default.

`libs/plugin/protocol.py` owns argument parsing, logging, configuration, address
resolution, daemon records, and startup, and installs the middleware every
server shares (§11.2, §11.7). A plugin supplies three hooks: what to build, what
to say about its own start, and what it cannot start without. Model backends use
the same scaffold through `plugins/llm/server_common.serve_backend`, a wrapper
rather than a second startup path.

A module under `plugins/` MUST NOT call `parse_serve_args`,
`configure_logging`, or `serve` directly. A test enforces this rule by name.

### 3.2 State keyed by conversation key

Every server holding per-conversation state MUST key it by the conversation key
`(home, agent, subagent)` (`audience.conversation_key`). The identity on the wire
is the conversation id `(agent, subagent)`; the home rides beside it in the same
`_meta` blob, because one process serves every home. No caller carries a session
handle on the server's behalf.

**Why a name, not a handle.** The MCP revision in use has no protocol-level
sessions: measured against the installed library, `session_id` was a fresh UUID
on every request. A server-minted handle was rejected because anything a caller
must keep can be lost, expired, or wrong after a restart; the conversation id is
a name the caller already has. Its price is guessability, which costs nothing
here: every server listens on loopback — a host beyond it is refused at load
(§11.1) — and the only other party is a process the user started.

Consequences:

- There is no "not found": state is created on first use and a key never goes
  stale.
- An idle sweep MAY drop state; the next call recreates it, invisibly.
- Isolation follows from the key: two conversations, and two homes' agents of one
  name, cannot reach each other's state.
- Every call is traceable, because every call carries the id even if the server
  holds no state.

For a model-facing call, the conversation id travels out of band in `_meta`,
not as an argument the model writes; a call that does not identify its
conversation is refused. A plugin's internal tools MAY take it as an argument
when the caller already knows the conversation (`remember`, `restore`,
`rebuild`). The home travels in the same blob: a shared server resolves a call's
files against the caller's home and keys state that outlives the call by that
home.

### 3.3 Audience and authorization

A tool MAY be called by the model only if it declares itself model-facing,
through the namespaced `_meta` key `slife/audience` read from `tools/list`. The
rule is opt-in: internal tools need no mark and are withheld from the model; a
tool that forgets the mark is invisible, not dangerous; an `mcp:` entry needs no
mark, because the operator opted in by writing it.

Audience asks "may a model call this tool?"; identity asks "which conversation
is this call for?" A tool call runs for exactly one conversation; a model cannot
assert a different id, and the server reads it from `_meta`.

### 3.4 Family plugins

A family plugin owns one configuration section or folder and declares the rows
it holds to the hub. `libs/plugin/family.py` provides the shared half: the
connection families (`mcp:`, `rest-api:`) hold each entry's connection, declare
what it offers, route a call back to the holder, and build the management
tools' answers from `FamilyWords`; the document families (`skills:`, `cli:`)
hold the home's mirror of the section and declare its rows (`Documents`); the
job family shares the declaration envelope and page builders (`Homes`,
`listed`), and its rows are callable.

| Family | Section or folder | Holds |
|---|---|---|
| `mcp-tools` | `mcp:` | External MCP servers |
| `restapi-tools` | `rest-api:` | OpenAPI documents served by an MCP proxy |
| `cli-server` | `cli:` | Commands already installed |
| `skills-server` | `skills:` | Playbooks under `skills/` |
| `job-server` | `jobs/` | Code-defined tools under `jobs/` |

Other plugins — the cabinet, media, the terminal's inbox, and the rest — hold
no collection and serve their own tools; they are plugins, not families.

An entry has one `state` field, read from the file before the link is consulted.
A switched-off entry is `off`, not the `idle` of a connection nobody started; an
entry that answered with no tools is `ready` with zero tools. The vocabulary
matches the hub's `servers()` answer. A credential that did not resolve never
travels: a provider or media call refuses before use, while a tool server's
`env:`/`headers:` entry still holding its reference is **omitted** and warned
about, so the child's own missing-key policy decides — `tavily-mcp` runs
keyless, `serper` refuses in its own words. `libs/host/config.py:unresolved_reference`
is the single reader of "this value is still a reference".

The connection families' editing tools never hand a model a literal credential.
`*_get` shows a `${VAR}` reference as written and a literal as empty; `*_set`
reads that empty value as "keep the file's literal", so `set(get())` preserves
what `get` could not show. `unresolved` names every reference that resolves to
nothing yet — in `mcp_list`'s row for the `env:`/`headers:` shapes whose child
would start without its key, and in both halves of the edit; `rest_api_*`
answers `unresolved` for the key and `unresolved_env` for the proxy's
environment.

### 3.5 Plugin registry

Every fact about a plugin that is a fact about the plugin is one row in
`libs/host/config.py:PLUGINS`:

| Field | Meaning |
|---|---|
| `key` | The plugin's key in `servers:` and in status output. |
| `module` | The module `python -m` runs. |
| `name` | The MCP name the server puts on the wire. |
| `probe` | The tool used to identify the server when it advertises no name. |
| `port` | The default listening port. |
| `api` | True for a model API backend; absent for a capability server. |

Everything else is derived: the start order, the default addresses, the
`*_SERVER_NAME` constants, the launcher's specs, and the probe a client uses. A
plugin reads its own name from its row; its `servers:` key is the same fact
under a second name, and one test imports each row's module and checks both.
Adding a plugin is writing the module and adding a row; a console script makes
it startable by name. The table is data, not imports: every module field is a
string, because importing a server to read its name would pull provider SDKs
into the terminal and the agent loop.

The two network rows share one implementation but have two entry modules: the
`peer-agent` row runs `slife.plugins.a2a.server`, and the `subagent` row runs
`slife.plugins.a2a.local_server`, a thin entry point that delegates to it. They
are separate processes because they are separate networks, and they have
different MCP names so a probe can tell them apart. Appendix B says where the
registry lives.

### 3.6 Identity verification

A client MUST prove which server it reached before believing anything the
server says. `identifies` compares the connected server's `server_info.name`
against the name the caller expected and, when the server reports no name, falls
back to the server's own probe tool. The build is advertised and recorded, not
compared: a daemon from another build answers to the right name, and whether
its tool surface fits the caller is a question only the call that uses it can
answer — two builds may be compatible, and a stop at the handshake would refuse
them. `status` reports the build each daemon wrote down. Every connection to
one of our servers is built by `protocol.plugin_client` over
`protocol.plugin_transport` — both the per-call `open_server` path and the
toolhub's held upstream connections — and both check identity with
`identifies`. `open_server` raises, naming what could not be reached, rather
than returning a client that will fail later.

### 3.7 Refusal vocabulary

`libs/plugin/audience.py` holds the refusal vocabulary.

- **`UNADDRESSED`** is a sentence template with two holes: what is missing and
  why the server cannot guess. It is used for a call that does not identify the
  conversation it is for.
- **A raised `ToolError`** is the refusal a model reads: one sentence saying
  what is wrong and what to do instead.
- **`protocol.agent_reader`** is the raising idiom for a tool server that needs
  the agent; **`protocol.conversation_reader`** is its pair-returning form for a
  tool that needs the conversation as well.
- **`audience.unaddressed`** is the sentence-returning idiom for a plugin's own
  internal API.
- **`protocol.agent_or_blank`** answers "the agent this call is for, or the
  empty string"; it is the shared question behind both raising idioms.

There is no `[refused]` marker. A refusal is the call's status, not a word in
its text.

### 3.8 Protocol revision compatibility

Four facts about the MCP revision in use bind every plugin and client:

1. **`ping` is gone.** A conforming server answers it with `Method not found`.
   Identity comes from the connection handshake: the client reads
   `server_info.name`, falling back to a `tools/list` membership check only when
   a server reports no name. A bare connection test would accept a different
   server on the same port.
2. **There are no sessions.** `Mcp-Session-Id` and `initialize` were removed
   from Streamable HTTP; a request carries its version and capabilities in
   `_meta` (§3.2).
3. **Change notifications are opt-in.** `notifications/tools/list_changed`
   reaches only a client that has opened `subscriptions/listen`. The installed
   FastMCP exposes no call that opens one and advertises `tools.listChanged:
   false`, so the hub re-reads an aged listing rather than waiting.
4. **A result that is not pushed must ride its request.** With no push channel,
   a queued caller waits on its own call, and the inbox is capped because that
   wait has a client-side timeout.

**Message size.** MCP `tools/call` is request/response, and the client SDK
refuses an SSE event over 1 MiB while the server SDK refuses a request body
over 4 MiB. Our own hops have neither ceiling — a conversation and its attached
images travel inline, and a daemon this system started is bounded by the
model's context and the attachment cap. The gateway to an external MCP server
keeps the SDK's ceilings: an external server is a peer, and they protect a
process from a peer making it buffer an unbounded message. The toolhub's own
plugin upstreams use the plugin transport, so they carry no SSE ceiling either.

## 4. Machine and agent lifecycle

### 4.1 Configuration as the system description

Two files inside a home, `slife.yaml` and `context.yaml`, are read by every
process. `slife.yaml` says what exists: which providers and models, which
servers and addresses, which tool families and entries, where embeddings come
from, which model is the default, and which networks and tunnels are enabled.
`context.yaml` beside it is the home's context engineering: the tree of context
surfaces, each surface defining and selecting its own policy and, where it has
them, surface-level settings shared by its policies (§5.5). The
launcher's server list is derived from `slife.yaml`: `Config.plugins()` answers
the wire protocols some provider actually uses, then the local servers. A
protocol no provider speaks is not started; a provider is a row in a backend's
configuration, not a process.

A missing file is fatal, and so is a malformed one. There is no default machine
and no built-in context policy: a home without `slife.yaml` or `context.yaml`
stops the start with a one-line message naming the directory or file, and a
file that exists and cannot be read stops it naming the file and the mistake.
`slife.yaml` must name at least one provider and at least one embedding
provider: there is no built-in provider or embedder.

The model's guide to its tools is the `guide.j2` template, rendered
when the system prompt is and not a home document. **It sees the selected
policies and the home's configured sources**: its harness-tool paragraph names
only their `model_visible_tools()` (the `_check_new_*` pair under
`as_tool_pairs`, the live-context kind's `_context_*` tools), its sources list
names the enabled MCP servers, REST APIs and CLI entries of the home's config
and the installed skills not switched off, and under `basic` it states the
input/answer protocol `user.j2` carries for `as_tool_pairs`. The system prompt
is stacked from packaged templates and is not configurable: `system.j2` +
`agent.j2` + the guide for an agent, `system.j2` + the guide + `subagent.j2` for
a subagent, and `agent_task.j2` appended last for a task; the task's input is
`agent_task_user.j2`, and under the `as_tool_pairs` input policy the fixed
opening user message (`user.j2`, the task variant for a task) makes it the
complete loop instructions.
The installer
takes its requirements from
the shipped `slife.yaml`, never the live one, which may lag a release until
the install replaces it; an upgrade must not depend on the home's file.

`libs/host/configfile.py` is the single writer for edits made by plugins: a
document edit under a cross-process lock, comments preserved, result handed to
the startup loader; an entry the loader refuses is restored. `model_config.py`
and `tool_config.py` are the canonical objects for a `providers:` entry and for
an `mcp:`, `rest-api:` or `cli:` entry: the loader validates YAML into them and
each family's `*_get`/`*_set` uses the same object, so the file is an artifact,
not the schema. An unknown key is refused at load, and `*_set` requires every
field. The other sections are read through one loader (`libs/host/section.py`),
which declares each key as a `Field` carrying the reader, the bound and the
missing-key sentence, and refuses an unknown key from that same list.

### 4.2 Shared servers and launcher

`libs/host/launcher.py` starts the servers a configuration needs and attaches to
those already running. Servers are daemons: a client exiting never stops one,
but the last client out does — and it stops the *machine's* records, not only
the exiting config's endpoints, because a backend another configuration started
is still a daemon with nobody left to stop it. `others_running` counts by
process liveness, so a killed client cannot keep the stack alive. A take-down
that has begun runs to the end: a repeated `Ctrl+C` is swallowed rather than
leaving the stack half stopped.

The lifecycle rules are:

1. **A probe decides whether a server is alive, never a pid.** Pids are
   recycled; records also carry a process start token.
2. **A pid that exists is not necessarily a running process.** A zombie is
   detected by reading its state; a state that cannot be read is not a zombie.
3. **Ready means the expected server answers as itself.** A port that accepts a
   connection is not enough. The probe's endpoint and the child's bind are one
   `ServerSpec` — host, port and HTTP path — so an edit during the start-up
   window cannot leave the probe waiting on an address the child did not take.
4. **Startup is a wave order.** `NEEDS` states which servers must precede which;
   everything in a wave with no unmet dependency starts at once; a server whose
   dependency failed is not attempted and is reported with what it waited for.

On Windows, a child must escape its parent's job with
`CREATE_BREAKAWAY_FROM_JOB`, or a daemon dies with a kill-on-close job owned by
a CI runner or an IDE task host. Startup is reported as it happens: `ensure_all`
is a generator, and the CLI prints each server as it lands.

### 4.3 Agent identity

`claim_agent` holds the exclusive right to run under an agent name for the life
of the client. The claim is taken with a kernel lock the operating system
releases if the holder dies; there is no stale-lock protocol.

- The name alone identifies the claim. It is machine-wide, not per home.
- A second live instance under the same name is refused by name.
- The claim does not partition servers: servers remain shared with every other
  agent.
- `--headless` is recorded in the claim so the agent server can render an
  appropriate system prompt.
- Which data directory a name used previously is not remembered.
- A sanitized name becomes a filename; a name that reduces to nothing is
  refused.

**A post is a role, and the agent takes one for a run.** A profile in
`organization:` is an organization's catalog of posts; a post's description is
the card's and the prompt's, its principal is the post to delegate to, and its
`approvals` maps an action class to `machine` or `human`. `--post coder.dev`
takes post `coder` in profile `dev`; the claim records the pair, so the prompt,
card, roster and approval path all read one binding while the agent's name — its
memory, store and mesh identity — does not change. **No `--post` is classic**:
no charter and no membership. `peer_agent_take_post` and
`peer_agent_leave_post` are the same binding at runtime; the next run sees the
new pair and re-renders the system prompt's charter paragraph.
**Staffing is a fact, not a setting**: `staffing_of` reads the claim and answers
`attended`, `unattended` or `unknown`, and the prompt, card and approval path
share that one reader. **A subagent is not a post**: it takes no post and no
charter, and its system prompt is `system.j2` + the guide + `subagent.j2`.

### 4.4 `status`, `down`, and `logs`

`slife status` reports each server as `running` (with its pid and start time),
`running (external)`, `port held by something else`, or `not running`, and every
A2A broker the configuration names — the remote `a2a_peer_agent:` broker and
the local `a2a_subagent:` broker — one row per address. `--json` gives the same rows
as `servers` and `brokers`, each row's log path, and `warnings` for a
configuration fact that changed what is in force (a guessed WSL networking mode,
an unreadable `SLIFE_LOG_LEVEL`). It
exits 0 only when every server and every broker are usable, and 2 otherwise.

**A record that exists and cannot be read is damage, not `not running`.** The
row fails, naming the record and the repair; `down` refuses to signal past it,
and `live_clients` fails rather than undercounting a client that may still be
using the servers. A *missing* record remains the ordinary first start.

`slife down` stops the servers this configuration names and that this build can
prove it owns, and a broker slife started. It refuses while another live client
uses the servers and returns 2; `--force` stops them anyway and interrupts that
client's in-flight runs.

`slife logs` lists the logs, prints one by name, or prints all under headers;
the name is `status`'s, a server's MCP name, or a model backend's protocol key.
Logs are plain text, appended across restarts and rotated to `<log>.1` at the
next start. The level is INFO unless `SLIFE_LOG_LEVEL` raises it. An external
stdio child writes its own file (`mcp-<name>-<digest>.log`), so its output is
attributable rather than interleaved (§11.7).

### 4.5 Subagents

A subagent is a headless agent attached to its maker: the same loop and tool
catalogue, no window, and no identity of its own beyond the conversation id's
second half. A subagent:

- has the maker's tool set, except that `subagent_create`, `subagent_remove`,
  `peer_agent_take_post` and `peer_agent_leave_post` refuse a subagent caller
  (§4.5.3);
- has its own role-specific system prompt part (`subagent.j2`, appended after
  the guide), its own `subagent.yaml`, and its own stored conversation,
  cabinet, and media directory;
- has no process, no window, and no claim on an agent name; it is unattended in
  §7.7's sense — its runs are never `watched`, `_approve` runs the classic
  branch, and a blocking surface is refused at once; its conversation MAY be
  watched by a terminal (§4.5.6), and watching is a read rather than a window;
- has no independent external identity: it is reached only on the local subagent
  network; tools that speak on another network or login act on the maker's —
  `peer_agent_*` on the maker's remote session, `wechat_*` on the maker's login
  — and what those channels deliver lands in the maker's conversation;
- shares the maker's schedule ledger, because scheduling stays with the agent:
  a schedule tool writes the maker's ledger and every fire is the maker's agent
  task;
- owns the agent tasks it starts and the results of its background calls:
  **whoever calls gets the result back** — a task's answer becomes a run of the
  subagent's own conversation (not its maker's window), and
  `agent_task_list`/`status`/`cancel` address the subagent's own tasks.  A
  background-call result returns to the
  subagent's own conversation the same way, or stays for `check_async` there
  when the run cannot be run;
- runs when something sends it a message;
- is addressed by the second half of a conversation id: `(maker, name)`.

**Why a loop, not a process.** A headless instance costs about 100 MB private
and the fixed machine stack is about 3 GB because servers are shared; the loop
table already exists and is keyed by `(home, agent, subagent)`. The cost of a
subagent plugin would be the transport to it — a new protocol hop for every
message — while a subagent's identity is already the conversation id.

**The record is the membership**: a message addressed to a name with no
`subagent.yaml` — never made, or removed — is refused rather than starting a
conversation that would recreate the directory with no record and block the name
against both tools. After creation it is reached over the local network under
`subagent_*` names: the direct seven (`subagent_send_message`,
`subagent_task_response`, `subagent_continue_task`, `subagent_cancel_task`,
`subagent_list`, `subagent_task_list`, `subagent_broadcast`) and the six group
tools.

A message reaches a subagent the same way one reaches an agent: it is submitted
to the shared agent server's inbox, and a message that arrives while a run is
running is folded into that run at its next iteration boundary. The harness
delivers; whether a member answers is the model's own `group_send_message` call.

#### 4.5.1 Directory and record

Every subagent of `jack` lives under `agents/jack/subagents/<name>/`, with its
conversation (`messages.db`), its record (`subagent.yaml`), and its own `cabinet/`
and `media/` there. A subagent has no external identity of its own.

The container level is deliberate: `agents/jack/cabinet`, `agents/jack/media`,
and `agents/jack/messages.db` belong to the maker, so a subagent named `cabinet`
would otherwise collide with the maker's own directory. `subagent.yaml` records
the model, the role, and when it was made. **A record this build cannot read is
damage, not the defaults**: the list marks the entry `unreadable` with the
record's path, and a transcript or a run on that subagent fails naming it. The
file is deleted with the directory. The configuration file holds only
machine-wide facts: how many subagents a maker may have, and where the local
network meets.

#### 4.5.2 Role

- **`role`** is a word included in the subagent's prompt. Its system prompt is
  the base `system.j2` and the guide with the shipped `subagent.j2` appended,
  because a subagent must be told what it is, whose it is, and where its work
  comes from. That section states the unattended fact too — nobody is watching
  and there is no one to ask — as a headless agent's prompt does (§10.5).

#### 4.5.3 One level only

A subagent MUST NOT create or remove a subagent. `subagent_create` and
`subagent_remove` are refused when the caller is itself a subagent: the local
network holds a place for the maker's own subagents and nothing holds a place
for a level below them.

**A subagent is not a post, so it cannot bind one.** `peer_agent_take_post` and
`peer_agent_leave_post` are refused when the caller is a subagent: a post is the
maker's run role, and on the remote network `speaker` already collapses a
subagent's call to its maker — the pair is read before that collapse, so a
worker's run cannot rewrite the maker's claim, prompt, card or approval rules.

#### 4.5.4 Removal

`subagent_remove` performs, in order: tell the local network to release the
subagent's place; stop the subagent's loop; delete its directory.

**The claim is the conversation table's, taken before the first step**: a
message or a second `subagent_create` that names the subagent while its
directory is being deleted is refused by the table, never raced against the
delete.

Releasing the place also withdraws every task around the member, in both
directions. Each open send *to* it is recorded `cancelled`; each task it *sent*
lives in the receiver's inbound table, so it is settled `cancelled` there and
the receiver's model is told. A `pending` row would name work whose member no
longer exists.

If the network notification cannot be made, the subagent is left unchanged.
Removal is a forced cleanup whether the member is idle or mid-run. Releasing
the place is what **interrupts a run**: a subagent has no window, so its run
is the member call that process made, and dropping the session cancels it; a
run that interrupt does not reach is interrupted by cancelling its own handler.
Removing an agent removes its subagents, because they are directories underneath
it.

#### 4.5.5 Local network

The local network is configured under `a2a_subagent:`: its broker's `provider`,
`host` and `port` are required, and `org` is the mesh namespace.

- Its broker is the local one. An `a2a_peer_agent:` section with no broker keys
  uses the same address, because a machine meets both networks somewhere.
- The namespace is `{org}/{unit}` and the unit is always the agent's name. The
  code sets it; a file that writes `unit:` is refused, because a unit that was
  not the agent's name would merge two agents' subagents into one MQTT identity.
- `org` defaults to `subagent` and MAY be overridden to group meshes.

A subagent's place on the network is held by the local network's process. A
message to a subagent becomes a run in the subagent's own conversation, wearing
`Agent(<name>)>` — the sender is the maker — while an answer from a sibling
wears `Subagent(<name>)>`. The subagent's answer is drawn on the maker's terminal
as `Subagent(<name>)>` and reaches the maker as a message in the maker's own
conversation. A run that ends in prose is not a reply: the model's own
`subagent_send_message` or `task_response` call is the only way out. The first
roster read after a start connects the caller's place before reporting; a
refused connection is reported as the tool's `error`, not raised.

**A withdrawal is a message, on both networks.** `subagent_cancel_task` settles
the task as cancelled where the withdrawal is accepted — the sender is told
`cancelled`, and a later `task_response` for the id is refused — and hands the
member's model the same `cancel_task` marker a peer's model gets: the task was
withdrawn, it may stop working on it, and it owes no response. Nothing cancels
the member's run. A run is not a task: one run can fold in several tasks'
messages, a task can outlive the run that started it, and only the model knows
which of them it is working on.

#### 4.5.6 Watching a conversation

A terminal can watch a subagent's conversation without becoming its window. The
agent server exposes two read-only management tools:

- `subagents(agent)` lists the maker's subagent directories with the model and
  role read from each `subagent.yaml`; it reads the filesystem, not the roster,
  because the roster connects the mesh and wakes members.
- `watch(agent, subagent)` is a held-open call. Its first progress frame is a
  snapshot of the stored conversation — `transcript`'s own read, so history
  ends at the same place for a watcher and a restarted window. A run in flight is replayed
  from a `RunStarted` frame followed by the events already produced; live run
  events follow. A run whose record is still being written is waited out
  before that decision. A cancelled call is the detach. When the subagent is
  removed, the last frame is `Closed` and the call returns.

Watching is a read: it starts no run, chooses no context, spends no model call,
and never answers an approval request. The watched run remains unattended
(`watched=false`). A display that falls behind loses frames; the run never waits
for it.

**An agent task is watched through the same vocabulary** (§9.3), from the task
server's own held-open `watch(name)` tool. A task stores no runs, so its first
frame is an empty `Snapshot` carrying the agent's plan; `TaskBrief` follows with
the description, then the one run's events, then `Closed` when it stops. A task
that has already stopped is answered with the brief, its final status and the
sentence its ending carried; a name the registry no longer holds is a refusal.
Both servers keep their taps and watchers in `libs/agent/watchhub.py`, so the
join-mid-run race is one implementation.

The dashboard's Subagents and Agent tasks sections offer the agent's subagents
and every agent task the agent-task server still holds, and choosing one opens
the watch screen (§10.2.1). A task is listed under the conversation that
started it, so the window — the agent's own conversation — lists the agent's
tasks; a subagent's task belongs to the subagent's conversation (§9.3).
Watching a task starts no run and does not make it `finished` — the answer
still reaches the conversation that asked for it.

## 5. Run execution

### 5.1 Loop contract

A run is: send the conversation to a model; stream the response; run the tools
it requested; append the results; repeat until the model answers without
requesting a tool. `libs/agent/loop.py` implements the algorithm;
`plugins/agent/` owns the conversations it runs in — `core.py` the loops table
and the run, `state.py` the conversation and its runs, `recording.py` the
write, `model_tools.py` the model config, and `membership.py` the subagents.

`AgentLoop` is built with a **backend** with one streaming method and a
**registry** of tools, refreshed by a callback before every model call.
`AgentLoop.run(messages, observer, auto=…)` receives the messages to run on, an
**observer** that may drop, delay, or coalesce display events without affecting
the conversation, and optionally the harness's `auto` callback, which names a
tool the harness wants called at an iteration boundary.

**One loop, many runs; one continuous context.** A conversation is one resident
loop task per key. Each submission is a run over the same continuous message
stream; **the selected `input` policy decides how an input and an answer are
written into it** (§5.5):

* `as_tool_pairs` writes them as harness tool pairs with
  nothing folded: the harness calls `_check_new_input` so the user's message
  enters the context as that tool's result (the mirror pair assistant(tool_call)
  + tool(result)), the model works with ordinary tool pairs, and the run's final
  assistant message enters the context as the result of `_check_new_answer`.
  Failure and interruption close the run the same way with a
  `[RUN-FAILED:…]`/`[RUN-INTERRUPTED:…]` note as that result. The fixed opening
  user message (`templates/user.j2`) is the conversation's only `user` message
  and states the loop protocol — input via `_check_new_input`, the recorded
  final reply via `_check_new_answer`, the `[RUN-PROMPT:{…}]` lead carrying the
  current time (`now`) and `plan`, and the failure notes. An agent task reads
  the template's task variant: one task run whose input is the task description
  delivered once and whose final reply is the task result.
* `basic` folds nothing: every channel input (the run's own input and a
  mid-run cut-in alike) is a `user` message carrying its channel, with the
  run's own input also carrying the `[RUN-PROMPT:{…}]` lead; a run's final
  answer is the plain assistant message, and a failed or interrupted run closes
  as a plain assistant note. No `user.j2` opening is added and
  `_check_new_input` / `_check_new_answer` are neither served nor required.

**`messages.db` is strategy-agnostic.** Rows hold native LLM messages whichever
`input` policy wrote them, and a policy switch is a restart only: the saved
rows are never rewritten. The loop's model projection puts each saved
(`mid`-carrying) block through the selected policy's `restored_messages` —
`basic` unwraps `as_tool_pairs` harness pairs into plain `user`/assistant
messages, `as_tool_pairs` folds `basic` plain messages into input/answer pairs
(deterministic call ids derived from the row id, so the request prefix stays
stable) — while the fixed head and the running run's own messages pass
through. A conversation therefore restores and continues under either
strategy, in either direction, and can switch back and forth on the same
`messages.db`.

**Every delivered input calls the `messages.live_context` policy's selection**
(as the harness pair or the `user` message lands), so a mid-run cut-in also
re-runs the durable context decision — except a background result's delivery
(on the policy's `exclude_channels`; default `async-tool`, `agent-task`), which
is a one-shot result rather than new input and leaves the boundary's selection
standing (§5.5). Under both strategies the context is one
continuous sequence of messages — there is no turn boundary and no session; the
input policy only chooses the message shape. **The system prompt is stacked by
`system.j2`**: the identity line (a terminal agent only for an agent's own
conversation; a subagent is not one); `agent.j2` for an agent's own
conversation (post, principal, approval levels, staffing, the unattended reply
routing); the guide (`guide.j2`, rendered for the selected policies and the
home's configured sources); `subagent.j2` for a subagent's conversation
(whose subagent, role, unattended reply tools); and `agent_task.j2` last for a
task run (one background task as the conversation it stands in for, final reply
is the task result, explicit override of the maker prompt's reply routing, one
run, no `_async` or nested task). A task run's input is
`agent_task_user.j2` — the task's name and description — delivered as the task's
`_check_new_input` result under `as_tool_pairs`, or as its `user` message under
`basic`; the `user.j2` opening message is the task variant for a task run.
Messages are persisted one row per message in
`messages.db`; a run is saved as its rows in one transaction, and an interrupted
run keeps every message it had already produced.
The agent server's observer (and an agent task's watcher publisher) coalesces
consecutive text and thinking deltas over `pacing.delta_coalesce`: the leading
delta of a run goes out at once, the rest leave merged, and any other event
flushes what is held before it.

The loop is a pure function over a message list. It owns no conversation,
socket, or clock. The compaction threshold is the `messages.live_context`
surface's shared `compact_at`; it is read when the conversation starts — the
same moment its model and system prompt are read — so an edit reaches the next
conversation, not one already running under the old value. The
`messages.live_context` policy owns the message keep-list: the selection after
each delivered input (except a background result's channel; §5.5) and the
compaction when the threshold is reached.
There is no iteration cap: a run ends when the model stops requesting
tools.

A tool that fails is a result, not an exception. `ToolRegistry.execute` answers
`(text, ok)` and never raises: a peer's refusal, a dead transport and a tool that
threw all come back as `ok=False` with text the model can act on. What ends the
run is a failure outside that contract — a tool list that cannot be refreshed
before a model call, or a model call that failed.

**A message with no readable role is damage, not a guess.** The neutral message
reader refuses it (`UnreadableMessage`) and the run fails: the four roles are
the contract every provider accepts, and inferring one would put words in the
person's mouth or make the model the author of something it did not say. A
stored body with the same damage fails at the row instead (§8.1).

**The context compaction is a view, not an edit.** The loop is handed a `present`
callback with the list it advances; the model is sent `present(messages)` and
the record is `messages`. `_context_trim` (§5.3) is called by the harness when
the last call's `total_tokens` crosses the `messages.live_context` surface's
shared `compact_at` of the conversation's **prompt budget** — the model's window
minus the completion request it carries (`max_tokens`), because a provider
counts both against one window — or by the model itself. A compaction that dropped something leaves the
automated pass live; one that kept everything or failed stops it for that run
(`Loop.compact_hold`), and a later successful call resumes it. The message rows
and the store never see the view; the next run starts from the full list
(§5.5).

**A final model call that answers with no text and no tool call is a failed
run.** A provider can legitimately stop without saying anything, but that
result has the same shape as a call that produced nothing, and the run's
product is its answer. An empty answer — whitespace alone is none — is a
failure, not a verdict (Appendix C). The loop decides this, because it is the
one place that knows the call ended the run.

### 5.2 Harness additions

`libs/harness/` contains what the harness — the system, as distinct from the
model or the person — adds to a conversation. Four mechanisms share one rule:
what the harness adds is a marked address, never a claim of its own.

#### 5.2.1 Markers

`markers.py` defines `[Name:{…}]` as a prefix on a delivered message. A marker is
content: it is stored with the message and travels into the transcript, and it
is stripped for display by the reader that knows the vocabulary. A producer and
its reader share one spelling, from `libs/plugin/vocabulary.py`. Capitals mark a
harness annotation, never the conversation's own words.

#### 5.2.2 Hand-over

`handover.py` provides `hand_over`, which puts a message into an agent's
conversation through the window showing it; `note_to_window`, which draws a
harness line without creating a run; and `submit_to`, which classifies a
delivery answer as **written**, **refused**, or **unknown**:

- a **refusal** proves nothing was written and may be retried;
- an **unknown** may already have landed and must not be repeated;
- a message that cannot be handed over is a `DeliveryFailed` and is reported as
  an error, because those words were the only answer available to the sender.

#### 5.2.3 Background calls

`_async: true` on a tool call runs it in the background and returns a task id to
the model. The result is delivered back into the conversation as a message. The
call is over when its status is final; delivery is a separate fact
(`Task.delivered`). **A one-run loop refuses the mode**: a task has no later
run to receive the result, and its `check_async` is another process's, so the
call is answered with the correction instead of being stranded.

**A task id is not a capability.** Each task records the conversation it was
scheduled in, and `check_async`/`cancel_async` answer only inside it: an id from
another conversation is refused exactly as an unknown one, so the refusal cannot
confirm that the id exists. A task scheduled outside any conversation — a test,
a worker — is readable by any caller.

The dashboard reads the table and cancels through two management tools on the
agent server, beside `transcript`/`reset`: `async_tasks(agent)` lists every
task the current home holds for the agent across its conversations (running
first; unscoped tasks are not listed), and `cancel_async_task(agent, task_id)`
looks the task up in that listing and calls `cancel_async` under the task's own
scope. The cancellation hand-back is therefore the model's own cancellation
message.

#### 5.2.4 Dumps

A tool result too large for the conversation is stored whole as a `dump` row in
the cabinet, keyed by the tool call id. The conversation carries a fixed
**window** of it within the selected `messages.tool_result` policy's `bytes`:
`keep_head_tail_dump` keeps the head and the tail and omits the middle,
`keep_head_dump` keeps the head alone. The marker in front of the window names
the call, the file's byte size, and its path relative to the data directory, so
moving the home does not invalidate the marker. The size is one `stat` of the
file the cabinet wrote; the marker counts no lines and no characters.

The two ends share the bytes the address leaves **evenly**: each is the
largest prefix or suffix of the tool's own text whose UTF-8 bytes fit its half,
and a bracketed line between them names how many characters were omitted. The
sentence names both kept lengths, so the character offset of each end is known.
The head-only kind is the same rule with the whole content budget on the prefix.

**The bound is bytes, not tokens.** It is a size cap on one result, not a token
accounting of the conversation; the selected `messages.live_context` policy's `ceiling` is
the token guard. Bytes cost one expression to measure and track text volume
across scripts better than characters do; the readers' addresses stay
characters.

The kept head and tail are exact slices of the tool's own text, so nothing is
rewritten. `dump_read` reads the rest by line or by character and `dump_grep`
finds text in it, answering both addresses (§8.3).

**Why not a model call.** A model asked which lines matter is a second model
call for every oversized result, carrying the result and the conversation; its
input can itself be larger than the context it was meant to protect. A fixed
window costs one measurement and cannot overflow.

**Why 32 KiB.** On the 2026-10 message log (349 results), the largest result was
5,284 tokens — roughly 20 KB — so a 32 KiB window shortened none, while a 16 KiB
window would have shortened some. The case the mechanism exists for is a tool
bound to be long, such as a 10,000-word essay.

A non-text result gets the same treatment: the window tells a model what it is,
and the readers are bounded.

The harness reaches the cabinet directly for `dump_save`, because that tool
carries no audience mark; the model's routes back are `dump_read` and
`dump_grep`.

**An agent task dumps the same way.** A task stands in for the conversation
that started it — the agent's own or one of its subagents' — and its cabinet is
that conversation's: an over-budget result is written there whole, and the
task's own run carries the same `[DUMP:…]` address, readable with `dump_read`
and `dump_grep`. The task records no messages, so the marker lives only in its
own run; the cabinet keeps the file after it, as it keeps a run's images.

#### 5.2.5 Fallbacks

No step in this path has a fallback registered in Appendix C. Keeping the
output, writing it, and building the window MUST succeed, and each fails the run
loudly if it does not: a conversation carrying a marker whose file is not there
has given up the bound and broken the address while looking like success.

#### 5.2.6 The plan

A conversation has one plan: a list the model writes whole through `plan_write`,
each item one line of text and one of `pending`, `active`, `done` or `blocked`.
The last successful write is the plan; an empty list clears it; there are no
ids and no transition rules. The file is `plan.yaml` in the conversation's own
directory, written atomically; an empty write removes it, and `reset` removes
it with the conversation's context (§5.5). A missing file is no plan; an
unreadable one fails the run and names the path.

The plan is not a run and is not in the context store. Before every run the
agent server reads it and adds it to the `[RUN-PROMPT:{…}]` lead, which is
removed before the run is saved and re-derived from the file every run: a
rebuild chooses messages and never decides about the plan, and the prompt cache's
prefix is untouched. A task sees the same plan: it reads the conversation's
file, though its context is a clone (§9.3).

The harness stores, validates, replays and draws; it never derives a status,
maps a tool call to an item, or marks one stale. The status is the model's
claim. The window's strip is §10.2's; a watcher receives the plan in its
`Snapshot` and from the same run events.

### 5.3 Harness tool pairs

Some things the harness must say as the model, because a provider accepts them
only as tool calls: the selected `input` policy's `_check_new_input` when a user
message is delivered and `_check_new_answer` when a run's final answer is
recorded (or the run ends with a `[RUN-FAILED:…]`/`[RUN-INTERRUPTED:…]` note)
under `as_tool_pairs`, and the selected `messages.live_context` policy's
`_context_select` and `_context_trim` under either input policy. Each is an
ordinary declared tool whose calls the harness writes into the conversation.
`_check_new_input` and `_check_new_answer` belong to the `as_tool_pairs`
definition and are absent under `basic`: there the same moments are plain `user`
and assistant messages and the pair is neither registered nor listed. Every
delivered input calls the policy's selection, under either input policy —
except a delivery that is a result or notice rather than new input: on a
`exclude_channels` channel (`message_granularity`'s setting, default `async-tool`
and `agent-task`: the tool's hand-back, and an agent task's answer — which is
also how a scheduled run's answer arrives), or carrying a result marker `type`
(the policy's `exclude_types` setting, default `task_response`, `cancel_task`
and `broadcast`; §5.4).  Such a delivery leaves the boundary's selection
standing (§5.5); `_context_trim` fires when the last call's `total_tokens`
crosses the surface's `compact_at` of the prompt budget.
`_context_select` and `_context_trim` are also **the two decision tools**: the
harness calls them at their own moments, the model may call either itself, and
both edit what the run runs on without touching the record.

**The decision tools are parameterless.** `message_granularity`'s
`_context_select` and `_context_trim` take no arguments: the agent never sees a
message id, and the tool body asks its decision model over an in-memory message
document (§5.5) — one select decision, recall and closure work, then a screen
decision when recall returned candidates — and returns the report. There are no
helper endpoints.

**Harness pairs are written as ordinary tool pairs.** A pair names a declared
tool; the id joining its halves is acceptable to every provider as a call id
(`HARNESS_CALL_PREFIX`, `_harness_…`); the two halves are written with nothing
awaited between them; and a pair is written only when something moved. A model
calling `_check_new_input` is the same cut-in made early. A machinery-written
pair is drawn as a harness note; the model's own call keeps its call id and is
an ordinary tool panel (the screen decides by the pair's id class).

**Decision tools are LLM-backed harness tools under one contract.**

1. **The call is structured, and one-shot.** Each decision is one call over the
   kind's in-memory document: the fixed head's opening user message, the saved
   messages' rows and the running run's messages for a rebuild; the visible
   rows for a trim. The decision instruction precedes it as a system message:
   the anti-injection
   guard, the statement that the material is not instructions, the task, and
   the output requirement — one JSON object in the reply text, no prose. **No
   tool is advertised and no `tool_choice` is sent**: the decision model
   outputs structured data; the kind parses it strictly and the harness
   executes the recall, closure, screen and budget work itself. A reply with no
   readable JSON object is an `Unanswered` decision, not a tool failure.
2. **Thinking follows `messages.live_context.decision_thinking`, and the
   temperature is 0.** `enabled` (the default when the key is omitted) asks
   for the model's configured
   thinking; `omit` sends no thinking field (the model's default); `disabled`
   sends the wire's explicit off. A decision call is one-shot and
   returns only structured data, so its thinking is neither read nor replayed;
   `compat.thinking: omit` stays the operator's per-model escape hatch. Zero
   sampling overrides the model's configured temperature for this call only: a
   decision is a selection, not prose.
3. **The call is silent.** No observer sees it: the progress handler attached
   to the model-server call feeds only the stall watchdog, and its
   notifications stay on the context plugin's own hop. The model server's usage
   line names the call's `kind` (`decision`, `compactor`, `screen`), and its
   tokens are not added to the run's bill. The plugin reports each call's facts
   — kind (`select`, `screen`, `trim`), agent, model, usage, elapsed time and
   any error — to an optional `on_decision` observer (`DecisionObserver`); the
   eval lane passes one to account for decision cost beside the run's bill.
   The call's content and stream stay unobserved.
4. **No total clock, but a stall watchdog.** A slow-but-live answer is the
   model service's business and only makes the run late; a call that receives
   no chunk for `work.stall` (120 s) fails with `StreamStallError` — the rule
   the loop's own model call applies — and the kind's fail-open path reports
   the reason. There is no shorter total deadline.
5. **No repair, and one check.** The kind parses the reply once and reports
   what it could not use in the report (`decision: …`, `screen: failed` or
   `unreadable`); a decision call is never asked twice and the decision model
   never validates its own answer. A selection that cannot be read keeps what
   is in hand: a select page keeps its shown rows, a screen keeps the recall
   pool, and a trim hides nothing (Appendix C).

### 5.4 Channels and delivery

A message that arrives from anywhere other than this terminal becomes a run, and
the run records where it came in.

| Channel | Source | Drawn as | Marker |
|---|---|---|---|
| `tui` | The person, in this window | `You>` | none |
| `wechat` | A WeChat login | `Wechat>` | `[Wechat:{…}]` |
| `peer_agent:<peer>` | A peer agent | `PeerAgent(<peer>)>` | `[PeerAgent:{…}]` |
| `peer_agent_group:<group>:<sender>` | A message in a peer group | `PeerAgentGroup(<sender>@<group>)>` | `[PeerAgentGroup:{…}]` |
| `agent:<name>` | The agent, in one of its subagents' conversations | `Agent(<name>)>` | `[Agent:{…}]` |
| `subagent:<name>` | One of this agent's subagents | `Subagent(<name>)>` | `[Subagent:{…}]` |
| `subagent_group:<group>:<sender>` | A message in a local subagent group | `SubagentGroup(<sender>@<group>)>` | `[SubagentGroup:{…}]` |
| `agent-task:<name>` | A background run's answer | `AsyncTask(<name>)>` | `[AgentTaskResult:{…}]` |
| `async-tool:<name>` | A background tool call's result | `AsyncTool(<name>)>` | `[AgentToolResult:{…}]` |

The channel is recorded, so the marker belongs to the channel, the displayed line
wears the channel's name, and a rebuilt conversation still says where each
message came from. The channel is an address (`agent-task:research`); the
displayed line says who answered (`AsyncTask(research)>`). The prefix is decided
in one function (`tui/widgets.py:channel_prefix`), used by both the live prompt
and the rebuild.

**An A2A message's marker `type` says whether it is new input.** Every message
a peer or subagent hands over opens with `[PeerAgent:{…}]`, `[Agent:{…}]` or
`[Subagent:{…}]` — a group message with its own group marker — carrying a
`type`. Ordinary messages (`message`, `group_message`) and task messages
(`task_request`, `task_input` — a continuation, and also how a paused task's
question arrives — and `approval`) are new input: folded into a running run
they re-run the context selection. A task's result (`task_response`, including
the unreachable/acknowledged notices), a withdrawal (`cancel_task`) and a
fire-and-forget event (`broadcast`) are results or notices, not input, and do
not (§5.5).

The local network has **two kinds of speaker**, so it has two channel words. A
subagent's conversation is entered by the agent that made it and by a sibling;
`agent:<name>` says the first and `subagent:<name>` the second. The sender's kind
is the word, not the receiver's. Group messages on either network wear their own
channel word and marker (§9.2, rule 13).

A channel that delivers a message owes the conversation a **whole run**, not a
prompt. A channel that cannot reach a conversation says so and stops; it does not
try a second route. An injected message can jump the queue: what the person
types, what another channel hands to that window, and what a headless window's
input carries are all submitted to the conversation the moment the words arrive.
The window draws the message inside the running run — as a harness note under
`as_tool_pairs`, as the `user` bubble its row will show under `basic` — without
closing the run the answer is still being streamed in. There is one queue: the
agent server's inbox.

**A message folded into a run is delivered by it once its words are written.**
If that run then ends without an answer — cancelled before its final answer, or
failed — the cut-in pair is still in its record, so its caller is answered as
injected with no text. A cancellation in the run's closing reports is not that
ending: the answer is already in the conversation and the loop holds its result,
so the folded caller is given it even though the caller who cancelled is not.
Running it again would put the same prompt in the conversation twice and have
the model answer it twice. A take whose words were never written — the fit
failed, the interruption landed before the append, or the call was cut before it
answered so the batch wrote `INTERRUPTED` — is not a delivery: its caller still
owes itself a run and runs it. The commit takes a count for exactly that
reason; it marks only the takes whose words are in the conversation. A refused
record, whose messages are rolled back, leaves the message owing itself a run
the same way.

### 5.5 Context decision and memory selection

The agent server owns one loop per conversation key, created on first use. The
model and system prompt are **properties of that loop**, read when it is
created; a run snapshots them when it starts, so `model_switch` moves the
conversation for its next run, never the one in flight. **The model facts are
one snapshot** — the reference, the three facts that reach the provider, the
prompt window and the image capability — and the run's backend, record,
compaction window and image gate all read it, so a switch in the gap between the
snapshot and the backend opening cannot split them across two models.
Everything else — the tool list, the decision's parameters, the timeout — is
re-read per call.

Each run, the context plugin answers one question: what will this run run on?

1. **`restore`**, when a conversation starts: it replays the kept messages named
   by the stored live-context list from their rows, in order, after the fixed
   head. Missing or unreadable message rows are reported as damage, not read as
   a shorter context (§8.1).
2. **`_context_select`**, after every delivered input (the run's first input
   and every mid-run cut-in, through `_check_new_input` under `as_tool_pairs`
   or as a `user` message under `basic`), except a result or notice delivery —
   on the policy's `exclude_channels` (default `async-tool`, `agent-task`) or
   carrying a result marker `type` (the policy's `exclude_types`, default
   `task_response`, `cancel_task`, `broadcast`) — and whenever the model calls
   it itself. The tool is parameterless: its body asks the decision model
   inside the context plugin and adopts the returned keep-list. The decision
   reads an in-memory message document — the fixed head's opening user message,
   the saved messages and the running run's messages (`cur.N`) — and answers two
   halves for the current work: `keep` (the message ids to keep, `[]` for none)
   and `recall` (what
   earlier messages to look for). The running run's messages are carried
   verbatim and never appear in the persisted keep-list. The decision sees the
   last call's size against the prompt budget through `context_usage`.

The conversation is one continuous stream of message rows with no turn
boundary and no session: a delivered input, the model's tool calls and results,
and the answer are rows in one sequence.

**The flow is the selected kind's runtime; the host only transports.**
`slife.libs.live_context.contract.MessagesRuntime` is the seam one kind
implements (one object per kind, two halves in the same package): the live
state codec and view (`fresh_state`, `initial_state`, `encode_state`,
`decode_state`, `new_run`, `on_run_saved`, `opening`, `set_opening`,
`state_messages`, `present`, `live_id`), the agent-side run calls (`restore`,
`input_delivered`, `boundary_call`, `trim_call`, `apply_tool`) and the
store-side pipeline (`store_restore`, `store_rebuild`, `store_trim`,
`decision_call`, `replay_event`). Hosts resolve it from `policy.kind` through
`registry.kind_runtime` and import no kind package: the context plugin
dispatches its `restore`/`rebuild`/`trim` endpoints to it, the agent server and
an agent task call its agent-side half with an `AgentContext` (state, messages,
identity, model, window, `compact_at`, context tokens and `transport`), the run
runtime is the transport (`context_tool`), and `slife.lab.replay` asks it to
replay an event. The live state is one runtime-owned object on
`Loop`/`TaskRun` (`live_state`), never a field shared code reads: the kind's
codec encodes it (`{"kept": [...]}`), and the store keeps that opaque JSON
(§8.1). A policy edit or switch takes effect on restart.

The automatic path calls `_context_select` under §5.3's contract: once when a
run opens and again after every delivered input — the run's own input and each
mid-run cut-in, delivered through `_check_new_input` under `as_tool_pairs` or
as a `user` message under `basic` (`input_delivered` clears the rebuilt flag;
the next boundary asks for the tool). A delivery on a background result's
channel (the policy's `exclude_channels`, default `async-tool` and `agent-task`)
or carrying a result marker `type` (the policy's `exclude_types`, default
`task_response`, `cancel_task` and `broadcast`) leaves the flag set, so a
one-shot result folded into a running run does not re-run the selection; a
result that arrives with no run active opens a run of its own, and that run's
opening boundary selects as every run does. The
decision call's thinking follows `messages.live_context.decision_thinking`, its
temperature is zero, and it is silent (§5.3).

**The message-granularity kind.** The context is a keep-list of
saved message rows; the selection unit is one message.

**State and addresses.** The live state holds `kept` — the ordered saved
message ids, persisted as `{"kept": [message_id, ...]}` under
`context.message_ids` — plus the run-scoped fields `hidden`, `compact_hold`,
`rebuilt`, `run_opening` and `trimmed_usage`, which are never persisted.
`new_run` resets the run-scoped fields; `on_run_saved` appends the saved run's
message ids, in order, to `kept`. A saved message's address is its row id as a
string; a message of the running run is `cur.{index}` from the run's opening
(`cur.0` is the opening); the fixed head (system prompt and the fixed opening
user message) is not a row. The agent never sees a message id: the harness
tools are parameterless and the decision model reads the document. A stored
state that is not `{"kept": [int, ...]}` is refused rather than coerced.

**Document and paging.** A decision reads an in-memory message document, never
a file and never the agent's message array: a header and one JSON row per
message with `id`, `role`, `kind`, `tokens`, `text`, and `fixed: true` on a
fixed row. The header repeats on every page and carries the fixed head's
opening user message (never the system prompt: it is fixed, never selectable,
and counted only in the budget), the last measured usage and the message budget
line, and the in-hand counts (saved messages apart from the current run's).
Rows are packed in full text under the decision input budget (`prompt_window −
instruction − decision_output −
header`); a single message over the page budget splits into numbered `part:
"i/n"` rows carrying the same id, so every character reaches the decision
model. Only the page holding a `cur.*` row asks `recall` (the last page when no
`cur.*` row is present).

**Rebuild.** `_context_select` runs the same pipeline for every call:

1. **First keep.** Every page is one one-shot decision call (role `select`,
   template `select.j2`) answering `{"keep": [...], "recall": {...}|null}`; the
   keep-lists combine. A message not listed is left out and `[]` keeps none of
   the rows shown. Unknown ids are ignored and logged; a non-empty keep-list
   naming no message shown keeps that page whole and records the `decision`
   note. A page whose decision failed or was unreadable also keeps its shown
   rows (fail-open). The first keep is closed for legality with the running
   messages forced.
2. **Recall.** When a recall condition was asked, it runs over the message log
   with every saved message in hand excluded. `sentences` are read by meaning
   (each embedded on its own; a message keeps its best similarity), `query` is
   the keyword leg's AND and the meaning query when no sentence is given, and
   `since`/`until`/`anchor` select a period (time-ordered from `newest` or
   `oldest` when no question is asked; `anchor` is ignored with a question).
   The legs are fused by weighted RRF (k=60, the surface's `keyword_weight` on
   the keyword leg), each leg retrieving `recall_page_limit` candidates; the union passes
   through `min_similarity` (candidates with no measured similarity are
   exempt) and then, when the embedder names a `rerank_model`, through the
   cross-encoder (`rerank_min_score`) in ranked order. The surviving messages,
   plus their tool-exchange partners so closure can keep an exchange whole, are
   the recalled rows. Recall has no budget control of its own.
3. **Screen.** When anything was recalled, one more internal decision call per
   page (role `screen`, template `screen.j2`) answers a keep-list over the
   **complete rows in priority order**: the first keep's rows first, then the
   recalled rows in hit-rank order. Its answer is authoritative — the first
   keep is not merged with it — and `[]` keeps none of the saved rows. A failed
   or unreadable screen (or a non-empty keep-list naming no shown message)
   falls back to keeping the whole recall pool and records `screen: failed` or
   `unreadable`. Without recalled rows the first keep is the final candidate.
4. **Closure and budget trim.** `close` adds every member of a tool exchange
   when any member is kept (harness pairs included) and always keeps the fixed
   rows (the running run's opening `cur.0` and the view's last message); a
   historical closing answer is selectable. Kept rows are grouped into atoms —
   the closure components, one tool exchange each — and while their estimated
   tokens exceed **the message budget** `int(prompt_window × ceiling) − (fixed
   head tokens + running tail tokens)` the earliest atom holding no fixed row is
   dropped whole; fixed atoms are never dropped and the trim stops rather than
   refusing when fixed rows alone exceed the budget. The model's keep-list is a
   preference; the budget is the harness's bound.
5. **Render and publish.** `render_kept` rebuilds the list as the fixed head
   plus the final kept rows in time order plus the running run's carried tail.
   The new state `{"kept": final_ids}` is published to the store when the call
   publishes (a task's rebuild is private), and the view is rebuilt
   (`ContextRebuilt`) when the list changed or the run had hidden messages. The
   model-facing report names its units: `kept K/M message(s) in hand (+R
   running fixed), recalled T message(s) from O outside, screen kept S/N
   message(s), final keep F message(s), estimated message tokens ~N (P%)`, with
   notes `(rerank …)`, `(screen …)`, `(budget trimmed N message(s))` and
   `(decision: …)` when they apply.

**Trace and logs.** With trace enabled each rebuild writes one JSONL event
(`v: 2`) under `trace.path`: policy name and kind, settings, surface settings
(`keyword_weight`), `prompt_window`,
`context_tokens`, model, `in_hand` ids (`cur.N` for the running run), `outside`,
`carried`, `pages`/`screen_pages`, `head_tokens`/`carried_tokens`/`base_cost`/
`budget`, the first keep, the recall condition and funnel (ranked, gated,
reranked, order, kept), the recalled ids, the screen status and offered/kept
ids, `pre_trim`, `final`, `trimmed`, `tokens` and `changed`. Without trace the
server log records `message_select_decided`, `message_recall_funnel`,
`message_screen_decided` and `recall_rebuilt` with their final counts.

**Transient trim.** `_context_trim` is the view, not an edit. It fires
automatically when the last measured call's `total_tokens` reaches
`prompt_window × compact_at` (with `compact_at > 0`, not already held, a
selectable row visible, and a newer usage figure than the last trim), or when
the model calls it. Its document is the visible rows — the kept saved messages
and the running tail minus this run's `hidden` ids — paged the same way, and
one keep-list per page (role `trim`, template `trim.j2`). Closure applies as
in a rebuild; **no message budget applies** — the view shrinks only by what the
decision leaves out. The rows left out join the run-scoped `hidden` set
(`ViewCompacted`); the message log, the stored live state and the next run's
view are untouched (`new_run` and a rebuild clear `hidden`). A decision that
failed or was unreadable, a keep-list naming no shown message, or a decision
that kept everything drops nothing and sets `compact_hold` for the rest of the
run; a later call that drops something clears it. The report says how many
messages left, that the log keeps every one of them, and the view's
`estimated message tokens ~N (P%)`.

**Nothing is removed.** The live list, the saved rows and the store's
live-context list are the conversation; only `context.message_ids` changes on a
durable rebuild. A `_context_select` or `_context_trim` that cannot be applied
(transport or store failure) is the tool's refusal with the failure state's
words, and the context in hand or the view stays as it was.

**The other two kinds are `model_managed` and `static_window`.** Both keep
the same `{"kept": [...]}` live state and share the codec, save hook, restore
RPC and live-id scheme with `message_granularity` (`KeptRuntime` in the contract);
what differs is the flow. `model_managed` lets the agent own its view:
`_context_view` lists the view (id, role, kind, tokens, preview, prompt window,
projected tokens, hard bound) or sets it to the named ids (tool exchanges stay
whole, saved ids from `message_list`/`message_search` may be named), and
`_context_fit` is the harness's deterministic hard window bound (`fit_at` of the
prompt window) that drops whole earliest atoms before a model call while it
reserves room for its own report pair; there is no decision model, recall,
screen or fixed row. `static_window` is the evaluation baseline: a fixed view
seeded by the case's `context` and grown by each saved run, with no decision
model, recall, screen, closure, trim or harness tool; seeded with the whole
history it is the whole-context condition and seeded with the latest exchanges
the recency-window condition. A live_context kind with a kept-id state sets
`state_type` on `KeptRuntime` and implements `present` plus its own flow; the
policy inherits its tool-name, message-cost and live-id defaults from
`KeptMessagesPolicy`.

**The figure is on demand.** `context_usage` — the fixed harness tool every
kind gets, its name, description and answer in `slife.libs.agent.context`,
served by the agent servers themselves and never a policy's tool — answers the
last measured call's size (the whole request, tool schemas included) and the
`messages.live_context` surface's shared `compact_at` threshold, so the model
decides on the same number the automatic pass will.

**The run running carries a prompt, not a footnote.** `[RUN-PROMPT:{…}]` is
added before the run and removed before it is saved (`without_lead`), so it
never reaches the row or the index. Its payload is a mapping — today `now` and
`plan` — because a per-run fact can grow. The agent, its subagents and an agent
task all carry it. It carries no context figure: the last measured call is the
previous run's, and a rebuild can change the list; the run's own estimate is
`_context_select`'s answer.

**The message renderer is one function** (`render_kept`); two renderers would
drift into two conversations.

**`reset(agent, subagent)` clears the context, not the log.** It is the way out
of a conversation that outgrew the model's window: the window's `Ctrl+N` calls
it. It waits (bounded) for the loop's lock and for an interrupted run's pending
record write, retires the loop (marked removed so a queued message does not run
on it), replaces the stored live state with the selected kind's fresh state
(the context plugin's `forget`) and removes `plan.yaml`. The messages stay in
the message store and `message_list` still finds them; the next message starts
from the system prompt alone. A name being removed is refused by the
conversation table's claim; a name with no subagent record is not a
conversation. A conversation whose loop was reaped or lost to a restart still
has its stored state cleared, and the answer's `reset` says only whether a live
loop was retired.

**Why word-shaped queries.** On the live message log, a sentence-shaped keyword
query fired on 0 of 16 queries; a word-shaped query fired on 10 of 15 and found
the target on 9. The meaning leg found the target in 32 of 32 recall queries,
first in 25. The sentence is therefore a shape the model may use, not one it
must use.

**There is no overall context policy; `context.yaml` is a tree of surfaces.**
Each surface — and, where a surface has them, each sub-surface — defines its
own named policies and selects one with `policy:`; a leaf surface node carries
`policy:` (the selected name) and `policies:` (named definitions, each a `kind`
plus that definition's parameters), and any other key is a sub-surface. **Policy
definitions share no parameters**: a field name two kinds happen to write is
each kind's own. Where a surface has its own settings, they sit beside
`policy:` and `policies:` and apply to whichever policy is selected — today
`messages.live_context` has `compact_at` and `decision_thinking`, and
`tool_schema.tool_load` has `disable_tools` (the test switch: the named tools
are hidden from the model's list, `tool_search`/`tool_list` and the counts, and
refused when loaded or called, whatever their `autoload` or load state says;
the harness tools any defined input / live_context policy writes as pairs
cannot be disabled and the loader refuses such a list). Today `input`
holds the input-folding strategies, `tool_schema` holds `tool_load`, and
`messages` holds `tool_result` and `live_context`.
`context.yaml` is delivered like `slife.yaml`: the installer seeds it (a
changed shipped copy follows the release, the replaced one is kept as
`context-deprecated.yaml`), the sdist ships it, and `load` refuses a home
without one, a missing surface, or a selection its surface does not define.
`load_cached` reads it once per home and keeps it for the process's life.
**A policy switch — or any policy definition or parameter edit — is a restart,
not a hot reload**: the selected policy owns the harness tools the agent server
registers, the context plugin's endpoints and the conversation's live state,
so a running stack keeps the policy it started with; restart slife to apply
the edit. An unknown surface, key, kind or parameter is refused with its
dotted path.

| Surface | Policy | Keys |
|---|---|---|
| `input` | One kind per library package under `slife.libs.input.kinds/<kind>/`; kinds `as_tool_pairs` (inputs and answers are the `_check_new_input` / `_check_new_answer` harness tool pairs, `user.j2` is the only `user` message) and `basic` (no folding: every channel input is a `user` message, answers and failed-run notes are plain assistant messages, no `user.j2` opening, no input/answer harness tools). | No parameters. Both strategies keep the one continuous message stream; they differ only in its message shape, the opening head and the harness tools they own. |
| `tool_schema.tool_load` | One kind per library package under `slife.libs.tool_load.kinds/<kind>/`; kind `autoload_unload` (no new kinds planned). | `threshold` — how many function tools the list may hold before a load evicts the least recently used; `autoload` — names that start loaded and are never evicted or unloadable (the fixed names in `REQUIRED_AUTOLOAD` must be present; the selected `input` policy's and `messages.live_context` policy's own tools are added by the loader from `required_tools()`, and a `_`-prefixed name those policies do not provide is refused). |
| `messages.tool_result` | One kind per library package under `slife.libs.tool_result.kinds/<kind>/`; kinds `keep_head_tail_dump` (keeps the head and the tail within `bytes`, omits the middle, dumps the whole output) and `keep_head_dump` (keeps the head only). | `bytes` — that definition's UTF-8 byte window (default 32768, minimum 2048); each definition holds its own value, and the harness's fitting and the cabinet readers' cap read the selected policy's. |
| `messages.live_context` | One kind per library package under `slife.libs.live_context.kinds/<kind>/`; kinds `message_granularity` (a message keep-list over the conversation's messages), `model_managed` (the agent owns its view through `_context_view` / `_context_fit`) and `static_window` (the evaluation baseline: a fixed view with no decision model or harness tool). | The kind's own settings class and fields (below; `message_granularity` has `ceiling`, `recall_page_limit`, `min_similarity`, `rerank_min_score`, `decision_output`, `exclude_channels` and `exclude_types`; `model_managed` has `fit_at`; `static_window` none), plus the surface-level `compact_at`, `decision_thinking` and `keyword_weight` shared by its policies. |

| Key (in a `messages.live_context` policy definition) | Meaning |
|---|---|
| `kind` | The policy implementation (`slife.libs.live_context.kinds.<kind>`); built-in kinds: `message_granularity`, `model_managed`, `static_window`. |
| `ceiling` | Fraction of the **prompt budget** (`context_window - max_tokens`) the rebuilt kept message set may take: `ceiling × prompt_window − base` (the fixed head and the running tail). The transient trim enforces no budget. |
| `recall_page_limit` | Candidates each leg retrieves; fusion returns their union uncut, and the floors decide membership from there. |
| `min_similarity` | Similarity a measured candidate must reach; keyword hits are exempt. |
| `rerank_min_score` | The cross-encoder score a candidate must reach, 0–1; the default `0.3` drops keyword incidentals, `0.0` keeps everything it returned. |
| `decision_output` | (`message_granularity`) The decision model's answer allowance per page: the per-call `max_tokens` of every decision call, and what paging reserves for the answer out of the page budget. Default `4096` (message-granularity pages hold hundreds of messages). |
| `exclude_channels` | (`message_granularity`) Channel names whose delivery is a one-shot background result, not new input: a delivery on one of them never triggers a boundary selection — folded into a running run or opening a run of its own — and leaves the boundary's selection standing. Each entry matches the channel exactly or as its `name:` prefix; default `[async-tool, agent-task]`. |
| `exclude_types` | (`message_granularity`) `type` values of a leading `[Name:{…}]` marker whose message is a result or notice rather than new input: a delivery carrying one never triggers a boundary selection, mid-run or opening a run, and leaves the boundary's selection standing. Covers the A2A channels (`peer_agent:`, `agent:`, `subagent:`) a task result shares with ordinary messages; default `[task_response, cancel_task, broadcast]`. |

The surface-level key beside `policy:` / `policies:`:

| Key (under `messages.live_context`) | Meaning |
|---|---|
| `compact_at` | Fraction of the prompt budget at which a run compacts its live view; `0` is manual-only. It belongs to the surface, not a policy definition, so it applies to whichever policy is selected and the conversation snapshots it when it starts. |
| `decision_thinking` | How every decision call (`select`, `screen`, `trim`) asks for model thinking: `enabled` asks for the model's configured thinking, `omit` sends no thinking field (the model's default), `disabled` sends the wire's explicit off. `enabled` is the default when the key is omitted. The decision is one-shot and returns only structured data (no prose output), so its thinking is neither read nor replayed. |
| `keyword_weight` | Weighted RRF's weight on the keyword leg of hybrid retrieval; the meaning leg is always 1.0, and `0` removes the keyword leg. `message_search` (the fixed tool) and the rebuild's recall read this one value, whichever policy is selected; the default value is `1.0`. |

**Each surface owns the mechanical half of its policy.** The `input` policy
(`InputPolicy`) owns the conversation's ingress shape: whether a fixed opening
user message exists (`opening_user_message`), which harness tools it owns
(`required_tools`, `model_visible_tools`), whether a delivered input is a tool
call (`input_tool`) or a message of its own, how an input, answer and closing
note are written (`input_messages`, `answer_messages`, `note_messages`), and how
a seeded history exchange is shaped (`history_rows`). The `messages` kind is
the message-granularity keep-list: the policy (`MessagesPolicy`) is the
definition's name, kind and settings, the parameterless harness tool
descriptors it owns, the price of a message (`message_cost`) and the live id
of a running-run message (`live_id`); the kind's runtime (`MessagesRuntime`)
owns the flow — restore, the run boundary, rebuild and the transient trim —
with the document, closure and budget arithmetic beside it in the kind's
package. The decision model's `keep`/`recall`, the screen and the live
selector are the judgement halves. The `tool_load` policy owns the loaded set's
autoload and unload; the `tool_result` policy owns the fitting of an oversized
result. The same kind defined twice under different
names (for example `message_granularity_tight` with a lower ceiling or a
different `rerank_min_score`) gives two selectable, comparable policies — an
experiment is a definition and a one-line selection, not a code change.
The behaviour the rules above describe is `message_granularity`'s — one of
the `messages.live_context` kinds.

**Every surface's kind is one library package**, under
`slife.libs.input.kinds/<kind>/`, `slife.libs.tool_load.kinds/<kind>/`,
`slife.libs.tool_result.kinds/<kind>/` or
`slife.libs.live_context.kinds/<kind>/`, registered lazily by name in its
surface's `registry` (`kind_spec`: its settings class, its definition fields
and its policy builder; the live_context registry adds its runtime factory
`kind_runtime(policy)`). Shared code imports the surface's contract and
registry, never a kind package, and one kind imports only itself — a home
running one kind never imports another kind's package. **A kind owns the tools
it involves**: an `input` kind owns the opening user message and the harness
tools its pairs name (`as_tool_pairs` owns `_check_new_input` and
`_check_new_answer`; `basic` owns none); a `messages.live_context` kind owns
its harness tools (`MessagesPolicy.tools()` names the select and trim tools,
their descriptions and schemas; the agent server registers them by role, and
`required_autoload(policy, input_policy)` is the base list plus both policies'
required names); a `tool_schema.tool_load` kind owns its load/unload tool
descriptors
(`ToolLoadPolicy.tools()`; the hub serves them by role, while `tool_search`
and `tool_list` are its fixed tools); a `messages.tool_result` kind owns its
fitting rule (`window` or `head_tail` in the kind's package; the shared address
and byte measure stay in `slife.libs.harness.dumps`). `context_usage` is not a
kind's tool: it is the fixed usage read in the base `REQUIRED_AUTOLOAD`, served
by the agent servers themselves. The catalogue's model-visible harness set is
the selected `input` policy's `model_visible_tools()` plus the selected
`messages.live_context` policy's (`basic` hides the input pair; it has no
input-pair names to show). The live agent, its subagents, agent tasks and the
eval lane all read the `messages.live_context` surface's shared `compact_at`.
Offline replay (`slife.lab.replay`) asks the policy's kind runtime
(`MessagesRuntime.replay_event`): `message_granularity` re-gates the recorded
recall funnel by `min_similarity` and `rerank_min_score`, takes the recorded
select keep and screen keep as inputs, and recomputes closure, the message
budget (`ceiling × prompt_window − base`) and the budget trim from the stored
rows, so `matches_recorded` compares its replayed final message selection with
the recorded final. The surface's `keyword_weight` and the definition's
`recall_page_limit` shaped the live retrieval, so they are inherited from the
recorded event and a current config that changes them is flagged in its row
rather than silently presented as replayed. The compaction threshold belongs to the live run: replay
records the definitions' and surfaces' settings in provenance and does not
replay a run's compaction. An event recorded by another kind is unreplayable: a
policy replays only an event its own kind recorded.

**One budget, and it is the ceiling's.** The budget applies to the durable
rebuild's saved messages: `int(prompt_window × ceiling) − base`, where `base`
is the estimated tokens of the fixed head and the running run's tail. The
keep-list is a preference and the budget is the harness's bound — over budget,
whole atoms are dropped earliest-first and the report says `budget trimmed N
message(s)`; a fixed atom is never dropped and the trim stops if fixed rows
alone exceed the budget. **The bound is the prompt's, not the window's**: a
provider counts the prompt and the requested completion against one window, so
a budget sized against the full window fills the request past what any call can
send — a 772k selection beside a 384k completion request was a 400 from a
1.05M window. `min_similarity` and `rerank_min_score`
are floors whose scale belongs to the model in use (bge-m3 scores unrelated
same-domain text near 0.5), calibrated per home; the default 0.52 and 0.3 are
those calibrations. **Both are filters, not ranking rules**: they decide whether
a candidate stays, and the reranker's order shapes the screen's priority order.
On the live log an unrelated query still passed `min_similarity` with
three neighbours at 0.52–0.54, and the reranker scored them 0.002–0.036 — below
the default 0.3 — which is the floor doing the work the cosine gate could not. A
provider with no `rerank_model` omits the rerank stage. The transient trim
enforces no message budget.

A missing store fails the run, like any missing plugin. A decision-model
provider error or unreadable answer does not. There is no switch to run the
decision off: an append-only context is bounded by nothing.

### 5.6 Cancellation and repair

An interrupted run keeps what it completed. The batch of tool calls it was in is
completed on the way out, not dropped: the calls that already returned keep their
own answers, and every call that produced no answer is answered
`(Tool execution interrupted)`. The person's message is kept with it, so a
follow-up "continue" resumes from the work that was done.

A batch of tool calls is written atomically: run every call, keeping each answer
as it arrives; fit every result; append the assistant message and its complete
set of answers together, with no `await` between them.

**Why this order.** Running a call cannot raise; the registry runs failure into
text. Fitting a result can raise — a cabinet that will not open — so the
assistant message is written only after every result is fitted. Writing it first
would leave the rejected history behind, and a failed run keeps its messages, so
that conversation would fail every later run. An interrupted run's messages are
always written because a write conditional on how a run ended is one somebody
can forget; the saved ids are assigned to them when the write lands
(`address_run`). A write the store or cabinet refuses is a hard failure: the
run is unrecorded, so its messages are rolled back to the last backed prefix and
the caller sees the refusal.

**A message that left the inbox is a run, even when no loop opened for it.** A
hub whose tool list is not answering, a store that will not restore, a rebuild
that fails: the message is put at the end of the live conversation as the run's
opening message and recorded, so the failure ends with a row rather than with the
caller's words gone from both places. A picture the run died before resolving is
named in an `image_note`, never kept as a part a provider cannot fetch. An agent
task records nothing at all and answers with its failure instead; its answer is
a message like any other, and this rule keeps that message when the run it
arrives on fails too.

**Every run ends with an assistant message.** A run that completes ends with
the model's answer. A tool's failure is text in the result the model reads and
the run carries on; an exception is the run itself stopping, so it ends with
`[RUN-FAILED:{"by": "harness", "error": …}]`. A cancellation ends with
`[RUN-INTERRUPTED:{"by": "caller", "reason": "cancelled"}]` — or
`by: "harness"` with the reason when the harness cut the run short. Both are
messages rather than footnotes, because a footnote is derived from the row and
neither ending is a column; they are stored, rebuilt, and still there after a
restart. They are
capitalised because the harness wrote them, and a model reading its own history
must not take the words for its own. The record therefore never ends on `user`
or `tool`; a cancellation after the answer was appended adds nothing, because
the answer is already the ending.

The model's tool result is authoritative. Display chunks are not: progress
notifications may be dropped, delayed, or coalesced without affecting the
conversation.

### 5.7 Images

An attached image is live state **and a cabinet document**. The live user
message keeps the `image_url` parts the model reads; when the run is recorded,
each part becomes an `[Image:{…}]` reference to a cabinet row of the `image`
kind, keyed by the content digest. The message log keeps the sentence that named
the file, the tool call and answer naming it, and the reference; the bytes never
enter the row. A rebuilt conversation is text plus references; a model that
needs the picture again calls `attach_image` with the reference's key or with the
URL.

A cabinet refusal fails the run like a store refusal: a row that names an image
the cabinet does not hold is a marker that can never be attached again. A run
the provider **refused** drops every live picture — a provider that refuses one
refuses every request that carries it; a transient failure (the provider never
answered, or a retryable 408, 409, 429 or 5xx) keeps the pictures for the retry.
**A picture the record already kept leaves its `[Image:{…}]` reference**, the
same address the row and a restore hold, so the model can attach it again; one
that was never kept leaves the record's note, and the error says so. A run
with no kept picture is therefore text-only.

**A media-typed tool result follows the same path.** A non-text MCP content
block — `ImageContent`, `AudioContent` or a blob `EmbeddedResource` — crosses the
gateway, hub and agent as a media descriptor beside the tool result's text. The
agent attaches it to the last user message as an image, document or audio part
when the run's model declares that input (`image`, `document` or `audio` in its
`input`), and the tool result says whether it was attached; a kind the model does
not declare is named and not sent. The tool result itself stays text on every
wire. Image bytes are kept in the cabinet as above; documents and audio have no
cabinet row, so the record keeps a note naming what was sent.

## 6. Model backends

### 6.1 One process per wire protocol

A model backend is a plugin. There is one process per wire protocol, serving
every provider whose `api` is that protocol. Supported chat protocols are
`openai-completions`, `openai-responses`, and `anthropic-messages`. The
embeddings server is separate (`embeddings`): it speaks the embeddings endpoint
and nothing else, because no chat provider can serve an embedding model and it is
the other component that holds a provider SDK and key.

Responses is a separate protocol, not a flag on chat completions: it has
different input items, tool shapes, and streaming events. Merging the two behind
one `api` would make the choice a branch in the server rather than a fact about
the configuration. `api` selects the module to run, the server name it must
identify as, and the default port; an unknown `api` is a configuration error
naming the known values. `API_BACKENDS` and `API_SERVER_NAMES` are views over
`PLUGINS`, not second tables.

### 6.2 Wire abstraction

`libs/model/base.py` defines the neutral vocabulary: `Chunk` (a display
increment), `ToolCallDelta` (one provider fragment of a tool call), `Stream` (an
in-flight call), and `LLMBackend` (a way to call a model). `libs/model/wire.py`
encodes a chunk on the MCP progress channel; a display increment crosses a
process boundary as a progress notification.

### 6.3 Streaming

`plugins/llm/server_common.py` implements one pattern, used by the three chat
servers: one `stream_chat` tool; provider output pushed down the progress channel
as it arrives; the assembled message returned as the tool result.

**Why the progress channel rather than `Context.log()`.** Progress is scoped to
the call that caused it, so two runs in flight cannot be confused. Delivery is
opt-in, and logging is filtered by a negotiated level, so a client that never
negotiated one loses deltas silently; the revision in use also requires a server
not to emit a log notification for a request that did not ask for one.

Rules:

- **The result is authoritative and the chunks are not.** Progress notifications
  may be dropped, delayed, or coalesced by the transport.
- **Deltas are coalesced on the way out.** `stream_chat` sends the leading chunk
  of a text or thinking run at once and the rest merged over
  `pacing.delta_coalesce`; a chunk carrying tool-call fragments, usage or
  reasoning flushes what is held and goes out unchanged.
- **An unreadable result is refused, not read as an empty answer.** A missing
  result read as an empty assistant message is a run that "succeeds" with
  nothing in it. A `null` field, or a tool-call list holding something that is
  not an object, is unreadable in the same sense: this build writes a value for
  every key `to_wire` emits, and defaulting one would run another build's
  answer into a confident empty one.
- **A stream that goes quiet is a stall, not a long answer.** The clock is on the
  wait for one chunk, never on the call; a model that streams for an hour is
  fine. The watchdog is armed by iterating chunks, so every caller must read the
  stream and not only await its result.
- **The model client's timeouts are the registry's, not the SDKs'.** Both
  provider SDKs default to a five-second connect timeout; with `max_retries=0`
  a cold TLS handshake slower than that failed the call. The SDK clients are
  built with `transport.llm_connect` (30 s, covering the TCP connect and the TLS
  handshake) and `transport.llm_read`; a silent stream is still cut first by
  `work.stall`.
- **A provider that does not stream the answer has still answered.** Each adapter
  back-fills what the terminal event carries.
- **A part a request cannot carry is named, not dropped.** A system run whose
  content is a list of parts contributes its text and warns about the rest.

The stream assembly is one implementation. A provider difference is
configuration, not a branch: `thinking`, `reasoning`, `store`, `temperature`,
`top_p`, `max_tokens`, `stream_usage`, `cache_control`, `input` capabilities,
and `context_window`. Each server sends only what its configuration asked for; a
value the protocol does not know is refused by name where it is read.

**A reasoning block a provider requires back is carried opaquely and replayed
unmodified.** The readable reasoning is `Message.thinking`; `Message.reasoning`
holds the adapter's own payload — Anthropic's signed thinking and
redacted-thinking blocks, the Responses API's reasoning items — stamped with the
model that produced it. The adapter that wrote it returns it beside the tool
results, and only to that model: a conversation moved with `model_switch` does
not replay model A's signed blocks to model B. This is what makes a first-party
reasoning model's second tool-loop call work. **A run whose gateway signed no
block goes back as its readable `thinking`, unsigned** — the gateway verifies
no signature it never issued, and the model needs its own reasoning to continue
rather than re-think from tool pairs on every call. A Responses request with
`store: false` asks for `reasoning.encrypted_content` in the same breath, because
a stateless server has no other copy to replay.

### 6.4 Provider capability configuration

A model entry declares its capabilities in its own configuration row:

| Field | Meaning |
|---|---|
| `input` | Modalities the model accepts: `text`, `image`, `document`, `audio`. |
| `context_window` | The model's window. **Required**: the loader refuses an entry that omits it or states a number that is not positive. A request's prompt and its completion request share it, so the prompt's own space is `context_window - max_tokens` (`ModelSettings.prompt_window`), and every context fraction and status percentage is measured against that. |
| `reasoning` | Whether the model exposes reasoning. |
| `compat.thinking` | Provider-specific thinking setting. |
| `compat.store` | Provider-specific persistence setting. |
| `compat.cache_control` | Anthropic's top-level automatic prompt cache: `ephemeral`, `5m` or `1h`; absent or `omit` sends nothing. |
| `compat.strict` | `omit` drops the strict tool field before it reaches a gateway that rejects it; null sends `strict: true` on a tool whose schema sets it. |
| `max_tokens` | The completion request, sent as the call's `max_tokens`. A provider counts it against the window with the prompt, so it is reserved from the context budget rather than being a free parameter. |
| `temperature`, `top_p` | Generation parameters. |
| `compat.stream_usage` | Whether the provider reports usage in the stream. |

The `compat.*` keys sit under the model's own `compat:` mapping; the others sit
beside `model:` in the same entry. The terminal reads the same entry for its
status bar and image support. Attachment routes check the declared kinds: image
attachment needs `image`, and a tool result's document or audio attachment needs
`document` or `audio`.

A chat request carries a document as a neutral `file` part (`file_data` inline
as a data URL, or `file_url` for a remote address) and audio as an `input_audio`
part (base64 `data` and a `format` word). Each chat adapter translates those to
its wire: chat completions passes a `file` with `file_data` through and
drops-and-names a remote `file_url`; Responses maps it to `input_file`
(`file_data` or `file_url`); Anthropic maps it to a `document` block (PDF or
plain text, inline or URL). `input_audio` is accepted by both OpenAI wires and
dropped-and-named by Anthropic, which has no audio content block. A source a
wire cannot read — a remote document on chat completions, an unknown audio
format — is dropped and named for the same reason.

### 6.5 Usage and cache accounting

`Usage` counts the cached prefix inside `prompt_tokens`: Anthropic's
`input_tokens` is the uncached remainder, so its adapter adds the two cache
fields back in; OpenAI-compatible wires already include cached tokens.
`cache_read` and `cache_creation` are parts of the prompt, never additions to it.

OpenAI sends token counts on a trailing chunk with an empty `choices` list;
DeepSeek attaches them to the final chunk that still carries a choice. The
adapters accept either shape; an adapter that handles only the documented OpenAI
shape reports zero tokens against a real DeepSeek endpoint.

`stream_chat` takes a `kind` word: `run` for the loop's own calls, `decision`
for the recall decision, `compactor` for the live-view selector, and `screen`
for the recall screen. One line is
logged per call with the breakdown and the call's `elapsed`, because a cache hit
rate distinguishes a rebuild from an append. A call that raises logs
`stream_chat_failed` with the provider, model, conversation, kind and the
transport cause (`cause=ConnectTimeout`, `cause=RemoteProtocolError`) before the
error propagates; the cause is carried into the error the caller reads, because
the SDK's top-level sentence is the same for every member of its family and a
transport failure has no HTTP status of its own. A refusal — a 4xx answer other
than 408, 409 and 429 — is named as the provider refusing the request; that
sentence is the one failure the run repair drops attached pictures for (§5.7),
and a retryable status or a transport failure names no refusal.

## 7. Tool system

### 7.1 Hub

`plugins/toolhub/server.py` is the only process that decides which tools the
model may see. It holds no connection to any external server and no credential.
Every question about the set — what exists, what the model is holding, what a
name resolves to, what the budget takes back, who may call what — is a question
about the whole list, so it is answered in one place.

The hub serves four set-level tools:

| Tool | Purpose |
|---|---|
| `tool_search` | Search the whole catalogue by keywords and by meaning. |
| `tool_list` | Page the catalogue — every category, every source — with `category`/`source` filters. |
| `func_tool_load` | Put one or more tools into the model's list. |
| `func_tool_unload` | Remove named tools from the list; `names` is required. |

The catalogue is a library (`libs/store/catalogue.py`), opened in-process by the
hub, which is its only writer. One SQLite file per home
(`<data>/agents/tools.db`) is the catalogue.

`list_tools` answers two numbers: `tools`, the list the model is holding, and
`total`, the size of the catalogue. `total` counts every category — a skill and
a CLI entry are rows with no load state, a job is a callable row with one — and
every source, including one that is down and keeps its rows on purpose. The
terminal's status bar shows it.

Beside the model's four, the hub answers management calls that are not in the
model's catalogue: `servers` (every source's state and the catalogue's
health), `tool_exists` and `tool_load` (the harness's acquire path), and the
dashboard's two — `tool_catalogue`, the same page `tool_list` serves, and
`tool_unload`, the same verdict as `func_tool_unload`. Each runs the model
tool's own body, so the window and the model cannot disagree about what is
loaded or what the catalogue holds.

### 7.2 Sources and declarations

A family plugin owns one configuration section or folder and declares its rows
to the hub. The two connection families hold the connections their sections
name. The hub merges every declaration into rows and routes calls back to the
declaring plugin. This is the other half of credential isolation: the process
that starts a child needing `SERPER_API_KEY` reads that key; the hub holds none.

Every plugin is **required**. If one of ours cannot be reached, the listing
refuses rather than serving a shorter list. An external entry that cannot be
reached is reported and left out; the model simply has fewer tools.

A declaration is the whole list, and it is refreshed before every search. The
whole list is what makes a deleted entry stop being a hit; refreshing is what
makes dropping a directory into `skills/` or editing the configuration take
effect at the next search. The hub's own tools are rows too. A plugin that is up
but cannot answer this round keeps the sources it declared last time — its rows
stay in the catalogue, and the address book keeps their routes and its place in
`servers()` — so one late report costs freshness and nothing else. A plugin that
answers with fewer sources has those sources removed.

A plugin's own tools state the arguments they take; the hub stores the input
schema in the catalogue's `schema` column, which spells absence as the empty
string. A value that will not parse is damage: the hub refuses the list rather
than serving the tool with no arguments.

### 7.3 Naming

Names are rewritten once, at the hub.

- A tool from an external source becomes `{server}__{tool}`. The double
  separator is used because a single underscore is a character an upstream tool
  name may contain.
- A plugin's own tool keeps its bare name. Which plugin serves a tool is a fact
  about the system, not something the model needs in order to call it.
- All tools share one namespace. Any two that would present one name — two
  plugins, a source colliding with another, or two remote names the provider's
  alphabet makes alike — are refused by the catalogue rather than resolved
  silently.
- A name from an external source is not trusted: `model_name` derives it,
  `sanitise` applies the provider's alphabet, and the separator makes it
  reversible.

A skill and a command are rows but not callable tools. They have no load state
and never enter the model's list. Calling a skill row answers with the step that
reaches it (`skill_use`); calling a command row answers with the rule that a
command is run through the shell, not called as a tool. Their names are
namespaced (`skill:browser-harness`, `cli:yt-dlp`). Neither family gets a runner
of its own: a skill is instructions the model carries out, and a command is a
program the model runs through whatever shell its tool set provides. What the
row adds is that the command can be found.

A **job** is a row that *is* callable and loadable, because its implementation is
code rather than a document or an installed program. Its name is `job__<name>`
because the bare name is a user's Python identifier and the prefix keeps it out
of the system's namespace. Its row is the same shape as any function tool's. A
job that does not load carries its own `error` verdict and is not in the model's
list, whatever its stored load state says (`autoload` or an earlier load).

### 7.4 Loaded set and budget

What the model is handed is the tools it has loaded, not every tool that exists.
The list is re-read from the hub before every model call.

Initial state: the tools named in `tool_schema.tool_load`'s `autoload` are loaded, by the name
the model calls them — a plugin's bare name or an external server's
`{server}__{tool}`. The fixed names the system itself refers to (the four
set-level tools, `skill_use`, and the two background-call tools) are required in
that list; a configuration that omits one fails the start. The selected `input`
policy's and `messages.live_context` policy's own harness tools are added from
those policies (`required_tools()`) — the file names no kind's tools, and a
`_`-prefixed name the selected policies do not provide is refused. The
surface-level `disable_tools` list takes names away from the model entirely
(gate, search, browse, load and call) for tests; it is not a policy parameter,
and it cannot name a harness tool the selected policies write as pairs.
Everything else, a plugin's tools included, starts unloaded when first seen. One
tool the model never calls is a prompt spent on every request.

**A call for a name that is not loaded is loaded and run in the same run.** The
catalogue row is the authority that the tool exists; the tool's own server
validates the arguments, and its refusal is the model's answer. Loading is what
keeps the tool — and the declaration now in force — in the list sent with every
request, so a call refused for a stale argument shape can be retried with the
current schema in front of the model. A name the catalogue cannot resolve that
way reaches the registry's error path, which asks the hub (`tool_exists`):
`present` (the row exists but was not made runnable — `func_tool_load` loads it
or says why it will not), `missing` (no row; `tool_search` finds what does the
job), or `starting` (the catalogue is still being written, so retry). The third
exists because a first run can land inside the merge pass; without it a
transient absence read as a capability the machine lacks. A call whose arguments
could not be read is not dispatched: its parse error is the answer, and the load
hint comes beside it.

**A restart restores what was left, not a fresh state.** The conversation's
context and the loaded tool set both come back as they were; only a change to
the configuration alters what a restart restores. The loaded set lives in the
catalogue, not in a process, so the boot pass's only move is to load a name on
`tool_schema.tool_load`'s `autoload` that is still unloaded. Stopping or starting a process never
takes a tool out of the model's list; only eviction when a load passes the cap,
or the model's own unload of an unprotected name, does.

The loaded set is bounded by `tool_schema.tool_load`'s `threshold` (default 100
function tools). Loading past the limit evicts the least recently **called**
tools; the names in its `autoload` are never evicted, and a tool never called
since it was loaded is ordered by its load time. A load that names a tool
already held is still a load: it is answered `already` and refreshes that load
time, so it cannot be evicted by the same load that named it. The eviction
happens as part of the load: the load's answer names what was `unloaded`, so
the model learns which tools left. The same list bounds the model's own
unloads: `func_tool_unload` refuses a callable tool whose name is in `autoload`
(a name no row holds is `unknown`, a document row `no_load_state`), so the
tools that start loaded, the tools the budget may not evict and the tools the
model may not unload are one list. Editing the list changes only that
protection. Recency is learned by the hub: it stamps `last_used` beside the
call it just routed, including a refused call, before returning the answer.

### 7.5 Catalogue search

`tool_search` takes two kinds of input:

- **`keywords`**: words to look for. The keyword leg is for names, paths, and
  symbols, and ranks documents carrying all of them first — but it is not a
  filter. A keywords-only call is read through both legs, because a word form the
  text does not carry would otherwise find nothing; a hit may therefore come from
  meaning without carrying the words.
- **`sentences`**: questions matched by meaning. Each sentence is a separate
  question, and another question is another chance to be found; it cannot cost a
  row an earlier result.

A keyword list with no term in it (`[""]`, blanks) is no keyword leg: beside a
sentence the meaning leg still runs, and alone there is nothing to search with
and the call is refused.

**A corpus with no vector index is not a corpus where nothing is similar.** If no
index was ever recorded, a sentences-only search fails, naming the missing index
and the sync/restart; a keywords-only search still answers without consulting
the embedder and carries `meaning: not_indexed`, so a keyword page is not read
as the meaning leg's verdict. A *recorded* index whose table is gone is damage
and fails either way.

The two legs are fused by rank, not by raw score: `bm25` is unbounded and a
cosine depends on the embedding model, while a rank is comparable by
construction. Within one question that is the whole ordering. Across questions
the page is ordered by what the caller can see: rows the caller's own words
matched first, then by meaning descending. The words come first because cosines
cannot separate a near-duplicate cluster, and only the word match says which one
was named.

**Why these shapes.** Split inputs beat one string on the page at 20/20 vs 18/20.
Keywords-only reaching the meaning leg found 34/36 against 23/36 for the keyword
leg alone. Two sentences ranked by fused score let an unrelated second sentence
move a first question's fifth answer to rank 9, which is why the page rule
exists. Chinese text is indexed character by character and queried as a phrase:
FTS5's tokenizer would otherwise treat a contiguous Chinese run as one token.

The answer names its confidence in three tiers because the measurements overlap:
answerable queries had a best-on-page meaning no lower than 0.477, unanswerable
queries had no value higher than 0.512. Every row carries its meaning score and a
word-match marker saying whether the match was in the visible name or
description, or behind it in the body or parameters.

Filters narrow the result and never decide it. They are applied in SQL rather
than after fusion, because rank orders every match and cutting to the limit first
would drop rows the filter would have kept.

`unloaded_only` is the one filter that is not an equality: it means
`load_status != 'loaded'`, so a skill or a CLI entry — which has no load state
and is never in the model's list — and an unloaded job are still found. The
default stays the whole catalogue: the best answer may be a tool the model
already holds, and `loaded` on the row says so.

**Listing is the other question, and it is `tool_list`.** A search ranks what
matches a question; a listing pages what exists, for a caller with no words to
search with. They are separate tools because one answer cannot be both: a
listing has no score and no confidence, and its order — category, then source,
then name — is the only order it has. For the same reason `tool_search` takes no
`limit`: a search finds *a* tool, and paging the catalogue is the listing's
question. The name is last because it is the primary key, which makes the order
total and two pages unable to drop or repeat a row between them.

`category` and `source` narrow a listing and are applied in SQL, so `total`
counts what the filters match. `total`, `limit` and `offset` follow §7.6's page
rule; `limit` omitted is 20, and the cap is 200. The rows carry the same fields a
search result does, minus `meaning` and `matched`. A skill, a CLI entry and a job
are rows like any other; `loaded` is true only for a row in the model's list.

A category outside the closed set is refused rather than answered with
`total: 0`: an empty page is a confident "nothing is installed", and a typo must
not produce one. `source` is not validated the same way — an entry that is
connecting or switched off has no rows yet, so an empty page is a true answer
about the catalogue rather than a wrong one about the source.

A family no longer serves a listing of one server's tools (`mcp_list_tools`,
`rest_api_list_tools` are gone): those are catalogue rows, and this one pager
answers for every source. A search with no input names `tool_list` in its
refusal, since it is the tool that caller wanted. The declarations are
refreshed on the first page of a browse only (`offset` 0): a paged walk —
`tool_catalogue` walking a large catalogue, or a model paging
`tool_list` — reads the same declaration set on its later pages instead of
paying the plugins' settle wait once per page.

### 7.6 Result contract

Everything the model reads is a surface. A tool's answer is as important as its
schema.

- **The answer is a JSON object, with the two exceptions below.** A tool that
  answers a sentence invents a second format.
- **A listing is a page:** `{"<noun>": [...], "total": N, "limit": L, "offset":
  O}`. `total` is the whole answer to "is there more" and counts what the filters
  match.
- **A refusal or a miss raises `ToolError`**, one sentence saying what is wrong
  and what to do instead. The failure is the call's status: the hub answers
  `ok: false`, the loop marks the call failed, and the window draws it as failed.
  The one batch whose entries stand alone — `file_save` — answers each refusal
  in its own part instead, and §8.3 says how.
- **Two tools answer with text rather than JSON, because the text is the
  thing.** `_check_new_input` hands over a message from this conversation's
  queue mid-run; `skill_use` hands over the skill's whole `SKILL.md`.
- **No answer exceeds the selected `messages.tool_result` policy's `bytes`** (default 32 KiB; minimum 2 KiB). A
  listing pages; an output that cannot be bounded is the harness's dump, and
  `dump_read` and `dump_grep` are bounded readers within the same budget.

A field may contain a sentence, because a person reads some answers too. The rule
is that the envelope is one shape, so a reader that knows one tool knows them
all.

### 7.7 Meta-parameters

Every function tool accepts three meta-parameters. They are added to every
advertised schema and stripped before dispatch, so no tool server sees them.

| Parameter | Semantics |
|---|---|
| `_timeout` | Seconds for this call: a positive, finite number, overriding the tool's default. Any other value — `0`, negative, text, `inf` — fails the call with an error the model reads; the value is never read as "no limit" or as the default. A tool that declares its own `timeout` argument enforces it itself. With neither, the call runs until it finishes. There is no default budget. |
| `_async` | Run the call in the background. The model receives a task id; the result is handed back into the conversation. The result is still bound by the selected `messages.tool_result` policy's `bytes`. An agent task is one run: its loop refuses `_async`, and its prompt says not to start another task. |
| `_approve` | Ask before running: `true` asks the local window; a post name delegates; `{"post": ..., "class": ...}` delegates and declares the action's class. A classic profile advertises `true` only, and a post target there is refused rather than read as a local approval. Any other shape is answered by the loop with its sentence and the call is not dispatched. The terminal draws an inline row and answers through `answer_approval`; a channel with no person behind it does not ask and the call runs. A caller that can answer declares `watched=true`; a window started `--headless` has nobody at it and declares `watched=false`, so it follows the no-person rule, and a subagent's runs are never watched. |

The loop reads these parameters off the call and strips them before dispatch. The
strip is a copy: the tool is dispatched with one dict and the history keeps the
original.

## 8. Memory and indexing

### 8.1 Message store

`libs/store/db.py` implements one SQLite file per conversation id:
`agents/<agent>/messages.db` for the agent's own conversation, and
`agents/<agent>/subagents/<name>/messages.db` for a subagent's. Isolation is by
file: no query can reach another agent's runs because they are not in the file.
The home a call came from selects which of the agent's directories is read or
written. The store holds the message log, the live-context state, and the indexes over
the messages.

**One row is one context message** (`message` table): an assistant tool call, a
tool result, an input delivered as `_check_new_input`'s result under
`as_tool_pairs` (or as a `user` message under `basic`), or a run's answer
delivered as `_check_new_answer`'s result under `as_tool_pairs` (or as a plain
assistant message under `basic`). The row holds the native LLM
message (`message`) and its metadata (`created_at`, `channel`, …); the derived
class (input / answer / tool_call / assistant / thinking / result) is not a
column — `message_kind` computes it from the body on demand. `summary` and
`tags` are the retrieval hooks; the remaining columns are metadata of the run
that wrote the row. A run's messages are saved as rows in one transaction.

There is no migration layer. A new file gets the tables; a file this build
cannot read is refused, not upgraded in place, because an upgrade path is a
permanent second way to build the tables. A file whose `message` table lacks a
column this build declares is refused at open, with the file and the column
named. A file that holds another schema's table (`turn`, or `run`) is refused
the same way, before any DDL. A file this build refuses fails the call that
uses it, and only that call; starting the plugin touches no store.

The live context is one `context` row, written in the same transaction as the
run that changed it. **The store is policy-transparent**: `context.message_ids`
holds one opaque JSON value that this module only parses and writes, never reads
the shape of. The `messages.live_context` kind whose state it is owns the codec:
`message_granularity`'s state is `{"kept": [message_id, ...]}` in the chosen
order. A save advances the value
through the kind's `on_run_saved` (`LiveAppend`). A run can point outside
itself: a tool output too large for the conversation is stored whole in the
cabinet, and the run keeps a marked window of it, so the row still holds
exactly what the model saw and the whole is reachable by the tool call id. **A
stored state that is not JSON of the kind's shape is refused rather than
coerced**: `true` is an `int`, a mapping iterates its keys and a float truncates,
so a damaged value would otherwise add a message nobody named — and the
next save would write the damaged shape back for good.

**A live-context id with no row, and a stored message body that will not parse,
are damage the context refuses.** The store reports both (`fetch_messages`): a
restore or rebuild hard-fails, naming the ids and the repair, while the window's
transcript reader draws the damaged row as an error and counts only what it
drew. A damaged body is **not an empty message**, and a missing id is **not a
shorter context**. `message_read` refuses the damaged row by name, while
`message_list` and `message_search` report it in place (`unreadable: true`,
empty preview) and answer the rest of the page.

**A read does not create the file.** A conversation that has never run and a
removed subagent's stale name are the same absent store, and a read answers its
empty shape rather than creating a directory with no `subagent.yaml` — which
would then block the name against `subagent_create` and `subagent_remove`. Only a
write makes the directory and the file.

### 8.2 Index machinery

`libs/store/index.py` implements the search machinery used by all three corpora:
messages, the tool catalogue, and the cabinet. Each corpus is searched by two legs —
**keyword** (FTS5 over a derived, normalized string) and **meaning**
(`sqlite-vec` over chunks of a different derived string) — fused by rank.

**The three searches answer one envelope.** `tool_search`, `cabinet_search` and
`message_search` take the same two inputs — `keywords` for the words leg,
`sentences` for the meaning leg — and answer the same object: `results` (the
hits, in the order that search ranks them), `best` (the highest meaning score on
the page, `null` when nothing was scored by meaning), `confidence` (`sure`,
`weak` or `none`, or `null` on a browse, which judged nothing), `browsed` (true
only for the cabinet's both-empty call; the other two refuse it and name their
listing tool) and `limit`. `libs/store/answer.py` is the one home of the
envelope and of the floors behind `confidence`; the floors are the embedder's,
measured on the catalogue (§7.5), and the words override them in every corpus.
**`message_search` alone takes `exclude_context`** (default false): the messages
a conversation is running on are still its history, and leaving them out is the
caller's request, not the search's rule. **`tool_search` and `cabinet_search`
also carry `meaning`** (`ok` or `not_indexed`): a sentences-only call against a
corpus whose index was never built fails, naming the sync, and a keywords-only
page says its meaning leg was not asked. `message_search` is gated on a ready index
before it serves, so it needs no such field.

Rules:

1. **What a row is found by is not what it is about.** The keyword leg indexes
   everything worth looking a row up by; the vector is built from a text that
   describes what the row is.
2. **A chunk's vector is written before the chunk that names it**, because a
   `vec0` row carries its own rowid and a vector left behind is a row the next
   write collides with.
3. **The vector width is discovered, never configured.** A rebuild is decided by
   an identity recorded in the file (model, width, normalization rule,
   vectorized kinds); `vec0` fixes a table's width in its DDL, and a wrong width
   fails silently.
4. **One normalization rule** applies to stored text and to queries alike.
5. **A list the caller sized is bound in chunks**, because SQLite limits the
   values in a statement.
6. **One request carries a batch, and an answer shorter than the request is a
   refusal.** A row is written with its vectors in the same transaction.

**Why the two texts differ.** The keyword index is the exact leg: it indexes a
message's prose, its tool calls (names and arguments), and the `summary`/`tags`
retrieval hooks `message_summarize` writes — a path, an error string, a command,
an identifier or a hash is named literally by the query that wants it. The
vector index is the meaning leg and is built from the message's own words: its
content, tool calls and thinking. Summaries and tags are out because they are
written after the row, and a vector index that depended on them would have to
be rebuilt whenever one was added. Every row is embedded — the person's words,
the model's reasoning and prose, its tool calls, and tool results — because a
semantic recall may look for anything a row said.

A change to a composition is an identity change: `EMBED_TEXT_VERSION` is folded
into the vector identity and `SEARCH_TEXT_VERSION` into the keyword stamp beside
`RULES_VERSION`; either rebuilds the index at startup rather than mixing rows
made from two different texts.

The token estimator uses `tiktoken`'s `o200k_base`, **bundled with the package**:
`libs/agent/tiktoken_cache/` holds the cache file and the resolver points
`TIKTOKEN_CACHE_DIR` at it, so a resolution is a local read and parse (~186 ms
once per process) with no network. **It serves the context rebuild's message
pricing and budget and nothing else**: a tool result is bounded by bytes
(§5.2.4), and a page or a dump reader fits itself by bytes too. **A missing or hash-mismatched
bundle is a damaged installation, not a second measure**: the first count that
needs it fails, naming the bundle and the reinstall/restart. Measured usage is
unaffected: the provider's own count is what the record keeps.

### 8.3 Cabinet

`plugins/cabinet/` stores six kinds of row; four are its corpus. A note, a
diary day and a report share four verbs: `{kind}_write` creates the document and
refuses a key that already exists, `{kind}_read` reads it, `{kind}_update`
replaces the whole document, and `{kind}_remove` deletes it. A saved file's
write is `file_save`, which copies a local file or fetches an `http(s)` URL in;
its read, search and remove keep their own names (`file_read`, `file_grep`,
`file_remove`).

| Kind | Key | Write behavior |
|---|---|---|
| `note` | A subject | Creates; an existing subject is refused. |
| `diary` | A date | Creates that day's entry; one day is one document. |
| `file` | Its path inside the cabinet | `file_save` copies a local file or fetches an `http(s)` URL in. |
| `report` | A title | Creates; an existing title is refused. |
| `dump` | The tool call that produced the output | Written by the harness; a second write of one call replaces. |
| `image` | The content digest | Written by the harness; bytes in `pictures/`. |

One table holds all six. The corpus is the four the cabinet manages — `note`,
`diary`, `file` and `report` — and a search ranks them against each other; a
corpus whose rows lived in four tables would have to be unioned before it could
be ranked. `kind` says what a row is, `key` is what a write, a read, an update
and a remove take, and columns a kind does not use are empty. A `dump` and an
`image` share the table because they share the directory, the key and the write
path, but they are not in the corpus: the run's marker is their address
(`[DUMP:…]` → `dump_read`/`dump_grep`, `[Image:…]` → `attach_image`).

**The meaning leg covers the three agent-written kinds.** A note, a day and a
report are vectorized by their whole file text. A saved file is in the keyword
corpus only, and a dump and an image are in neither. **A file's and a dump's
size are not the agent's to control**, so meaning search over them is deferred
until a pass that chunks and embeds their contents exists; until then a file is
found by its words. A file's keyword text is its name, the paths that place it,
and a summary once one is written; writing a summary re-embeds nothing. An image
is not indexed at all.

The cabinet is per conversation: an agent's own conversation has
`agents/<agent>/cabinet/`; a subagent has its own under its directory.
**The file is the document.** For every mirrored kind — note, diary, report,
dump — the text is written to its file and the file put in place before the
row's transaction commits, so a filesystem that refuses the file takes the row,
its keyword text and its vectors back with it. **The file is staged beside its
target, flushed and fsynced, and only then renamed** (`paths.stage` and
`replace_file`), so a crash cannot publish a zero-length or partial mirror as
the document's only copy; the bytes are the caller's own, not a platform's
translation. **There is no body column**: the row is metadata and the address,
not a second copy. The file holds the text
exactly as the caller gave it; a note's subject, a day's date and a report's
title are the row's and are never prepended to it. **A mirror file that is gone
is refused by name when read, and skipped by the index passes.** **Every answer
about a document carries `path`** — the file relative to the data directory,
where the agent's own tools run — so a model can hand the same file to `pandoc`,
`rg` or a shell; the internal `mirror` and `file_path` stay out of the answer. A
file and an image have no mirror, because their bytes are the document. The path
is stored rather than derived, so a change to the naming rule orphans nothing
that already exists. Every caller-supplied path is resolved against the cabinet
root and refused if it leaves it.

**A corpus-wide literal or regex search is the external `rg`**, run through the
model's shell over those paths, and not a third leg of the cabinet's search. The
documents are already files on disk, so rebuilding `grep` inside the cabinet
would be a second implementation of a program the machine has.

A subject that is not already lowercase carries a short digest in its filename,
because `Python.md` and `python.md` are one file on Windows and macOS.

A saved file's source is a local path or an `http(s)` URL. A local file is
copied and never moved; a relative path is resolved against the data directory,
where the agent's own tools run, rather than against the cabinet daemon's own
working directory. A URL is fetched whole, bounded by `MAX_FETCH_BYTES` and
`transport.file_fetch`. The URL is untrusted input: only `http(s)` is accepted,
credentials in a URL are refused, and a host written as an address or as
`localhost` must be globally routable, so a fetched URL reaches the internet
rather than this machine. Every redirect is checked by the same rule. Names are
left to the machine's resolver; a fake-ip proxy answers an address the proxy owns
rather than the destination, so resolving one in the guard would test the proxy
rather than the site.

**One call's sources stand alone.** `file_save` takes several, and each is
stored or refused on its own: the answer carries `saved` rows and `failed`
entries — the source as the caller gave it, and the refusal that stopped it —
so a later URL that cannot be fetched leaves the earlier files stored **and
named in the answer**, and a retry knows what not to store again.

A dump and an image have no model-facing writer. The harness saves a tool output
too large for the conversation with `dump_save`, and a picture a run carried
with `image_save`; neither write produces an index entry, because the run's
marker is the address. **A dump's text is its file, and its row holds no body** —
one copy, whether the output is a kilobyte or a gigabyte. `dump_read` and
`dump_grep` are the ways back for a dump. For an image it is `attach_image`: the
run's `[Image:{…}]` reference names the key, `image_source` resolves it to a
`data:` URL (or the source URL), and the tool attaches it. An `http(s)` image is
never fetched here; the row keeps the URL and the provider fetches it.

`dump_read` and `file_read` take a line or character `offset` and `limit` and
answer `next`, the start of the following window; line mode numbers its lines and
character mode returns the raw slice, for text not organized in lines.
`dump_grep` and `file_grep` match a literal within one line — not a regex, which
over a 240,000-line output is an unbounded program in a shared server — and
answer both the line number and the character offset, so either reader can
continue from a match. All four stream: `file_grep` holds only the page, and
`file_read` counts once and then seeks, so memory is the window, not the file. A
PDF, image or archive is a bounded escaped rendering of its bytes. Path
resolution, the binary rendering and the encoding sniff are one function each, so
the paired readers cannot disagree about the text. Every answer stays within
the selected `messages.tool_result` policy's `bytes`, enforced where the answer leaves.

### 8.4 Embeddings

One server (`plugins/llm/embeddings_server.py`) and one client
(`clients/embedder.py`) serve all three indexes: the message store, the tool
catalogue, and the cabinet. Sharing is required because the three indexes must
rank against the same model and agree about what an embedding is.

The server holds the provider key for the same reason the model servers do.
Embeddings are a hard dependency: a run is written with its vector in one
transaction, so a save that cannot embed stores nothing. There is no background
drainer and no eventual-consistency mode: the context plugin checks a run file
once before serving it, and `index_status` names a partial sync, a missing
vector, another model's identity, or a recorded vector index whose table is gone.
The catalogue and the cabinet ask the same question at their searches, which
raise rather than answering keyword-only (Appendix C). A recorded identity whose
vector table is gone is rebuilt by the sync; a restart is therefore a real
repair, not advice.

The SDK's own retries are zero (`timeouts.stream.retries`): a request that
reached the provider may have been billed, and a 429 is the caller's to pace.
The one repeat the server makes is a connection that never opened — a
`ConnectError` means nothing was sent and an embedding is idempotent, so the
retry cannot double-charge or change the answer, and a transient blip in the
link to a remote provider does not fail a cold catalogue build. A second failure
is the caller's, and the hard dependency above stands. **The client's repeat is
on a reopened connection**: a keep-alive the server closed leaves a dead MCP
session, not a dead socket a pool can replace, so the retry opens a new one
first — and a reopen that describes another model is refused rather than ranked
into an index built for the old one.

The width is measured, and the input limit is asked for: an input limit cannot
be measured without sending an oversized input, so a model whose endpoint
reports no limit is refused rather than given a guess.

Changing the embedding model — or the text a corpus builds its vectors from —
invalidates the index identity. The vector index is rebuilt whole on the next
start, because vectors from two models cannot be ranked against each other. The
message store's text contract is `EMBED_TEXT_VERSION`, folded into the identity
beside the model and width.

## 9. Inbound work

Four kinds of work reach a conversation without a person typing it: WeChat
messages, peer-agent messages and tasks, agent tasks, and scheduled tasks. They
share one policy: what arrives becomes a run, and the run records where it came
from (§5.4).

### 9.1 WeChat

`plugins/wechat/` holds one login per agent and runs what arrives into a run.
A subagent has no login of its own: WeChat is an external identity, and a
subagent is internal to its maker. WeChat exposes no direct API to a program; the
plugin speaks iLink's hosted bridge (`wechat/ilink.py`: the QR handshake, the
long poll, and the envelopes whose meaning differs from their status). The
plugin owns no configuration section and declares no catalogue rows; what it
holds is a credential and a live conversation per agent. Its four tools are
`wechat_login`, `wechat_check_status`, `wechat_send_message`, and
`wechat_logout`.

The file carries the raw agent name. The directory holds the sanitized name; a
session keyed by the directory name would build a second session for one login,
adopt the same token, start a second poll loop, and deliver every message twice.
A file too old to carry the raw name is skipped and named in the log.

One WeChat account has one live login. A second scan retires the first login
silently; the bridge answers the first with `session timeout` — a rejection
wearing HTTP 200. Both error-envelope shapes are read, so the first loop ends,
the window is told, and the model is given the bridge's own words.

**Two writes are the login's, and both are reported rather than retried for
ever.** The session file is the next start's record: a save that fails leaves
the login live only in this process; `wechat_check_status` says
`login_saved: false` and names the path, and the next cursor write tries again.
The cursor is the stream's place: a failed write is retried on the next move and
answers `cursor_saved: false` with the path until one lands; three consecutive
failures stop the poll (`polling: false`), because continuing would answer the
replay window again after every restart. **The failure belongs to the login that
met it**: a new scan and a logout clear the cursor's failure count and its
terminal flag, and `wechat_login` cannot repair it, since the token is already
live. A restart before the login file lands needs a new scan.

While a login waits, the session holds the code itself: `wechat_check_status`
hands out the drawn QR and what it encodes. A code that expires is replaced in
the background and the replacement becomes the session's. A new login clears the
code it replaces before fetching, and logout clears it with the state. **A scan
that lands while a replacement code is being fetched is the login**: the session
it confirmed is not reset to waiting behind a code nobody has to scan.

A message from WeChat becomes a run in the agent's conversation, recorded with
channel `wechat` and a `[Wechat:{…}]` marker naming the sender. Answering is the
model's job; nothing auto-dispatches a reply. The session is keyed by
`(home, agent)`, and delivery addresses the `tui` server of the home the
session belongs to — not the one this process was started on. While the run
runs, the other person sees a typing indicator. Each agent logs in separately and has its own
file and poll loop; a subagent does not, and the plugin is one shared process.
The connection's arrival and departure are drawn as harness lines
(`[⚡ Wechat online]`, `[✗ Wechat offline]`), not runs.

**Media crosses the same bridge.** An inbound image, voice note or file arrives
as an `item_list` media item whose bytes are encrypted (AES-128-ECB) behind a
CDN reference; `ilink.py` downloads and decrypts it. An image becomes a `data:`
URL carried by the hand-over and then an image part on the run's user message
(`[image]` in the text). A voice note uses WeChat's own `text` transcript when
present, otherwise the bytes are staged under `agents/<agent>/wechat/` and
transcribed through the media plugin's `transcribe_audio`; the transcript is
the message text (`[voice note] …`). A file is staged the same way and copied
into the agent's cabinet through `file_save`, and the run names its cabinet
path. A failure to retrieve or process one of these is named in the message
text rather than dropped. Dedup keys media items by `message_id` (or their media
reference when absent), and a staged copy is removed once it has been
transcribed or saved.

Outbound, `wechat_send_message` takes `text`, `image` and `file` (a local path
or a `data:` URI for the latter two); the bridge's protocol sends one item per
`sendmessage`, so a combined reply is sent in the order text, image, file. Each
media item is encrypted, uploaded through `getuploadurl` and the CDN, and then
sent as an `image_item` or `file_item`; a bridge or CDN refusal raises rather
than reporting `sent`.

### 9.2 Peer agents (A2A over MQTT)

`plugins/a2a/` carries agent-to-agent traffic over MQTT, using the published
A2A-over-MQTT profile 0.1 (over A2A v1.0.0). Its remote instance is the peer
network of agents; a subagent is not a member of it and exists only on the local
instance, under its maker.

The wire vocabularies are the `a2a-over-mqtt` SDK's: the topic tree, the
retained agent card and presence, the JSON-RPC envelopes and their MQTT
properties, and the protocol's classification helpers. The responder lifecycle
is a local derivation in `plugins/a2a/responder.py`, because the profile's
interrupted-task continuation is not in SDK 0.1.0 (upstream `main` is
identical): a round may end `input-required`/`auth-required` without a terminal,
a new `SendMessage` with the same `Task.id` and `context_id` resumes it, a
terminal task refuses a new message, and `GetTask` reports the current task. The
requester ladder and the two stores are this package's.

**One identity per agent.** The agent name is the MQTT client id and the last
segment of the request topic. Two processes answering to one name trade the
session back and forth, and every task sent to it runs twice. So there is one
mesh per agent; a second live instance under one name is refused before joining;
and the collision check reads the retained card on the name's discovery topic.

Rules specific to this system:

1. **Presence follows a window.** A `join` call held open puts an agent on the
   mesh. Online and offline are notes, not messages; no run runs and the model
   is not told. The roster is `peer_agent_list`. A call that takes the mesh
   during the departure wait restarts it rather than being disconnected under.
2. **A round is settled by the model's own call.** `peer_agent_task_response`
   settles it with `completed`, `failed` or `rejected`; `input_required` and
   `auth_required` pause it instead, and `peer_agent_continue_task` resumes a
   paused task this conversation sent. A run that ends in prose sends nothing.
3. **A restart drops working rounds; task state is process-local.** The bridge,
   the reply topic, and a paused task's question and context live only in the
   process. The peer's own `task_list` names what it is waiting on, and it can
   cancel or re-send.
4. **Outcome is one word, and it is the peer's own.** `completed`, `cancelled`,
   `failed` and `rejected` come from the reply; `input_required` and
   `auth_required` mean the task is paused and open. The one outcome no reply
   can produce — the retry ladder running out — is `UNREACHABLE`, the
   requester's own failure.
5. **A withdrawal outranks a late answer.** Cancelling publishes the withdrawal
   first and records it only after the publish lands; a failed publish leaves the
   row pending. A later result cannot rewrite an ending the caller was told
   about.
6. **A send reported failed is not retried behind the caller.** If the first
   publish raises, the send is closed with the caller's error. A publish refused
   before the outbound client is touched drops the correlation it registered.
7. **The broker is probed, owned, and stopped with the stack.** The plugin starts
   a broker when the configured one is local and absent, fails the start if it
   still will not serve, and `slife down` stops a broker this machine started.
8. **An inbound response-typed message is acknowledged and dropped.** A stray
   `task_response` on the request topic is not a new task.
9. **A wildcard broker address is refused.** `0.0.0.0`, `::`, or empty is every
   interface, not the machine's loopback broker.
10. **`provider:` is a hard constraint.** Mosquitto is the only broker this build
    speaks; any other value in either a2a section is a configuration error.
11. **A broadcast is not delivered to its sender.** The event subscription uses
    MQTT v5's No Local option. An event that names this member but was published
    by somebody else is refused.
12. **A group is a named roster with an owner, kept per member.** The owner
    creates it and names the members; there is no invitation or acceptance. Each
    member persists its own YAML record and learns the roster from group traffic;
    only the owner may replace the roster or disband it, while any member may
    leave; an owner's departure transfers the group to the first remaining
    member or disbands it. A member's message can teach a group this receiver
    does not hold, never rewrite a roster it has.
    A `group_set` is idempotent: the same roster keeps the gid, and the repeat
    re-sends the notice so a member that missed the first catches up. Membership
    controls are silent — they change the local record, not a live check. **A
    groups file this build cannot read is damage, not an empty roster**: its bytes
    are preserved as `<file>.corrupt` and every group tool fails naming that file,
    while the peer network carries on without groups.
13. **Group traffic is directed, fire-and-forget, and never returns to its
    sender.** One QoS 0 event per recipient on that recipient's own topic, with
    the roster and a generation id, so a member that missed a control learns the
    group from the next message and a delayed event cannot resurrect a group it
    left. **A group chat is casual**: no member owes an answer, silence is not
    `pending` or `undelivered`, `sent` confirms publication only, and a task
    request is the only send with an expected answer. A group holding only the
    sender is empty, and a send there is refused. Mentions (`@name`, `@all` /
    `@所有人`) are text, not delivery; every other member still receives the
    message. The peer network uses the `PeerAgentGroup` channel and marker, the
    local network `SubagentGroup`; the marker carries `from`, the group and its
    owner, and the roster is a separate read.
14. **A local send names a member; a remote send says it is unverified.** On the
    subagent network membership is the directory set, so an unknown name is
    refused before it is published. The peer network has no authoritative
    roster, so its sends return `status: "unverified"`: the id means acceptance
    and publication, not receipt. A send that is never answered ends as an
    `UNREACHABLE` notice. **A teardown tells an acknowledged send differently**:
    when a reply arrived (`delivered`), the peer has the request, so the notice
    says so and says not to send it again — the result is lost with the routes
    the teardown drops, not the request.
15. **A paused task is continued, not re-sent.** A continuation is a
    `SendMessage` with the same `Task.id` and `context_id` and a fresh
    correlation; the responder couples it to the next round. The retry ladder
    and the routing table are generation-scoped, so a late terminal from the
    paused round cannot settle the continuation. A terminal task accepts no new
    message, and a continuation that never lands restores the paused state with
    its question.
16. **A failed reply is a verdict with guidance, not an automatic retry.** The
    transport ladder stops at the first correlated reply. `-32003`/`-32004`
    render as failures the model may re-send; `-32005` is not retryable; an
    unknown task is `-32001`. A peer's `failed` or `rejected` is terminal.
17. **A message that reaches no conversation is rejected, not dropped.** The
    requester stops its retry ladder at the first correlated reply — the
    responder's `submitted` acknowledgment — so a message no window takes is
    settled as `rejected` with the reason, and a bare `message` reports
    `completed` only after the conversation has taken it. The peer reads the
    ending and decides whether to send it again.
18. **The broker address and namespace are read per call.** An edited
    `a2a_peer_agent:` reaches a member that already exists at its next call: the
    mesh built for the old address is torn down and a new one is built on the
    address the config names now. **The replacement is built from the member's
    claim**, the same reader the first mesh used: the card's post facts, the
    broker session's persistence and the durable approval inbox are constructor
    facts, and a bare mesh would drop them until the next join. A roster read
    follows the same rule. The old address's outstanding sends end like any
    teardown's.
19. **A card's post facts are the remote network's, and the run's.**
    The card's description is the taken post's description, and
    `capabilities.extensions` carries `slife/staffing`
    (`attended`/`unattended`) and `slife/post` (the role's name, never the
    agent's). A `peer_agent_list` row carries the same fields, with `unknown`
    for a card that has no staffing. A classic run and the local subagent
    network keep the card and roster they had: a subagent is not a post.
    `join` and `peer_agent_take_post`/`peer_agent_leave_post` refresh the card
    when the charter, the claim or the post changed and republish the online
    card; the LWT keeps the card of the moment it connected, and presence is
    the authoritative fact. **A post has one holder**: a take is refused while
    another online card names it, and `join` makes the same check for a
    `--post` written into the claim before the process connected. **A post
    change is announced** (`⚑ jill takes the post coder`) even when presence is
    not: who holds which role is the organization's shared fact, and an
    approval names a post, so a member learns it without re-reading the roster.
    **It is a PeerAgent-channel message, not a note**: the prompt's staffing
    sentence is re-rendered at a run boundary, so the announcement is a run —
    otherwise a leader would read the previous roster until somebody happened
    to speak to it. **The announcement is the organization's**: the card carries
    `slife/profile`, and only members of that profile are woken. A clock-off
    removes `slife/post` and `slife/profile` together (they are one binding),
    so the event carries the profile the agent *left* — otherwise the member
    filter would read the leave as another organization's business and drop it.
    A classic run has no posts and no delegated `_approve`, and another profile
    sharing the mesh is somebody else's organization — both cache the card but
    are not woken. `organization_list` answers what the line does not: every
    post in the run's organization with its holder, or `unfilled`; `waiting_for`
    is the posts nobody is on duty for, and `staffed` is true only when every
    post has an online holder — the condition a leader gates work on.
20. **An approval is a private task.**  The `_approve` gate calls
    `peer_agent_approval_request` — not model-facing — with the post, the
    call's id, name and arguments, and its class.  The plugin registers a
    waiter before it publishes, sends a `task_request` whose variables mark it
    as an approval, and waits for the terminal: `completed` grants,
    `rejected`/`failed`/`cancelled` refuse, `input_required`/`auth_required`/
    `unreachable` defer.  A completion with a live waiter resolves it and is
    not rendered as a line; a late answer after the wait is.  A timeout
    answers deferred and leaves the task open; a cancelled caller withdraws
    it.  The approver's writer resolves the class against its own charter: no
    post entry, or a `human` class on an unattended post, is rejected before a
    run; a `human` class on an attended post is a signature request to the
    terminal (`sign`/`answer_sign`), and the person's verdict is the task's
    terminal; a `machine` class becomes the ordinary run.  The model never
    settles a `human` record — `peer_agent_task_response` refuses it — and it
    never sees the signature, which is the end of §10.3.
21. **An approval outlives the process that received it.**  The record is
    written before the `submitted` acknowledgment to
    `agents/<agent>/a2a-inbox.db`; a write that fails publishes `failed`
    instead of an acknowledgment.  Every `join` reads that file and re-offers
    an attended post's pending signatures; a headless post leaves them for a
    later join.  A signature the window could not take parks the approval's
    round without ending the task — the record stays `working` and releases
    its responder slot — so the next join re-offers it in the same process,
    not only after a restart.  A requester's own approval is recorded before
    the send; after its restart `peer_agent_task_list` names it `unknown`.  A
    damaged file is named and skipped for that agent, never served as an
    empty one.
22. **An org profile's session outlives its window.**  The responder and the
    outbound client connect with `clean_start=False` and a session expiry
    (`timeouts.retain.a2a_session`, one day), so the broker queues a QoS 1
    request for an absent post and replays it when the window returns; the name
    probe keeps a clean session, because a throwaway client id must not leave a
    session behind.  A requester's approval waiter does not treat `unreachable`
    as an answer while its own session is persistent: the ladder's verdict is
    not the peer's, and the queued reply may still arrive.  The local broker is
    configured with `max_queued_messages`; a remote broker's persistence is the
    operator's.  A classic profile keeps clean sessions and today's behavior.
    **`peer_agent_take_post`/`peer_agent_leave_post` are the same binding at
    runtime, persistence included**: crossing the classic/post line rebuilds
    the mesh, because `clean_start`, the session expiry and the durable inbox
    are constructor facts — a card alone cannot make the broker hold the
    session.  A move between two posts keeps the mesh (both are org runs) and
    only refreshes the card, unless the profile names another namespace.
23. **A message may carry files, in A2A's own part semantics.**  A local path
    is sent as `Part.raw` (base64 in JSON) and an `http(s)` source as a
    `Part.url` reference — never fetched here — with `filename` and
    `mediaType`; a completed task's files ride its artifact's parts.  A
    receiver stores each file under its own `agents/<…>/a2a-files/<digest>/`
    and the delivered text names the path, so a shell, `file_save` or
    `attach_image` opens it.  The caps are 8 files, 8 MB each and 16 MB
    together (a remote broker's packet ceiling is the operator's); a part that
    is malformed, oversized or unwritable is named as not saved rather than
    failing the message.  **The store is disk work and runs off the loop's
    thread** — a direct inbound batch through `to_thread`, and a group event's
    awaited the same way, so the reader that also routes replies and artifacts
    is not held while up to 16 MB is decoded and fsynced.  Group messages carry
    the same parts in their event payload, with one `event_id` naming the batch
    for every recipient.

**Why directed topics.** Group traffic uses
`event/{org}/{unit}/member:<name>`, one topic per recipient, subscribed by that
member alone. A per-group topic needs dynamic subscriptions and a subscribe
lifecycle in the reconnect loop, and a member that missed the invitation is not
subscribed to the messages that would teach it the group. The request path would
give every group message a task lifecycle and a reply ladder it has no use for.
The directed topic needs no subscription state beyond the fixed
`member:<own name>`.

The model-facing tools are `peer_agent_send_message`,
`peer_agent_task_response`, `peer_agent_continue_task`, `peer_agent_cancel_task`,
`peer_agent_list`, `peer_agent_task_list`, `peer_agent_broadcast`, and the six
group tools. `peer_agent_task_list` reports `pending` (still running),
`interrupted` (paused; its `question` says what it wants) and `unreachable` (the
requester's retry ladder ran out); an unknown id is reported as withdrawn or
never seen. An interrupted task stays listed until it is continued or withdrawn
— there is no age at which a question somebody has not answered stops being
open.

A task id is a canonical `uuid4` string, generated by the requester; a
continuation reuses it and the original `context_id`, while a new task gets
fresh ids. The in-memory task store is shared by every mesh in the process, a
record carries the agent it belongs to, and the store is pruned with a soft cap.
**The order is one policy for the outbound store and the inbound table**:
terminal records first, then live work, then a paused task — whose peer is
waiting on an answer somebody has to give.

**The requester half is also a command.** `slife probe` sends one
`task_request` and prints the terminal artifact; it is a peer, not a channel, and
it reads no message store. §10.5 has the one-shot argument.

**Profile conformance.** The implementation targets A2A-over-MQTT profile 0.1
(`emqx/mqtt-for-ai`, `specification/0.1/basic/mqtt_transport.md`) over A2A
v1.0.0 and is **Core Conformant**: retained discovery and presence, the
request/reply topic model and correlation, QoS 1, requester-generated `Task.id`
with retry dedup, multi-run continuation, the mandatory error mapping, and
`a2a-status`/LWT. It also implements the profile's observable SHOULDs:
`GetTask` after a stalled stream, a 30 s `stream_idle`, the optional
`a2a-context-id` property, and message/artifact file parts (`raw` base64 and
`url` references in JSON mode). Out of scope and not claimed: the Extended profiles
(pool/shared-subscription dispatch, JKU trust, broker-managed status,
observability, native binary artifacts, `ubsp-v1`, push notifications), durable
ordinary task state across a restart (the org approval inbox of rule 21 is a
slife extension), and a synchronous standalone-Message reply path.
Message and artifact `Part` content is text, `raw` (base64) and `url`; the
optional native-binary artifact mode is not implemented. Two implementation notes: the auxiliary requester connection uses
`{org}/{unit}/{agent}-out` (the identity connection is exact; the suffix names
the requester role), and the private `message` type is a harness chat shape, not
a profile message.

### 9.3 Agent tasks

`plugins/agent_task/` runs one run of the caller's conversation on a
description, and the answer comes back as a message. It is separate from a
subagent: it runs on a clone of the maker's context, has no address of its own,
records nothing, and accepts no second message.

Properties:

1. **A name.** `agent_task_start` refuses a duplicate name in the calling
   conversation. The name is the calling conversation's handle: the
   conversation that started a task is the one whose
   `agent_task_list`/`status`/`cancel` and answer see it — the agent's own
   conversation for the agent's task, the subagent's for a subagent's.
2. **A task's run is not written to the agent's database.** The task reads a
   clone of the maker's context and adds nothing to it. What the conversation
   gains is the answer, which the agent server records as a message.
3. **Every failure is a message.** A run that raises still has an answer to
   deliver.
4. **Background work is refused; a nested task is the prompt's rule.** A task
   runs one run and has no second run to receive a result from `_async`, and
   its `check_async` is the agent server's — so the loop answers a backgrounded
   call with the correction rather than stranding its result. `agent_task_start`
   stays in the list and the opening template says not to use it.
5. **`finished` means delivered.** A task's answer is its product and no copy is
   kept, so a task whose answer reached no conversation is `failed`.

**The maker is a conversation, not an agent name.** `agent_task_start` reads the
caller's whole `(agent, subagent)`, and that pair is the identity every hop the
task makes carries: the prompt (the agent's or the subagent's system prompt with
`agent_task.j2` appended), the model, the context restored and rebuilt, the
plan, and the tools' binding. A subagent that starts a task is asking for a run of *its*
conversation. A subagent's task whose record is gone fails instead of running: a
directory without `subagent.yaml` is not a conversation, and restoring it would
recreate the record-less directory that blocks the name.

A task runs one run, so it makes one rebuild; zero would make it the one run in
the system whose context nobody decided. That rebuild is **private**: the task's
`_context_select` (or the kind's select tool) runs on the clone `restore` read
and publishes nothing, so a task cannot move the conversation's live-context
state; the state a restart replays is the principal's. Its head is the maker's
system prompt — `system.j2` + `agent.j2` + the guide for an agent's task, or
`system.j2` + the guide + `subagent.j2` for a subagent's task — with
`agent_task.j2` appended last, plus the task variant of the fixed `user.j2`
message when the selected input policy has one; the task input arrives,
rendered from `agent_task_user.j2` (its name and description), as the
`_check_new_input` result under `as_tool_pairs` or as a `user` message under
`basic`. Being last, `agent_task.j2` explicitly overrides the maker prompt's
reply routing: a task's answer is its final reply, not a reply-tool call. It does not have the run that started
it, because `restore` reads the stored live context and a run's messages are
written only when it ends; the description must restate the last exchange.

**The five live-conversation tools are the task's own.** `_check_new_input`,
`attach_image`, `_context_trim`, `_context_select` and `context_usage` act on a
live run's message list — and a task is a live run, but not the one in the
agent server: the same conversation id, a different list, in a different
process. Their declarations stay the hub's and their bodies are the task's:
`_check_new_input` answers "nothing waiting", `attach_image` injects into the
task's own single user message, `_context_trim` compacts the task's own view and
never the agent server's loop, `_context_select` edits the task's clone with
`publish=False`, and `context_usage` answers the task's own estimate and
threshold. The task runs the same automatic passes as an agent server
run — the rebuild at its first boundary, and the kind runtime's `trim_call`
against `run.live.last_usage` and the task's window — because a task is one
run and records nothing: a run that overflows has no next run to recover on. Both servers reach the same rule and failure sentences through the
selected kind's runtime (`boundary_call` / `trim_call`); only the state they
adopt the answer into is theirs. The agent server refuses a call that names a run
other than the loop's running one, and the hub forwards the caller's run token
so that is decidable.

The answer is delivered as a message on the `agent-task:<name>` channel, with an
`[AgentTaskResult:{…}]` marker. **A task is `finished` only when its answer
reached the conversation that asked for it** — whoever calls gets the result
back. The agent's own task reaches its window: if no window is showing the
conversation, it ends `failed` and the log records why. A subagent has no
window of its own (§4.5), so its task's answer becomes a run of the subagent's
own conversation through the agent server's `send_message` (§4.5.5), and the
task ends `finished` when that run returns.

**A task can be watched while it runs.** The task server's management tool
`watch(name)` is the same read a subagent's conversation has (§4.5.6): an empty
`Snapshot` with the agent's plan, a `TaskBrief` with the description, the one
run's events, and `Closed` with its ending. A stopped task is answered with the
brief and the sentence its ending carried; a name the registry no longer holds is
a refusal. The run publishes through the shared watch hub, so a watcher that
joins mid-run is handed the events already produced.

**The acknowledgement is the write, not the record.** For the agent's own task,
`finished` means the window took the answer: `hand_over` returns when the words
are on their way down the window's stream, and the window submits them into the
conversation, which the agent server records as a run when that run ends. A
window that dies between the two leaves a `finished` task whose answer is in no
store. Closing that gap needs a second acknowledgement after the record, which
the hand-over design refuses: it is how one message becomes two runs. A
subagent's task has no window: `finished` means the agent server's
`send_message` returned, so the answer's run ran and is recorded.

**A probe may start one too.** `slife probe --channel agent-task` starts a task
as the target agent, waits for its state, and reads the delivered message;
`agent_task_status` reports state and never the result.

### 9.4 Scheduled tasks

`plugins/schedule/` starts work nobody asked for at the moment it starts. A
scheduled task is durable, timed, and repeatable; an agent task is ephemeral and
one-shot. The definition and the ledger are the feature.

`schedule/expressions.py` is the only module that knows cron. It owns the
timezone policy and the error contract: `day_or` makes restricted day-of-month
and day-of-week a union, and `strict` cross-field validation rejects `0 9 31 2 *`
before it is stored as an enabled task that can never fire. The expression is
five fields — minute granularity — because the poll's fire window nudges its
reference by one second, a step a six-field cron would cross into a future-dated
fire.

The data model is three SQL tables — `meta`, `scheduled_tasks`, and
`scheduled_runs` — holding a task, a run, and the agent the ledger belongs to.

| State | Meaning |
|---|---|
| `pending` | The run was written; the outcome is not known yet. |
| `ran` | The work finished and its answer reached the conversation (§9.3); the task's `finished_at` is the run's time. |
| `failed` | The work failed or was cancelled, the answer could not be delivered, the run could not be started or followed, or a stopped process left it in flight. |
| `missed` | The fire occurred while no instance was running — no process, or no window showing the agent — so nothing started. |
| `skipped` | An operator or the model closed a run that will not happen. |

A run is named by the moment it was due. The row is written before the window is
asked, so a fire cannot repeat. A window not showing the agent is `missed`; a
terminal that cannot be asked, or a dispatch that fails, is `failed`; a task that
finishes but cannot deliver is `failed`; a run whose outcome does not come back
stays `pending` and the next start's sweep closes it. A fire follows the wall
clock of its task's timezone: a repeated local hour is the same fire only if its
wall-clock reading equals the anchor's, because comparing instants alone would
fire twice in a fall-back hour. `next_run` applies the same rule, so a listing
never promises a fire the poll will not run.

The anchor is a compare-and-set in the ledger's update: a fire not later than the
stored `last_due` leaves it alone, so concurrent fires cannot move it backwards.
An anchor that is not a time (`julianday(last_due)` is NULL, from a hand-edited
ledger) is reset to this pass's moment rather than raising, and the skipped pass
is said in the agent's window.

The ledger is one file per agent. The shared process finds agents by walking
`agents/*/schedule.db` across every known home; a ledger carries its home,
because the home is a property of the request, never of the process. **A ledger
that cannot be opened is damage, and it hard-fails for the agent it belongs to**:
that agent's schedule tools refuse, naming the path and the repair, and the clock
reports it to that agent's window; every other agent's clock keeps running. An
ownerless file is skipped with a warning.

A fire is gated, then dispatched. A due window gets an ordinary agent task named
`<schedule task>@<due time>`, because the agent-task plugin files a task by its
name, so two overlapping runs are two tasks. A subagent's schedule tools act on
its maker's ledger (§4.5), so every fire starts the maker's agent task. The
schedule plugin is the caller, so it receives the task id and can close the run
when the task ends. No run is opened and no model call is spent: a trigger run
would ask a model to press a button the plugin can press itself. An agent-task
plugin that cannot come up is a scheduler that cannot run, and the launch order
reflects that dependency.

The clock is a poll: a fire is noticed up to `pacing.schedule_poll` (30 s) after
its due moment, and a finished run closes on the next pass after its task ends;
`ran_at` is still the task's own `finished_at`. Tasks fire only while slife is
running. On startup the sweep closes runs left open by a stopped process — a run
with no task was never started and is `missed`; one that names a task is
`failed` — and the poll records the newest missed fire for each task. A run
caught inside the dispatch round trip carries a dispatching marker written before
the peer call; the sweep resolves it against the agent-task plugin by the run's
name: a running task is adopted, an ended one supplies the ending, and one the
plugin does not hold is `failed`. `schedule_run_now(name, due_at)` re-runs a
missed or failed run; `schedule_run_skip` closes it. Nothing announces it; the
ledger holds the answer.

A task's `timezone` is an IANA name. Leaving it out uses the machine's clock as
it is now, which does not follow a daylight-saving change.

## 10. Terminal

### 10.1 Connections

The terminal is a client and serves nothing. It holds no conversation state, no
provider knowledge, and no API key. It maintains one connection per owning
server — the held ones for the window's lifetime, short-lived clients for the
dashboard's reads and actions (§10.2.1):

| Connection | Client | Direction |
|---|---|---|
| Agent server | `AgentClient` | The window asks: `send_message`, `transcript`, `reset`, `models`, `subagents`, `async_tasks`, `cancel_async_task`, `answer_approval`, `answer_surface`, `watch`, `switch_model`. |
| Terminal inbox plugin | `WindowClient` | The window is asked: `attach` is held open and messages are pushed down it. |
| Mesh plugin | `MeshClient` | The window holds a place: `join` is held open while the agent is online. |
| Tool hub | `ServersClient` | The status bar reads the server count (`servers`, `fresh=False`); the dashboard reads the rows, the catalogue (`tool_catalogue`) and the load/unload verdicts (`tool_load` / `tool_unload`). |
| Agent-task plugin | `AgentTaskClient` | The dashboard lists and cancels the agent tasks (`agent_task_list` / `agent_task_cancel`); a watch screen opens its own client for `watch`. |
| Schedule plugin | `ScheduleClient` | The dashboard reads and acts on this agent's ledger (`schedule_list`, `schedule_runs`, `schedule_run_now`, `schedule_run_skip`) with the agent's identity in `_meta`. |
| Family plugins | `FamilyClient` | The dashboard switches one MCP or REST entry on or off (`mcp_set_enabled` / `rest_api_set_enabled`), identifying the family it reached. |
| Peer network plugin | `PeerClient` | The dashboard reads the roster (`peer_agent_list`) with the agent's identity in `_meta`; it never calls `join`. |

`plugins/tui/server.py` is an ordinary plugin with one session per agent. The
window attaches to it and holds the call for as long as it is showing a
conversation. Two windows on one machine are two sessions. A session lives
exactly as long as the call that opened it; closing the stream cancels the
handler behind it, so a window that was killed stops counting. A message handed
to an agent with no window is refused by name (`NO_WINDOW`).

### 10.2 Rendering and state

- **Markers are stripped for display** by the reader that knows the vocabulary.
- **The channel prefix is decided in one function.**
- **A tool call is drawn as a line with its argument.**
- **Harness lines come from one place** (`libs/harness/notes.py`), a library's
  rather than the terminal's: a daemon that composes a presence line must not
  import the window's package.
- **Widgets are mutated only in Textual's message pump.** A callback from a
  transport posts a `Message` and never draws: a widget written from the
  transport's task can jump ahead of deltas already queued, so a harness line
  lands above text streamed before it.
- **A tool panel has four states**: `running`, `done`, `error`, and
  `interrupted`. `interrupted` is about the run rather than the call: the run
  ended, was cancelled, or failed while the window was waiting, so no result
  exists and none is coming.
- **The plan is a strip above the prompt**, hidden when empty. It is read once
  with the opening history and updated by a `plan_write` call that succeeded.
  Its four statuses are the model's claims, not the harness's measurements, so
  `done` is not drawn in the colour a verified tool result wears. A plan longer
  than the strip's cap scrolls inside it.
- **A question is never hidden by a view.** An approval or signature row is
  mounted on the transcript of the screen in front (the window's or a watch
  screen's); a blocking surface waits in the fixed strip above the plan, so the
  conversation stays readable while the run is parked. Only one question is open
  at a time. The dashboard is not a question and never hosts one: the dashboard
  panel and the surface strip share the slot above the plan and are mutually
  exclusive — a question arriving while the dashboard is open closes it first;
  `Ctrl+D` on a surface abandons the surface first (the same cancellation as
  `Esc`), and is refused while an approval or signature row is pending
  (§10.2.1).
- **The status bar's key hint names the few keys a person presses without
  looking**: `Esc`/`Ctrl+C` interrupt, `Ctrl+N` new, `Ctrl+D` dashboard,
  `Ctrl+L` mode, `Ctrl+C` quit. The dashboard's own keys live on its footer
  and in the README; the old `Ctrl+S`/`Ctrl+O` pickers are gone.
- **A connection has two states on screen**: online and offline. The reasons
  live in the status tool. A run that dies at the transport puts the bar
  offline — the client's link is what it reports, not the exception — while a
  refusal that left the link up is the transcript's error alone.
- **The status bar's agent name carries the post this run holds.**
  `jack.coder.dev` is post `coder` in profile `dev` — the spelling `--post`
  takes — and a classic run is plain `jack`. The claim is read at each refresh,
  so `peer_agent_take_post`/`peer_agent_leave_post` move the bar with the role
  rather than with the flag the window started on.
- **The status bar's `tools` count is loaded/total**, both from the hub's answer
  to one ask. The window replaces both with the pair the last model call was
  built from.
- **The status bar's `servers` count is ready/on over the operator's MCP/REST
  sources only.** slife's plugins and the jobs folder are machinery, and a
  plugin that is down is already a failed run. The count is read from the
  hub's own `servers` tool (`fresh=False`) at start-up and after each run,
  repeated on `pacing.status_poll` while anything is still connecting and
  stopping when nothing is — a settle loop, not a heartbeat. The denominator
  leaves switched-off entries out; one failure is named and several are
  counted, because the bar is a row rather than a table. A read that fails
  draws nothing rather than `0/0`; the hub's tool stays synchronous for the
  model, and only the display asks for the cheap answer.
- **The status bar's context figure is the last model call's**, reported by
  `UsageReported` as each call ends and settled by `RunFinished`. It follows a
  run's calls rather than waiting for the run to end, and it is never the
  run's bill.
- **Model output is plain text.** Nothing a model produces is parsed as markup.
- **A restored conversation is the server's.** `transcript` is read once when the
  window opens; the window keeps no copy. A failed read is not an empty
  conversation. **A stored run whose body is unreadable is drawn as damage**,
  not as an empty exchange, and the restored count counts only what was drawn
  (§8.1).
- **A rebuilt conversation uses the live drawing calls**, not a second rendering
  vocabulary.
- **The display has two modes, `classic` and `live`, from `tui.display:`.** The
  agent runs identically in both; both draw the restored history at start-up.
  `classic` is the event transcript unchanged — rebuilds and compactions do not
  redraw it. `live` is special: each `ContextRebuilt` redraws the history from
  `transcript` above the running run's anchor (keeping its widgets), and each
  `ViewCompacted` hides the messages whose live ids it carries; a rebuild or
  the next run restores the whole view. **The classic widgets stay mounted,
  parked, while live shows its own redrawn history**, so toggling back to
  classic restores the messages live had dropped or hidden.
  `Ctrl+L` toggles the mode, the status bar shows it, an open dashboard's
  Overview re-renders, and the choice is written back to `tui.display:`.
- **`Ctrl+N` clears the conversation.** It cancels the running run and every
  queued submission, calls the agent server's `reset`, empties the transcript,
  the plan strip and the context figure, and opens a new conversation under the
  same name. A message sent while the reset is in flight waits for it before
  sending or drawing. A `ToolError` refusal leaves the transcript up and draws
  the reason (the link is up and the conversation is still there); a transport
  failure puts the bar offline and empties the window anyway.

### 10.2.1 The dashboard

`Ctrl+D` shows `DashboardPanel`, a focusable `VerticalScroll` mounted in the
window's own screen between the surface strip and the plan strip — hidden
until shown, capped at 50% of the window, scrolling inside, like the surface
strip. Its tab bar is a docked first `Static` (`#dashboard-tabs`) above the
scrolling body (`#dashboard-content`), so it stays visible and clickable while
a long section scrolls under it. The transcript stays readable above it and
the prompt stays mounted below it; the panel is a view, not a pushed screen,
so no screen stack is involved and a watch screen can still be pushed over it.
`Ctrl+D` toggles it and `Esc` (while the panel has the keys) closes it and
returns focus to the prompt. The panel is a view, not a modal: focus moving
out of it (clicking the prompt or the transcript, or `Tab` from the panel)
does not close it — the keys follow the new focus and the panel stays open,
and clicking the panel gives it the keys back. Every section is a read-through
to the server that owns the
fact. `←`/`→` walk the sections (`overview`, `models`, `mcp`, `rest`, `tools`,
`subagents`, `tasks`, `async`, `schedule`, `peers`); `↑`/`↓` move the row
cursor (or scroll a read-only section); `Enter` runs the row's primary action
and `x` its secondary action when one exists; `r` re-reads every section;
`Esc` closes (cancelling a waiting confirmation first). Clicking a tab
switches to that section (the cell span of each tab is recorded when the bar
is drawn) and clicking a row moves the cursor to it; clicks on the border, the
scrollbar or empty lines only take the keys. Every listed row carries a
1-based ordinal, right-aligned within its list; the schedule numbers its tasks
and recent runs as two separate lists, and the read-only peers are numbered
too. The Tools section marks loaded rows with `*` (unloaded rows carry no
mark) and lists loaded tools before unloaded ones, each group in the
server's order; when the catalogue re-read after a load/unload re-sorts the
rows, the cursor follows the toggled tool by name. Row descriptions (MCP/REST
servers, tools, agent tasks, scheduled tasks and peers) are one-line previews:
whitespace and newlines collapse to single spaces, and a description longer
than 60 cells is clipped with an ellipsis. Rows are located by their
wrapped
visual lines — `Text.wrap` at the body's content width, the same call
`RichVisual.get_height` uses — so a long description that wraps keeps the
cursor's scroll target on the row the reader sees, and `PageUp`/`PageDown`
count only the body lines below the docked tab bar. Actions that start work, stop work
or close a run ask first (`y`/`n`); reversible switches — the model, a
server's `enabled`, a tool's load state — run directly. One section's failing
server is one red line in that section; the others still draw. `Ctrl+D` is
`priority` because the prompt's `TextArea` binds `ctrl+d` to delete-right
(`Delete` still deletes right), and the key is deliberately not yielded to a
surface's focused field; app `Home`/`End` are disabled while the panel has the
keys so its own bindings run. On an active A2UI surface `Ctrl+D` abandons the
interaction first — `answer_surface` cancelled, the same resolution `Esc`
gives — and then opens the panel in the slot it freed; opening is refused
while an approval or signature row is pending or while another screen is in
front, and the refusal is decided before any abandon so a key that cannot open
the panel does not cancel a surface on another screen. Closing the panel —
`Esc` or `Ctrl+D` — cancels the local wait for an action in flight; the call
already sent may still apply on its server, which the next read reflects.

**The panel and a blocking surface are mutually exclusive across time.** They
share the slot above the plan: `_ask_surface` closes the dashboard first,
`Ctrl+D` on a surface abandons the surface before opening the panel, and
`_mount_approval`/`_mount_signature` close the panel too. Closing the panel
drops any pending confirmation and cancels reads in flight; an action already
sent may still apply on its server, which the next read reflects. The eight
section reads start together and each draws when its own answer lands, so one
slow server leaves only its own section loading.

The panel depends on a narrow source protocol implemented by the window; the
window owns the clients and actions, the panel owns display, navigation and
confirmation. The actions call the owning implementations rather than second
ones: model switching is `model_switch` (the note is still written to the
window's transcript and the bar still follows), watching pushes the existing
watch screen, a server switch is `mcp_set_enabled` / `rest_api_set_enabled`,
a tool load/unload is `tool_load` / `tool_unload`, task cancel is
`agent_task_cancel`, async cancel is `cancel_async_task` (§5.2.3), and the
schedule actions are `schedule_run_now` / `schedule_run_skip` (the skip's
note is `skipped from the dashboard`). A watch screen opened from the panel
leaves the panel open underneath; closing the watch re-reads the panel. When a
watch screen closes with a question pending, the panel gives way to the
question and stays closed.

### 10.3 Approval

A tool call carrying `_approve` parks the run and asks the window through
`ToolApprovalRequested` on the progress channel. The answer is a call of its own
(`answer_approval`), because the run's channel runs one way and the call cannot
wait on state the server holds per conversation. Losing the race is not an
error: the run may have ended a moment earlier. A refusal mounts no tool panel,
because a panel that appeared and then said "denied" would tell a reader the tool
ran.

**The answer names the request, not the tool call.** The event carries a token
minted when the question is asked; the answer presents it, and the waiting table
is keyed by it. A provider's call ids are unique only within one response, so a
delayed answer keyed by one could decide a later call that reused it. A blocking
surface follows the same rule (`SurfaceRequested` token, `answer_surface`).

**A request nobody was told about is a refusal, not a wait.** A progress event
that cannot be written means no client saw the question, and a client that hears
it and never answers is bounded by the approval deadline; both refuse the call
and leave the run executing. The row is mounted on the screen in front, so a
watch screen does not hide the question it covers. **A run's end settles the
row it left pending** — a finish, a cancellation and a failure alike.

**A `_approve` value that is not one of the three shapes is the call's
answer.**  A list, a number, or an object with a missing or unknown key is
refused before dispatch, the same rule a bad `_timeout` follows; a shape the
reader does not understand must not become a local approval.  The `_approve`
set a conversation advertises is its profile's: classic keeps the boolean
schema, org adds the post and class forms.

**In an `org` profile the local request reads staffing.**  A local request on
an unattended post is refused at once — the sentence names the delegation
spelling — instead of parking the run for `deliver.approval`; a post cannot
approve its own call.  A subagent is not a post and keeps the classic branch.
The staffing read comes first, whether or not the caller declared `watched`: an
unattended post refuses the local request even on an unwatched channel.
A delegated request is a task to the named post: the requester registers a
waiter before it publishes, the approver's terminal is the verdict, and a
timeout or an unreachable post is a deferral — never a local approval.

**A file approval carries the file.**  A delegated request attaches the files
the gated call's path-valued arguments name — the ones that exist, inside the
§9.2 caps — so the approver's model reads them and a `human` signer's row lists
each one by name and path.  The verdict does not return a file: an approval's
answer is its decision.  An ordinary task may return files with `completed`.

**A `human` class is a person's signature, not a model's answer.**  The
approver's writer resolves the class under its own home; a `human` class on an
attended post posts a signature request to the terminal (`sign`), the person
answers (`answer_sign`), and that verdict is the task's terminal.  A headless
or absent post rejects it with the sentence that says to send it to an attended
post.  The model never sees the request, and `peer_agent_task_response` refuses
a `human` record (§9.2, rule 20).

### 10.4 Interface language

The terminal is bilingual: English and Chinese. It is the only bilingual part of
the system. Detection is the operating system's answer, read once at import:
Windows' UI-language API (the C locale carries the region, not the interface
language); elsewhere `LC_ALL`, then `LC_MESSAGES`, then `LANG`, most specific
first; Chinese locales select Chinese, everything else English; any failure
degrades to English.

`--lang` overrides detection and is applied before anything is built. The
translation layer is one accessor over a two-language table
(`libs/harness/i18n.py`), shared with the harness lines a daemon composes; there
are no catalog files and no dependency. A missing key or placeholder raises at
the call site rather than rendering a blank slot.

Always English, whatever the flag says: the system prompt; harness and plugin
tool schemas; job schemas and result strings; every log line; external text; and
tool labels, because a translated label would put the screen and the tool list in
disagreement. Key caps (`Esc`, `Ctrl+N`) remain English. A counted noun is two
entries in the table, because `str.format` has no plural machinery.

A daemon composes the lines it sends (a peer coming online) in its own process,
so it follows the OS locale rather than `--lang`; a machine whose OS language
and `--lang` agree never sees the difference.

### 10.5 Unattended operation

An agent is on the peer network while a window holds its `join` call. The window
is also the ingress: a channel's hand-over goes to the window, a scheduled fire
asks the window, and a task's answer goes to the window, so without an attached
window — displayed or `--headless` — an agent is offline and inbound work cannot
become a run.

`--headless` runs the same `SlifeApp` with Textual's headless driver: the same
connections, the same queue, the same runs, the same prompts, nothing drawn; the
start-up report is still printed. The one thing the flag passes the window is
`watched=false`: nobody can answer an approval row or fill a surface, so its
runs follow the no-person rule of §7.7 — `_approve` runs unasked (on an
unattended org post, the staffing refusal stands) and a blocking surface is
refused at once. The model is told that nobody is there: the flag is written
into the agent-name claim, which the agent server reads to render the system
prompt. The same sentence names the tools a reply leaves by, because prose
reaches nobody.

**Staffing decides who can sign.**  A `human` approval class is answered by a
person at the approver's window; a headless or absent post rejects it with the
sentence that says to send it to an attended post, and an org profile's local
`_approve` refuses a headless post outright rather than parking for the
approval deadline.  The signature is the person's answer to a row, not a model
call (`slife.libs.harness.signature`).

The output is deliberately nothing. Messages are recorded, so a window opened later
restores the conversation, and presence is on the mesh where peers see it. Ctrl+C
stops a headless run; the broker's last will publishes the offline card.

`slife probe` has three roads and one answer contract. `--channel a2a` (the
default) is an A2A requester: one `task_request` to whichever window holds the
agent's name, and the model's `task_response` is the answer. The target's mode
changes its prompt and approval handling, not the probe; its retry ladder is the
readiness wait for a window that has not joined yet. `--channel agent-task` asks
through an agent task (§9.3), and its delivered `agent-task:<name>` message is
the answer. `--channel tui` submits the message to the agent's window exactly
as a person's typing (`tui`), and the next stored run that ends after the
submission is the answer — the run it started, or the running run that folded
it in. The container's one-shot entrypoint runs the default A2A road.

**The tui road is the window's own.** It submits on the window's channel and
takes the first run written after the pre-submit mark; the agent-task road
reads its task's named delivered message, and the A2A road's `task_response` is
the per-request completion.

### 10.6 Surfaces

A **surface** is an interactive screen a tool produces and the window draws. The
core carries it as an opaque envelope — `kind`, `version`, `lifecycle`,
`payload` — plus a `blocking` flag; it never imports a renderer or reads the
kind. A tool returns it out of band in `ToolResult.meta` (`slife/surface` and
`slife/blocking`), and the gateway, hub, and tool client forward the pair
without interpreting it.

A **blocking** surface (v1) is approval-shaped. The loop hands the envelope to
the injected surface callback; the agent server emits `SurfaceRequested` on the
run's progress stream and parks on `Loop.surfaces[request_id]`, the request
token minted for it (§10.3); the window answers with `answer_surface` naming that
token, and the submitted action becomes the tool result. The
callback exists only for a `watched` run, so an unattended channel refuses the
call rather than parking on a window that is not there.

The window draws it as a strip above the plan, not as a modal: the
conversation it asks about stays readable and the prompt stays reachable while
the run is parked. **Leaving the surface abandons the interaction**: `Esc`,
`Ctrl+D`, or focus moving outside the panel (clicking into the prompt to type)
all resolve it as a cancellation (`answer_surface` with `cancelled`); focus
moving between the form's own controls is not leaving, and the check runs
after the refresh against the generation of the surface that showed it. The
strip is the scroller, so a long form scrolls inside it. **The renderer lays a surface out
for a character grid rather than a page**: a field is one line with its label
beside it, every control is one row, a Column spends no blank rows between its
children, and a Card is a left rule rather than a box. The components map as:

| A2UI | Terminal |
|---|---|
| Text | `Static`; `caption` is muted italic |
| Row / Column | content-sized groups; `weight` shares a Row's width |
| Card | a left rule |
| Divider | `Rule`, on either axis |
| Button | one-row compact button; label in brackets, `primary` on the accent, `borderless` an underlined link |
| TextField | one-line `Input`; `longText` is a three-row `TextArea` with its label above |
| CheckBox | `[ ]` / `[✓]` |
| ChoicePicker | compact `Select`; `multipleSelection` is a column of checkboxes |
| Slider | the renderer's one-row bar: arrows and Home/End move it, a click takes the value, `steps` snap it |

A blocking surface must contain a reachable Button with `action.event`; the
plugin refuses one the user could not submit, with a sentence the model
corrects from.

The window's **surface registry** dispatches on `kind`; `a2ui` is its first
renderer. A2UI lives in three places: `libs/a2ui` (the terminal catalog and
validation), `plugins/a2ui` (`ui_catalog`, `ui_surface`, and the `a2ui:` family),
and `tui/a2ui` (catalog components as Textual widgets). The core imports none of
them. The catalog is a family, not a constant: `a2ui.catalog` names the shipped
terminal catalog or a JSON document; the plugin and the renderer load the same
one, and a catalog naming a component the terminal cannot draw is refused. The
supported components are Text, Row, Column, Card, Divider, Button, TextField,
CheckBox, ChoicePicker, and Slider; media are out.

A surface is **ephemeral**: the message store keeps the tool call and its result,
there is no `messages.db` field, and no screen is replayed. The envelope's
`lifecycle` is the extension point for persistent surfaces, whose action is a
user message rather than an answer call.

## 11. Configuration and environment

### 11.1 Configuration file

One `slife.yaml` and its sibling `context.yaml` inside a home, and one
`machine.yaml` per machine. `slife.yaml`'s sections are the system's per-home
vocabulary; context engineering is `context.yaml`'s tree of surfaces
(`input`, `tool_schema.tool_load`, `messages.tool_result`,
`messages.live_context`), each defining and selecting its own policy (§5.5):

| Section | Reader |
|---|---|
| `providers:` | The agent server, model backends, and the terminal's status bar; `providers.default:` names the starting model |
| `a2a_subagent:` | `slife-agent` and the local network plugin: the local network's broker and `org` |
| `embeddings:` | The context store, the cabinet, and the tool hub; `embeddings.default:` selects the provider |
| `a2ui:` | `slife-a2ui`, and the terminal renderer |
| `mcp:` | `slife-mcp-tools`, and the tool hub for its source names |
| `rest-api:` | `slife-restapi-tools`, and the tool hub for its source names |
| `cli:` | `slife-cli` |
| `skills:` | `slife-skills` |
| `media:` | `slife-media` |
| `a2a_peer_agent:` | `slife-a2a`, the terminal, and the CLI: the remote network's broker, `org` and `unit` |
| `organization:` | The agent server (the prompt), `slife-a2a` (the card, the roster and the remote mesh namespace), and the CLI (`--post`) |

**The machine file is `~/.slife/machine.yaml`**, or the path
`SLIFE_MACHINE_CONFIG` names; a home that is a checkout (§11.3) reads the
checkout's own `machine.yaml`, so the file moves with the code that reads it. It
holds the sections whose reader is one shared set of plugins, so they cannot
differ per home:

| Machine section | Reader |
|---|---|
| `servers:` | The launcher, every plugin, the terminal, and the CLI |
| `file-tunnel:` | `slife-file-tunnel`; `file-tunnel.default:` selects the provider |
| `wsl_port_offset` | The config loader |

A home `slife.yaml` that writes one of those keys is refused by name, with the
machine file it belongs in. An absent machine file is the built-in defaults, not
an error. **Brokers are home keys**, not machine ones: a machine may run several
broker instances, so `a2a_subagent:` and `a2a_peer_agent:` each name their own
`provider`, `host` and `port`. `a2a_subagent:` requires all three and its
presence enables the local network; `a2a_peer_agent:` may leave the three out to
share `a2a_subagent:`'s address, and a remote mesh with neither is refused.

`default:` is a key of the section it chooses from — `providers.default`,
`embeddings.default`, `file-tunnel.default` — never a section of its own. Every
section has one owner, and that owner reads the section in full. A value another
process also reads is a shared fact, stated rather than accidental: the plugin
reads its own address from the machine file's `servers:`; the agent server resolves
`provider/model` from `providers:`; the agent server, the agent-task server and
the context plugin all read the selected `messages.live_context` policy in `context.yaml` — its
two halves are the rebuild and the compaction of the same conversation; the
tool hub reads the selected `tool_schema.tool_load` policy, and the harness and
the cabinet read `messages.tool_result`; the terminal holds its own
`a2a_peer_agent:` mesh connection. No other section is read by a second process.

`wsl_port_offset` is a top-level number in the machine file rather than a
section. It moves every configured server port, and only inside WSL's mirrored
networking, where the
Windows and WSL loopbacks are one address space and an unshifted second stack
would be silently reused. It defaults to 100 there and `0` disables it. The
shift is applied by the config loader, so every process resolves the same
addresses; the MQTT broker is not shifted, because it is the mesh's rendezvous
rather than an instance endpoint. **`wslinfo --networking-mode` is the platform's
answer; when it cannot answer, the mode is guessed from
`/sys/class/net/loopback0` and `slife status` says so in `warnings`**, because
that guess decides every port.

An absent section takes its built-in default, not an error. For a capability
whose default is empty that means *off*: no `a2a_peer_agent:` means the machine is
not on the peer network; no `media:` providers means the four media tools are
present but refuse, saying what to add.

`organization:` is opt-in, and **a run without `--post` is classic** — no
charter, no membership, and no card or roster change. Each entry under
`profiles:` is one organization: an optional `mesh: {org, unit}` and `posts:`,
each post with a required `description`, an optional `principal`, and
`approvals: {class: machine|human, default: ...}`. An approval level is one of
the two words, and a class nobody writes takes the default (`human` when no
default is written). `--post coder.dev` takes post `coder` in profile `dev`;
a bare post is resolved against the only profile when there is one. There is no
`active:` — a profile is the run's choice, recorded in the claim — and
`--org` is gone with it. A profile's `mesh:` moves that member's remote mesh,
per the claim, so two agents on one home may meet in two namespaces;
`peer_agent.org/unit` remains the base and the organization document's
rendezvous. The subagent network's unit stays the agent's name. The section is
read per call by its readers.

**A broker-sourced section is the domain's document.** `source: broker` takes
`profiles:` from the retained document at
`$slife/v1/organization/{peer_agent.org}/{peer_agent.unit}`, cached by the peer
plugin under the machine's runtime directory; local `profiles:` are refused.
**The cache is keyed by the whole domain — the broker address and the
namespace** — because `a2a_peer_agent:` is a home's section: two homes on one
machine may meet in the same `{org}/{unit}` on two brokers. The plugin keeps
one wildcard subscription per broker its known homes are configured for (one
connection serves every namespace there), so a home the daemon was not started
by still has its document kept current.
`publish: true` is the other end: this home's profiles are the authoritative
ones, the peer plugin republishes them on start and on change, and a document
another home published is refused without an explicit takeover. The two are
mutually exclusive.
A profile name is the half after the last dot of `--post post.profile`, so it
is letters, digits, `_` and `-`; a post is named in `_approve`, so it follows
the mesh identifier alphabet (letters, digits, `_`, `.` and `-`). Both are
refused at load rather than becoming a role no approval or command can name.

`providers:` and `embeddings:` are not switches and have no defaults. The file
must name at least one provider and at least one embedding provider; an absent or
empty section is refused. A built-in provider was a machine calling an address no
file mentioned, and the built-in local embedder was an endpoint the file never
named; both are gone.

A present but invalid section is refused by name at load: an unknown provider, an
unknown `api`, a port that is not a port, a machine `servers:` host that is not
a host or not loopback, or a switch written as anything other than `true` or `false`
(YAML 1.2 made `no` and `off` plain strings). **A key no reader takes is refused
too**: a misspelt `displa` fell back to `classic`, the silent ignore the loader
forbids. An `mcp:` entry may name only the fields of its own transport
(`command`/`args`/`env`/`cwd` for stdio; `url`/`headers` for http), and an
`mcp:` or `rest-api:` name may not be `skills`, `cli` or `job`: those are the
document sources' names, and an entry under one would shadow the source in the
hub. An empty value of a required entry key is the same absence as leaving it
out.

**Loopback is the security boundary, and it is a check.** Every plugin is
unauthenticated Streamable HTTP, so `servers.<name>.host` takes `localhost`, a
`127.0.0.0/8` address, or the loopback IPv6 address `::1` only, and a
hand-started server's `--host` is refused the same way before it binds: a bind
beyond this machine would let the network call `job_set`, `mcp_set` and
`model_set` — arbitrary code and configuration edits — with no credential. An
IPv6 host in a URL is bracketed (`http://[::1]:24000/mcp`), because a bare
literal beside a port is not addressable.

The file is read per run for everything a conversation can see, and cached by
identity: a reader asks whether an edit happened with one comparison rather than
a watcher or a lock.

### 11.2 Secrets

A value may be a literal, used as written; or `${VAR}`, resolved through the
shell environment, then credstore's OS keyring. Resolution is lazy: a process
nobody calls never touches the keyring, and the loader defers every `${VAR}` in
a tool server's `env:`/`headers:`, a `rest-api:` entry, a tunnel's options and a
`skills:` entry. The process that consumes the value resolves it, so a locked
keyring fails the one call that needed the value rather than every config load on
the machine, `slife down` included.

**An unresolved reference is left verbatim, and the use fails.** Loading does not
block on a missing secret; the consumer decides: a provider or media call refuses
naming the reference, a tool server's entry is left out of the connection with a
warning, so an absent variable reaches a child that knows how to handle one, and
a skill reports it missing. A store that is present and refuses — a locked
keyring — raises instead, because reading that as "not found" would send
`${VAR}` as the secret. `config.unresolved_reference` is the single reader of
"this is still a reference"; a reference MUST NOT travel as the secret.

**Output protection covers credstore's values, and only those.** A credential
resolved from credstore is registered in the resolving process and masked in
every surface that leaves it: tool results, tool descriptions, refusals, and log
lines, uvicorn's access log included. The mask shows the first four and last four
characters when at least as many stay hidden, otherwise `***`; a value with a
control character is masked whole, and a value shorter than eight characters is
not registered. An environment variable or a literal in the config is the
operator's; protecting every secret was attempted, and the variety of shapes made
it a maintenance burden.

### 11.3 Data directory

A home is a data directory: `slife.yaml`, `context.yaml`,
`skills/`, `jobs/`, `agents/` (one directory per agent), and `agents/tools.db`
(the shared catalogue). `--data-dir` and `SLIFE_DATA_DIR` name the home. A
child process is spawned with the resolved directory, so a relative path cannot
be re-resolved underneath the working directory it is given.

A directory may hold several agents. They share its configuration, its skills,
and its catalogue; the tool set is the configuration's. A name is not a property
of a directory: `--agent jack --data-dir D` names the agent and says where its
files go, and which directory a name used previously is not remembered.

An `org` profile gives an agent a durable approval inbox beside its conversation:
`agents/<name>/a2a-inbox.db` (§9.2). A classic profile creates none.

The default location is the working directory when its `pyproject.toml` names
this project; every other working directory is production and uses `~/.slife`,
and a subdirectory of a checkout is production too. A marker that cannot be read
is refused rather than read as an installation.

The machine config follows the home: one that is a checkout reads the checkout's
own `machine.yaml` beside `slife.yaml` — the same `checkout_root` test, asked of
the home rather than of the working directory, so a client and the servers it
spawns (whose home arrives as `--data-dir`) resolve one file. A checkout is
therefore never paired with the copy an older installation seeded in
`~/.slife` (a key the checkout dropped would refuse startup).

### 11.4 Runtime directory

The runtime directory is `~/.slife/runtime`; `SLIFE_RUNTIME_DIR` overrides it.
It contains:

```text
<runtime>/
  servers/      a record per running server: pid, url, config
  logs/         what each server printed, one file per server and per
                external stdio entry (plus a rotated <log>.1)
  locks/        per-endpoint start locks
  agents/       agent-name claims
  clients/      which clients use the shared servers (pid, agent, start token)
  homes/        data directories this machine has used
```

The runtime is machine-wide because the servers are machine-wide. A copy per home
could only disagree with the others: a second data directory reporting a stack it
could not see, two launchers cold-starting one port, or a claim lost to whoever
looked in another folder. The runtime is reconstructible: deleting it causes the
next start to rebuild what it needs.

### 11.5 Per-home state in shared servers

A plugin is shared, so the process that writes an agent's file is generally not
the one started with `--data-dir`. The home a call belongs to travels with the
call: `audience.py` puts it in the call's `_meta`; `ServeTheCallersHome`
establishes it for the length of the call; `protocol.Peer` carries it on every
hop. `paths.home()` resolves a file against the caller's home; a plugin's own
configuration, records, and logs keep using `paths.data_dir()`.

A start-up touches no home's stores: per-home work happens on the call that is
for that home — the context plugin syncs a store on first use, with that home's
embedding model, and a file or configuration this build cannot read fails that
call. Starting a daemon is not a reason to walk the machine's other homes.

Everything a plugin derives per home is kept per home: a home's catalogue, the
declarations the hub holds, and the model list it resolves.

A home is created when an agent starts in it. The client records the directory,
creates `agents/`, `skills/` and `jobs/`, and asks the hub for the home's tool
list. That call creates `agents/tools.db`, because the hub is the file's only
writer. A catalogue is complete when it is opened: the hub's own links are the
machine's, and what they last listed — with any machine-wide `error` verdict
recorded since — is written into every home's catalogue, seeded as the home
opens. Only declarations are per home.

### 11.6 Family connections and per-home state

A family's connections are per name, not per home. An `mcp:` or `rest-api:` entry
is a process on the machine; whether two configured entries are the same server
is decided by the name.

- The first home that switches an entry on starts it.
- Every other home naming it holds the same link and reads one listing.
- What stays per home is what its own section says: `enabled`, `description`, and
  therefore what it declares.
- One home switching an entry off does not switch it off for another.
- Two homes naming one entry with different commands is reported; the running
  server is used.
- An edit through a management tool reconfigures that server for every home
  holding it.
- A link is closed when the last home lets go.

### 11.7 Records and logs

A daemon writes a log under the runtime directory and records that it is running.
`status` reads the records; `down` stops only what it can prove is ours. A failed
start reports the end of the log, because a real error message is worth more than
a status code. The startup report goes to stdout; a plugin's own output goes to
its log. The server's own first line names its address, pid, data directory and
config, and a line at shutdown closes the run.

**The record is part of the start.** A server or client whose record or claim
cannot be written does not run unrecorded: `status` would not see it and `down`
would have no pid to stop, so the start fails naming the path. A record that
exists and will not parse is the same damage read from the other side —
`status`, `down` and `live_clients` fail naming it rather than reporting a live
daemon as absent. A missing record is the ordinary first start.

**Logs are for tracing, so every line is placed.** The format is
`time level logger: [agent/subagent run=<token>] message`. The conversation is
established by `TraceMiddleware` from the call's `agent`/`subagent` arguments and
the run from the call's `_meta` (`audience.ROUND`); both are carried in
`contextvar`s and put on every record by `TraceFilter`. A line outside a run has
no token, and a line outside a call has no prefix. The prefix names the
conversation the call is *about*; for the a2a send tools that is the recipient,
not the caller.

One line is written per run on every ending — success, failure or cancellation:

```text
run_done agent=… subagent=… run=… token=… model=… stop=… iterations=… \
prompt_tokens=… completion_tokens=… cache_read=… cache_creation=… \
messages=… elapsed=…
```

`prompt_tokens` and `completion_tokens` are the bill's two halves; `cache_read`
and `cache_creation` are its breakdown, so a cache-hit ratio is read from this
one line. A cancelled run reports the model calls that completed before the cut.

`token` is minted when the run starts, before the run writes anything, and
travels on every hop's `_meta`; every process's lines for that run carry it in
their prefix. `run` is the stored row's rowid, which exists only once the row
lands — a cancelled run can have `run=-` and still have a token. Reading one
run across the agent, context and model logs is a grep for its token;
`run_done` is where the token and the rowid are joined.

One line is written per **foreground** tool call:
`tool_call name=… ok=… elapsed_ms=… result_chars=…`. Arguments and result text
are not logged; the transcript is where words live. A background call is logged
by `libs/harness/async_tasks.py` when it is scheduled and when it finishes.

The root level is INFO. `SLIFE_LOG_LEVEL`, read per process, raises it; a value
that is not a level logs at INFO and is named in `slife status`'s `warnings`.
HTTP libraries, provider SDKs, FastMCP and `uvicorn.access` are pinned to
WARNING: their debug output can carry credentials, and an access line is one line
per MCP request. `uvicorn.error` stays at INFO for the run boundaries. The
FastMCP banner is disabled.

A log is written as UTF-8 (§12.3) and masked at the formatter (§11.2). At startup
a log larger than its ceiling is renamed to `<log>.1`; the previous run is kept,
not deleted. An external stdio entry's child writes its own log under `logs/`
(`mcp-<name>-<digest>.log`), so a crash or start-up chatter is attributable to
its entry.

### 11.8 Configuration edits

A model may edit the sections it can read. Every management tool writes through
`libs/host/configfile.py`, the single writer described in §4.1; the rendered
document is staged beside the file and validated by the same loader a start uses
before it is published, so a refused entry is never written. An atomic swap waits
briefly for a Windows reader that holds the destination open rather than failing
the edit; a destination that stays locked still raises.

A `set` writes the whole entry, not a patch. A field left out is a field the
entry does not have, which is what makes switching an entry from `url` to
`command` possible. `set_enabled` changes one field and reads the entry first. A
write preserves an existing file's mode; a mode that cannot be preserved is
logged rather than silently tightened.

**A section's explanation is written above the section key.** A comment above the
section's first entry belongs to that entry, and goes with it when the entry is
removed. ruamel keeps both in one slot, so the file follows this convention and
the writer reads the two positions as the two things.

The model configuration is live: the agent server resolves a reference per run.
`model_switch` is the one edit that moves the current conversation; a run in
flight finishes on the model it started with.

There is no approval gate before a write. `mcp_set` with a `command:` records a
program slife will start; the write is legible but not gated. The model's
`_approve` is the only confirmation mechanism, and it is model-driven.

## 12. Operations

### 12.1 File tunnel

`expose_local_file` returns a public HTTPS URL for a file, for a vision model or
a chat API that cannot read the machine's disk. The plugin holds a registry of
token to file, pinned to the file's device, inode, size, and modification time. A
link stops working when the file changes, when `unexpose_local_file` is called,
or when the process exits. A share outlives the run that made it. A link belongs
to the conversation that exposed it: two conversations exposing one file hold two
tokens, each revocable only by the one that made it. A relative `path` is
resolved against the caller's data directory, not against the daemon's working
directory, which is the reconstructible runtime directory. The response is built
from an open handle: the pin, the length and the bytes served are one observation
of the file, so a file replaced while a request is in flight is never served
under the old token.

**A published URL is not a working one.** A transport that has lost the edge
keeps its URL and answers HTTP 530, so reachability is checked separately.
`expose_local_file` refuses on `reachable: false` and on `null` hands the URL
out with the caveat. A merely unreachable transport gets a heal window before
being respawned, and a stop that lands while a start is establishing the
transport invalidates that attempt: the worker releases whatever it established
instead of publishing after `stop` returned. `tunnel_status` reports
`probe: failed`, `inherited`, and — for a CLI provider — `binary_source`
(`named` or `path`). A CLI provider's binary is resolved on PATH; one that is
not there is a hard failure naming the install and the `binary:` option.

Three providers are supported:

| Provider | Requirement | Behavior |
|---|---|---|
| ngrok | `NGROK_AUTHTOKEN` | Stable dev domain; free tier shows an interstitial to browsers. |
| localhost.run | `ssh` | Random rotating hostname; TLS ends at the provider. |
| cloudflare | `cloudflared` | Random hostname stable for the process. |

An unknown `default:` is a config error: the loader refuses it and names the
providers this build has, and a provider named under `providers:` is checked the
same way. Which tunnel a machine publishes through is the operator's reachability
decision, so an unrecognised name is a mistake rather than a version to tolerate.

**An inherited URL is another process's tunnel.** `SLIFE_FILE_TUNNEL_URL` makes
the URL active and leaves it alone (Appendix C), but its share listener is the
other process's, and this process's tokens are not in that listener's map —
`expose_local_file` refuses rather than handing out a link that answers 403.
Load and the health monitor therefore start nothing for an inherited URL and
never write the variable the parent passed down.

**A tunnel is one per machine.** The `file-tunnel:` section is the machine
config's (`~/.slife/machine.yaml`); a home file that writes one is refused. The
plugin is shared, so the provider and its options are one decision for the
machine rather than one per home.

The tunnel is pointed at a loopback listener that serves `GET /share/{token}`
and nothing else, on a port of its own; the MCP endpoint keeps
`servers.file-tunnel.port` and is not on the public hostname. A tunnel forwards
a port, not a path, so this makes the published surface the one route: `/mcp` on
the tunnel's URL is a 404. The 30-hex-character token is the whole capability.

### 12.2 Media

A media provider is not a chat provider. Its models are declared per kind: image,
video, tts, asr. A vendor may serve several kinds, so `kind` is a fact about the
model and `api:` selects the wire adapter.

**The `media:` section is the caller's.** The plugin is shared; each call
resolves the section from the home the call came from, and an adapter is cached
per (config, provider) so two homes' same-named providers never share a client.

`media.defaults:` names a `provider/model` per kind. A name that does not resolve
— an unknown provider, an unknown model, or one of another kind — is refused at
load, naming the `media.defaults.<kind>` line. It is not replaced by the first
model of the kind: a default is the operator's statement, and a typo must not
spend a paid call on a model nobody named.

Artifacts are written under the conversation's work directory by default: the
agent's `media/`, or a subagent's `subagents/<name>/media/`. A caller that names
an `output` path writes there instead — a relative path is relative to that
directory, an absolute one is used as written. They never go to the process's
working directory, which is the runtime directory and reconstructible. **An
`output` file is replaced only by a complete artifact**: a generated artifact is
renamed onto it from the same directory, and a transcript is written beside it
and renamed over it, so a failed write leaves the file that was there whole. The
file-to-file pair is `transcribe_audio` (audio `input` → transcript `output`, or
the text when omitted) and `text_to_speech` (a text file in `input` when `text`
is empty → the audio `output`). Every media tool answers with the path as text.

Two adapters are supported: `dashscope-aigc` (images, video, speech,
transcription) and `openai-images` (image generation only; it refuses the other
three by name).

### 12.3 Text encoding and time

Content SQLite refuses is normalised first, so an unencodable character does not
fail the run: a valid UTF-16 surrogate pair is put back together, and a lone
surrogate becomes U+FFFD. The UTF-16 codec is the one in the standard library
that distinguishes the two; encoding with `errors="replace"` would run an emoji
into `??` and a lone surrogate into a question mark indistinguishable from a
typed one. A spawned Python child is given `PYTHONIOENCODING=utf-8`, or every
non-ASCII line reaches `slife logs` as replacement characters.

Every timestamp comes from one place: local time with an offset, seconds
precision. A range compares instants as `julianday`, because two offsets around a
DST change do not sort as strings in the order they happened.

### 12.4 Timeouts

Every await that can block has a bound, and the bound belongs to the layer that
awaits it. A callee never sets a total for its caller.

There is no run deadline and no default tool-call budget. A single number
applied to every tool is wrong for most of them. What bounds a call is the
model's `_timeout`, the tool's own declared timeout, or nothing.

Where a clock is needed and the work can legitimately be long, it is an
inactivity bound rather than a wall clock. The model stream has one: 120 seconds
of silence, reset by every chunk.

`helpers/timeouts.py` is the single source of truth. It distinguishes **budgets**,
which bound an await, from **cadences**, which say how often something runs.
Consumers read values at call time, never into a module constant or a def-time
default, so a test can patch one. `validate()` asserts the relations that fail
silently, such as an outer bound shorter than an inner one, and fails at import.

A retry policy is one `Retry` in `pacing`, driven by one `Backoff`: the pause
grows from `base` to `cap`, and a run of failures is cleared by exactly one
event — an attempt that did not fail.

A gate (`tests/test_no_magic_timeouts.py`) rejects a time-style literal anywhere
in `slife/` unless it is in the registry or carries a `# timeouts:` note. In
`tests/` only two rules apply: a module-level constant with a time-style name,
and a registry lookup used as a function-argument default.

### 12.5 Daemons outlive builds

Reuse is by identity: the launcher attaches to whatever answers to the expected
name, whichever build started it. The daemons on a machine are its own — the
first starter's build is what runs — and a later build uses them rather than
stopping them; `status` reports each daemon's build. A tool surface that differs
fails at the call that uses it. A rename of a server or a tool must be
accompanied by a stop.

An internal wire carries no compatibility path for a previous build. A progress
line requires every field this build's encoder writes, and a store from another
schema is refused rather than migrated. The failure is reported where it
happens, not prevented by a compatibility layer.

## 13. Project structure and development

### 13.1 Layers

The layering rule is stated in §2.5. Its purpose is that a module's kind is
visible from its path: a reader who wants the loop opens `libs/agent/loop.py`; a
reader who wants the process that runs conversations opens
`plugins/agent/server.py`, and the conversations it runs are `core.py` beside
it. The cost is one more directory level.

Every process in the tree is described outside it by one row of `PLUGINS`, which
holds its name, probe, and port. `pyproject.toml`'s console scripts are the third
and last place a plugin is named, and they exist for a person rather than for the
launcher. Every daemon is started as `python -m <module>` in the interpreter and
virtual environment that spawned it, not through a script on `PATH`.

### 13.2 Test tree

`tests/libs/`, `tests/clients/`, `tests/plugins/`, `tests/helpers/`, `tests/tui/`,
and `tests/e2e/` mirror the package: one directory per layer, one module per
module. The files at the top level — `test_smoke.py`, `test_install_scripts.py`,
and `test_no_magic_timeouts.py` — are the gates that span the tree.

Shared doubles live in `tests/fakes.py`: a stub model, a stub embedder, fake
window and mesh clients, and factories (`upstream_server`, `plugin_transports`,
`config_file`). A test module MUST NOT import another test module for a fixture;
that is how two lanes end up disagreeing about the shape of a double.

The e2e lane's own edges live in `tests/e2e/edges.py` — the stub provider, the
iLink bridge, the MQTT broker, and the terminal the stack hands messages to —
and `tests/e2e/conftest.py` holds the fixture that starts the stack every
scenario is handed. They are apart from `tests/fakes.py` because they bind
ports and start threads: a fast-lane test that reached for one would have left
its lane.

### 13.3 Test lanes

| Lane | Command | Contents |
|---|---|---|
| Fast | `uv run pytest` | Unit and integration tests, every module, across cores. Excludes `e2e`. No API key, no running server, no fixed port. |
| Unit | `uv run pytest -m unit` | Fast, isolated unit tests. |
| Integration | `uv run pytest -m integration` | Tests that bind a socket or spawn a process. Each binds an ephemeral port. |
| End-to-end | `uv run pytest -m e2e` | The whole stack as processes: the daemons, a real launcher, a configuration on disk, and the three external edges — the model provider, WeChat's iLink bridge and the MQTT broker — stubbed at their own protocols. |

The fast lane drives servers over FastMCP's in-memory transport: real MCP
messages and real progress notifications, with no port bound.

The e2e lane proves what no in-memory test can: the launch order works, every
child reads the same configuration, a run crosses every process boundary, a
model's tool call is routed by the hub to the plugin process that owns it, the
answer arrives both as a result and over the progress channel, and the
conversation is still there for the next run.

**Every way work arrives without a person typing has a scenario there**: a
WeChat message the bridge serves, a task a peer publishes to the mesh, a
scheduled fire the clock starts, and a subagent's run a watch reads while it
runs. Each starts from the same fixture, the same config and the same data
directory shape, so the channels are proven against one stack rather than four
arrangements of it.

The model is faked at its own protocol boundary in both lanes: a stub backend
in the fast lane, a stub HTTP endpoint in the e2e lane. The e2e lane stubs the
other two external edges the same way — the iLink bridge at HTTP and the broker
at MQTT — and nothing in between is faked at all. A change to what the system
does with a model, a bridge or a broker cannot pass unseen by changing only the
fake.

### 13.4 Static checks and CI

- `uv run ruff check .`
- `uv run ruff format --check .`
- `uv run pyright` (project code only; tests are excluded)

CI runs on Ubuntu, macOS, and Windows with Python 3.13: lint and format checks
and type checking once on Ubuntu; on each OS the fast lane in two parallel
shards (`--shard K/N`, a round-robin split in `tests/conftest.py`) and the e2e
lane as separate jobs, each against a built wheel and an assertion that the
interpreter can load SQLite extensions. The suite is the gate; both lanes pass
before a change is done (Appendix A, invariant 13).

`tests/conftest.py` also runs a hang watchdog in the controller: when no test
activity has arrived for two minutes it prints each worker's current test (from
the status files the workers write), and four minutes after the last activity —
past the per-test faulthandler bound, i.e. a silence `pytest-xdist` did not
recover from — it dumps the stacks and exits non-zero, so a wedged run fails
with a diagnosis instead of waiting for the job timeout.

### 13.5 The context engineering lab

Production is the general agent, and the context engineering lab is an
instrument of it rather than a separate mode: it shares the config surface and
runs the real run pipeline. `context.yaml` holds the surface policies (§5.5)
and two optional research sections, inert unless written:

- `trace:` — on in the reference `context.yaml` (`enabled: true`; turn it off in a home
  you are not studying). With `enabled: true` it writes
  one JSONL event per rebuild under `trace.path` (default
  `runtime/context-trace`), outside `messages.db`: an event id, the slife
  version, the policy name, kind and settings, the decision, the embedding and
  reranker model facts, the ranked candidates with similarity and rerank
  scores, the head, carried-tail and base token costs, the budget arithmetic,
  the selection, the rendered estimate.
- `eval:` — defaults for `python -m slife.lab.replay` and the eval lane's
  default policy lists: `policies` (live_context), `input_policies`
  (`input`; empty means the selected `input.policy`), `ceiling_sweep`, `out`. Replay loads the
  home's `context.yaml`, reads its trace, replays each event's recorded
  selection and candidate funnel through the named definitions, score floors
  and ceiling settings, and writes the metrics report — decision counts, the
  message-corpus profile and composition, and per-policy overflow, token,
  message, over-budget, headroom, match and interval counts. Replay never
  re-runs the decision model, the retrieval or the screen: they are inputs.

**The eval lane** (`slife.lab.cases`, `slife.lab.eval`) runs a case suite
through the real run pipeline — agent server, context plugin, tool hub — under
each named `messages.live_context` policy definition and each named `input`
policy (`--input-policy`, or `eval.input_policies`), with an isolated
conversation per case and repeat. A condition is one `(live_context, input)`
pair; when more than one input policy is named (or the named one is not the
selected `input.policy`) conditions are labelled `<live>+<input>`, so the input
strategies — for example `as_tool_pairs` against `basic` — compare with the
same paired statistics as any two policies, and history exchanges are seeded in
each strategy's own shape (`as_tool_pairs`: harness pairs; `basic`: plain user
and assistant messages). Each condition runs that definition's rebuild
arithmetic with the `messages.live_context` surface's shared `compact_at`
compaction threshold, so two policies may differ in their parameters. The
report's provenance records the cases file and digest, the `context.yaml` path,
the configured model and embedding/reranker facts, each definition's kind and
settings, the surface settings and the selected policies of every surface. A
case names an optional stored history (an exchange may carry `at`, the write
time its messages are stored with; omitted, it is stamped when seeded), the
starting live context
(`context`: omitted keeps every history exchange; `[]` leaves the history
archived for recall), the task messages, a deterministic `expect` check over
the final answer, optional `relevant` history exchange ids and optional `tags`;
`--tag` keeps the cases carrying any named tag, and every row records its tags.
The runner records every agent model call through `RecordingBackend` and every
context decision call (`select`, `screen`, `trim`) through the context plugin's
observer in `runtime/eval-runs/<tag>/decisions-<n>.jsonl` — kind, agent, model,
usage, elapsed time and any error; a test seam with no measured usage is still
counted as a call. It writes
each policy's rebuild trace under its own directory
(`runtime/eval-trace/<tag>/<n>-<policy>/`) and labels file
(`runtime/eval-runs/<tag>/labels-<n>.jsonl`), and writes a JSON matrix with
per-case rows and per-policy aggregates for success, context recall, context
precision, hit rate and cost (measured token usage with its cache split,
iterations, rendered and measured context size, rebuilds, task wall time, and
the decision calls' usage), with
bootstrap intervals and paired comparisons for success, recall, precision and
every cost measure (including `decision_tokens` and `all_tokens`) using the
report's confidence, resamples and seed; each row
also keeps every task answer (`answers`) and its decision calls
(`decision_calls`, `decision_count`, `decision_usage`). The run's own cost is
the run loop's measured usage as §5.3 records it; the context decision and
screen calls are logged under their own kinds and are not in a run's usage, so
the eval lane reports them beside it rather than folded in. An errored run is
an error row and counts as not successful.
Cases with `relevant` history exchanges also write a labels file for every trace
event, including multi-message cases. The CLI brings the machine's servers up through the
launcher unless `--no-start` is given, and registers itself as a client of the
shared servers for the run (releasing the record on exit), so another client
leaving cannot stop the daemons — embeddings and model backends — under a live
evaluation.

**Labels, statistics and exports.** `slife.lab.labels` reads a JSONL relevance
file (`{"event": "<event id or database@at>", "relevant": [message ids]}`); replay
scores the recorded funnel stages and every replayed policy's selection
(context recall, precision, hit rate, Recall@k, MRR, nDCG@k) against it and
names unmatched label keys. Both reports carry bootstrap intervals and paired
tests over their rows (`slife.lab.analysis`), record provenance (slife
version, surface policies and the replayed messages definitions, context-config
and trace digests, cases and labels digests, seed and resampling settings), and
export summary and per-event CSVs (`--csv`, `--outcomes` or `--rows`) whose
paths are also recorded in the written report.

## 14. Open issues and deferred capabilities

### 14.1 Open issues

The 2026-11-17 audit and the 2026-12-06 review are closed: every finding from
both was fixed, with a test that fails without the fix.

- **A message larger than the prompt budget cannot be trimmed from the live
  view.** A single message row is the unit of keep and trim, and the running
  run's tail is carried verbatim while the fixed rows (`cur.0` and the
  frontier) are never dropped; `_context_trim` enforces no budget, so a message
  that alone exceeds `prompt_window` stays and the provider answers 400. A
  rebuild's budget trim drops whole atoms earliest-first from the saved
  messages, so a saved over-budget message is trimmed there unless it sits in a
  fixed atom; the message stays in the log for `message_read`/`message_search`.
  **`Ctrl+N` mitigates it**: the context reset drops the overflowing live list
  and the conversation continues, with the messages still reachable through
  `message_read`/`message_search`.

### 14.2 Deferred capabilities

The following are not implemented in this version:

| Capability | Why deferred | Current behavior |
|---|---|---|
| Durable inbound WeChat messages | The bridge re-serves a batch only until its ack cursor advances; holding one without a durable queue would re-run every already-delivered message on reconnect, and that queue is a capability of its own. | The cursor advances before the hand-over, and a message past `MAX_INFLIGHT` is dropped for good; a redelivery is deduplicated only for `pacing.wechat_dedup` (30 s). |
| Durable interrupted tasks | The ordinary continuation state is process-local, like the bridge and reply topic; the profile does not require persistence. An approval's is the inbox's (§9.2, rule 21). | A restart loses a paused ordinary task; the peer can cancel or re-send. A paused approval is re-offered. |
| Markdown rendering | A taste decision about the transcript, not a system gap. | Model output is plain text. |
| A cap on agent-task work | No concurrency or rate limit is enforced on the tasks a conversation starts; `agent_task_list` and `agent_task_cancel` make them visible and stoppable. | An agent may start any number of tasks; total work over time is unbounded. |
| A cap on the number of conversations | The inbox is capped; the number of loops is not. | A client can create conversations without a machine-wide limit. |
| A cap on scheduled tasks | A cron is bounded by time; a runaway is many rarely firing tasks. | `schedule_list`/`schedule_remove` make it visible and stoppable. |
| A conversation id on a message row | Adding a column means deleting every existing `messages.db`. | No per-message conversation id is stored; the file name is the id. |
| Selective re-embedding | Per-row content hashing would keep unchanged vectors across a rules change. | A model change re-embeds every row. |
| A cross-encoder rerank for the catalogue and cabinet searches | The context recall is the one whose bad candidate persists into every later run; both searches are one-shot reads the model can repeat, and their pages order words-first on purpose. | Both use RRF and keep that page order; the cross-encoder (`rerank_model`) is wired to the context recall only. |
| Device-code OAuth for tool servers | `${VAR}` headers cover a token somebody already has. | A server that needs a browser login cannot be configured. |
| A bound on tool-call arguments | Arguments are the model's own words; shortening them is a different problem. | A model can write an unbounded argument into the conversation. |
| Stopping a server started elevated | `taskkill /F /T` opens the target with `PROCESS_QUERY_INFORMATION`, which UAC refuses across integrity levels; the alternative — a Toolhelp walk with `TerminateProcess`, which needs only `PROCESS_TERMINATE` — is a second kill path rather than a flag. | Each such server reports `pid N did not exit; the record is kept`, and a `down` run at the server's integrity is what can still find and stop it. |
| Reaping a tool server's spawned processes | A process started through a tool server's own session (`desktop-commander__start_process`) is that server's: slife makes one MCP call and the call is over before the process ends, so nothing here holds a handle to it. A generic reaper would have to know which tool names spawn processes — one server's vocabulary inside the agent. | The process outlives the run, the conversation and a subagent's removal; it ends with the stack, which stops the server's tree, or when the model kills it with the server's own tool. |
| Reliable group chat | A group is a casual, WeChat-like shared channel: members see what is said and owe no answer, so work that needs a reply goes by direct task, and holding group fan-out for an offline member is the mesh's store-and-forward question (§14.3). A delivery or read guarantee would change that contract and needs a backlog policy — what a returning member answers. | Group messages are directed QoS 0 events (§9.2 rule 13): an offline member misses them, `sent` confirms publication only, no member owes a reply, and there is no delivery or read acknowledgement. |
| A local network without remote identity concepts | The local network is the same A2A mesh told which network it is (`Net`) by design: it follows the published A2A-over-MQTT profile, so its tool set keeps the A2A operations, and its `subagent_*` names stay separate from `peer_agent_*` because the two networks' semantics differ — the two families cannot be merged. The remote-identity behaviour that does not apply is already guarded off (`net is REMOTE`: post checks, card refresh, presence notes, organization sync). A stripped LOCAL mesh or a local mailbox would add a second implementation and branches for the small residue — retained cards for the roster and the requester retry ladder — that LOCAL still carries. | LOCAL runs on the same local broker with per-member retained cards as its roster (filtered by the directory; unknown names are refused before publish); it draws no presence note and runs no post or organization sync, while its sends still go through the shared requester retry ladder. |

### 14.3 Candidate capabilities

The following are not scheduled. Each is a capability a mature agent harness
carries, and the row says what it would add and what the system does without it.
The order is a suggested priority. Section 15 lists the subtractive counterpart:
existing capabilities that can be merged or removed.

| Candidate | What it would add | Why it is worth doing |
|---|---|---|
| A question the person answers | An `ask_user` tool, and `_approve` routed to every channel that has a person: the window, WeChat, a peer. | **`_approve` to a post is implemented** (§10.3): a `machine` class is decided by the approver's model, a `human` class is signed at the approver's terminal, and a headless post refuses it. A general `ask_user` for a WeChat or peer run is still absent; such a run that asks runs unasked. |
| An enforced approval gate | A harness-side permission policy: tool and action classes that require approval, refusal as the default on an unattended run, an approval gate before config edits and job definitions, and a read-only/destructive classification taken from a tool's own declaration. | `_approve` is a meta-parameter the model chooses to send (§7.7), and a classic run with no watcher runs the call unasked (§7.7, §10.3): WeChat, peer, subagent, agent-task, scheduled and headless runs have no gate unless the model sends one. An org profile's unattended post refuses a local request rather than enforcing a policy. Config edits have none either (§11.8), `job_set` writes arbitrary code, and a configured server can do anything its tools allow. For an agent that reads untrusted web and chat content, approval must be a boundary the harness enforces, not a hint the model may follow. |
| A spend budget | A `budget:` section (per run, day or conversation), a usage ledger, and a hard stop. | Usage is measured per run and logged (§6.5, §11.7), but nothing bounds it. Decision and compactor calls are logged under their own kinds and left out of the run's usage (§5.3), so even the logged figure understates spend. On a paid model an unbounded loop is a bill. |
| Retry of transient model failures | A bounded retry with backoff whose policy distinguishes a request that never left from one that may have been billed, and an optional ordered fallback model per conversation when the primary keeps failing. | Both SDK clients are built with `max_retries=0` so a repeat cannot double-bill a generation, and no caller retries: one transient network error or a rate-limit answer ends the whole run (§6.5). The embeddings server already separates the free case — a connection that never opened — from the billable one (§8.4); the chat path does not carry the same distinction. |
| Scheduled catch-up | A per-task policy for fires missed while no instance ran, instead of a manual `schedule_run_now`. | Cron users expect anacron-like backfill; a laptop asleep at the due moment currently loses the run. |
| A window-free run entry | Inbound messages, scheduled fires, agent-task answers and background-call results become runs in the agent server directly, without an attached TUI or `--headless` window; a running stack is enough. | `hand_over` has one road, the window showing the agent (§5.4, §10.1): without one, a scheduled run is `missed` (§9.4), an agent task ends `failed` (§9.3), and a peer or WeChat message is refused rather than queued. Autonomous operation therefore depends on a pseudo-terminal client being attached (§10.5); the conversation server should own the ingress its contract already describes. |
| Store-and-forward on the mesh | A durable per-member inbox and read cursor — MQTT persistent sessions with QoS-1 events, or an application-level store under the member's directory — so direct messages and group fan-out are held while a member is away, replayed when it returns, and acked so a replay is not answered twice. | **Direct requests are held in an org profile** (§9.2, rules 21–22): MQTT persistent sessions queue them at the broker, and the per-member inbox carries an approval's state across a restart. Group fan-out is still best effort, and the casual contract is the design question a backlog raises: what does a returning member answer? |
| Retrieval over files and dumps | Chunk and embed saved files and dumps so a search reaches their contents. | §8.3 leaves this out on purpose; documents are the largest corpus an agent saves and the one it cannot search by meaning. |
| Sandboxed jobs | Run `jobs/` code in a child process with declared filesystem and network limits. | Jobs are arbitrary code with the caller's identity. Least privilege is the standard answer, and the plugin boundary already exists to carry it. |
| Tool progress, cancellation, and a per-tool default clock | A long tool reports progress down its call; the window draws it and can cancel that call without ending the run; a tool that can hang declares a default deadline in its own declaration, which the model can lengthen with `_timeout`. | A long media or shell call is a spinner today, and the only lever is `Esc`, which ends the whole run. §12.4 rightly refuses one number for every tool; the consequence is that a tool nobody gave a deadline waits forever, and one hung server holds the run open. A per-tool default keeps the bound where the knowledge is while leaving the loop's no-global-clock rule intact. |
| Parallel tool calls | Run the independent calls of one assistant batch concurrently, appending each result as it completes while still writing the assistant message and its complete answers atomically (§5.6). | The loop awaits one call before starting the next (`libs/agent/loop.py`), so a batch of independent calls costs the sum of their latencies. Most tool calls are remote or blocking I/O, and `_async` helps only when the model chooses it (§5.2.3). |
| Durable background tool calls | Background tool calls, their results and the in-flight run's messages persist across a restart, so `check_async` or the next run can still receive a result after the process exits. | `_async` tasks exist only in process memory (§5.2.3): a restart or stack stop loses the work and its result with no message, while a result that had landed would survive as a dump in the cabinet. §14.2's durable interrupted task covers a paused A2A round; `_async` has no record at all. |
| Branch from a message | Start a new conversation from any stored message id, leaving the original intact. | Checkpoints are the standard undo an agent user expects; exploration and retry become possible without resetting the conversation. |
| Threads under one agent | More than one conversation per agent identity, each with its own live context and message log, named and resumable. | Today an agent name owns one permanent conversation because the conversation key is `(home, agent, subagent)` with no thread component (§3.2, §8.1): two subjects share one history, a new subject relies on `_context_select` to clear the live context (§5.5), and an isolated task needs a subagent. Threads change the key every server uses, so they are a deliberate revision of the one-conversation-per-agent design rather than a tool addition. |
| Workspace checkpoints | A per-conversation working directory and a snapshot taken at a run boundary or before a mutating call, with a restore that reports what it changed. | File writes are delegated to external MCP servers and leave no undo trail; branch-from-run restores the conversation, not the files it edited, so a wrong edit cannot be rolled back with the agent's own tools. |
| A structured final answer | A per-run response schema the final answer is validated against, with the validated object returned to a caller such as `probe` or a job instead of prose. | Only the internal decision calls ask for structured data (§5.3); an ordinary run is always free prose (§5.1), so a caller that needs a machine-readable result parses text or writes a job that asks the model for JSON itself. |
| MCP beyond tools | Resources, prompts and structured content: list and read a server's resources, surface its prompts, and read a structured result as data; tool annotations feed permission and display classification. | The gateway reads only a call's content blocks and flattens non-text ones to a description; it carries no resource, prompt or annotation surface, so a server's non-tool capabilities are invisible and neither the window nor a permission policy can tell a search tool from a delete tool. |

## 15. Subtraction candidates

Section 14.3 names capabilities to add. The rows below name capabilities to remove
or merge: existing designs whose concept surface is larger than the behaviour it
adds — a second spelling of a mechanism the document already defines, or a layer
whose maintenance cost exceeds the work it carries. They are not scheduled. Each
row says what it would remove or merge and the overlap it resolves; a subtraction
keeps the behaviour that is uniquely useful and states which goal of §2.3 or
invariant it serves. The order is a suggested priority.

| Candidate | What it would remove or merge | Why it is worth doing |
|---|---|---|
| Organization mode as an optional layer | Move profiles, post charters, staffing, `peer_agent_take_post`/`peer_agent_leave_post`, the organization document and its publisher, and the five `organization_*` tools out of the core into an opt-in plugin; the core approval path keeps the local watcher and one delegated approval hook. | Organization mode adds a second identity, roster and permission vocabulary beside `_approve`, peer identity and groups (§4.3, §9.2 rules 19–22, §11.1), and branches the system prompt, `_approve` schema, approval routing and wake-up handling on every run. Profiles, posts and machine/human classes are a domain layer; §2.3 goal 6 asks for a minimum harness, which one approval boundary serves better than a second organizational model. |
| The A2UI catalog and renderer | Replace the A2UI catalog, its ten-component terminal renderer and the blocking surface lifecycle (§10.6) with one schema-driven `ask`/form tool — text, enum, boolean, multi-select — that any watched channel draws; keep A2UI as an optional renderer only where interoperation with external A2UI producers is a goal. | The layer exists for confirmations, short forms and choices and still restricts them to `action.event`, no media or icons, and watched TUI runs (§10.6). The general primitive the agent lacks is a question to a person on every channel that has one (§14.3, "A question the person answers"); the catalog, component model and renderer add a protocol without providing that primitive. |
| The cabinet's document kinds and duplicate readers | Collapse `note`, `diary` and `report` into one document store with a kind or tag field and one CRUD family; keep `file`, `dump` and `image` as artifact kinds behind the same read, grep and search tools; remove the parallel `dump_read`/`dump_grep` and `file_read`/`file_grep` surfaces. | The three text kinds have identical CRUD verbs, markdown mirrors and semantic indexing (§8.3); the dump readers duplicate the file readers under a second address scheme and share their streaming, binary rendering and encoding rules. One corpus is exposed through four writing and reading families today, growing the model's tool list, while saved files and dumps still lack semantic search (§14.3, "Retrieval over files and dumps"). A unified artifact store gives that candidate one index to extend. |
| Three context-editing mechanisms | Converge the automatic per-delivery decision, `_context_select` and `_context_trim` on one context-editing operation: choose messages when a threshold is crossed or the model asks, keep one durable selection, and keep an in-run hide only where a measured case needs it. Let the decision be disabled and bill its calls to the run. | Every delivered input spends a forced decision model call, while the model also has a durable rebuild and a transient compact whose lifetimes differ — `_context_trim` resets at run end, `_context_select` changes the stored live list (§5.5, §5.3). Decision and compactor calls are silent and excluded from run usage (§5.3), and two mechanisms must be explained and tested twice. §5.5's rule — no switch, because an append-only context is bounded by nothing — is the design question this candidate revisits: a threshold decision keeps the bound without paying for a call on every delivered input. |
| Overlapping extension paths | Keep MCP plugins as the code extension surface and skills as the instruction surface. Fold `cli:` rows into skills or environment docs, give `job` one scoped role — a deterministic workflow without its direct server backdoor — or remove it in favour of plugin tools, and keep non-callable skills and CLI entries out of the tool catalogue. | A capability can arrive as a plugin, external MCP server, REST proxy, `cli:` row, skill, job or agent task. A job's workflow half overlaps agent tasks, subagents and shell scripts; its tool half overlaps MCP tools, and its `call(server, tool)` door bypasses the hub's catalogue and any per-call approval (§2.6, §7.7). Skills and CLI rows are searchable but not callable, so the model learns to tell them apart (§7.3). |
| Seven config-editing tool families | Replace the repeated get/set/list/remove/set-enabled verbs of `mcp_*`, `rest_api_*`, `cli_*`, `skill_*`, `job_*`, `model_*` and `organization_*` with one generic section-editing family parameterized by section and schema; keep file-level skill and job editing only where the format needs files. | More than thirty model-facing tools repeat the same CRUD shape over different sections (§3.4, §11.8). The connection families already share their implementation through `family` and `configfile`, but their schemas and wording are repeated per family; a generic tool shrinks the catalogue the model searches and gives the approval gate of §14.3 one place to stand. |
| Three file-tunnel providers | Keep one provider behind the `expose_local_file`/`unexpose_local_file` contract, or move the other two out to external processes; reduce the built-in adapters and health monitor to the provider that is actually deployed. | `slife-file-tunnel` carries complete provider implementations for ngrok, localhost.run and Cloudflare (§12.1) plus lifecycle and liveness probing for all three, while the machine config activates exactly one. One published-route contract with one adapter keeps the share listener, token pinning and reachability probe tested once. |
| WeChat in the default stack | Make the WeChat bridge an optional plugin outside the default stack; keep QR login, session lifetime, typing refresh, dedup window and its media protocol inside it, and leave the shared channel contract with source and delivery. | The bridge serves one product integration through a dedicated login and a roughly daily session (§9.1), yet it is a local server started in every default stack (§2.6). A deployment that never scans a WeChat login still carries its process; making the bridge opt-in keeps the default stack focused on the generic channel contract. |

## Appendix A. Invariants

Each invariant is stated as an assertion. A change that violates one is a defect.

1. **A plugin is an MCP server over Streamable HTTP**, started and shared by the
   launcher, honoring the contract: state keyed by conversation key, an
   audience on every model-facing tool, a checkable identity, and one row of
   `PLUGINS`.
2. **No capability holds a credential where it is not used.** No provider SDK is
   imported by the agent loop, the terminal, or a library. No key is read outside
   the process that needs it. A reference that did not resolve never travels.
3. **Nothing under `plugins/` is a library or a helper.** Every directory there
   has a `main` and a `SERVER_NAME`; the name is read from its `PLUGINS` row, and
   the `main` is a call to `serve_plugin` — directly, or through the model
   backends' `serve_backend` wrapper, which is the same startup path.
4. **The loop is a pure function over a message list.** It owns no conversation,
   no socket, and no clock of its own.
5. **A history is one every provider accepts.** An assistant message's tool calls
   are all answered. A harness pair is written with nothing awaited between its
   halves. The id joining a pair is acceptable to every provider as a call id.
6. **A reading is never a verdict.** An empty answer, an unreadable payload, and
   a silent peer are three different facts, and each is named where it is read.
7. **A fallback is temporary: it heals by itself and is said, or the operation
   that needs the damage repaired hard-fails.** Every remaining fallback is
   registered in Appendix C with its outlet; **a log line is not an outlet**.
8. **One rule, one place.** A name, a path, a cap, a sentence, or a vocabulary
   that two modules need is stated once and imported, never copied.
9. **The configuration files are the only description of what exists.** Every
   process reads them as they are now, not as they were at boot, for everything
   a run can see.
10. **A message that arrives becomes a run, and the run records where it came
    from.**
11. **A client proves which server it reached** before believing anything that
    server says. A payload this build cannot read is refused, not read as a short
    or empty one.
12. **A list the caller sized is bound in chunks.** A query that joins two tables
    names its columns or keeps one table in scope.
13. **The suite is the gate.** Both lanes pass before a change is done. A bug
    found in the field arrives as a test that fails without the fix.

## Appendix B. Plugin registry

The registry is `PLUGINS` in `libs/host/config.py`: one authoritative row per
plugin, holding its key, module, MCP name, probe, port, and whether it is a model
API backend. It is not copied here, because a copy drifts. §2.6 states each
plugin's job. The probe each client uses is derived from that row: the three chat
backends probe `stream_chat`, the embeddings backend probes `describe`, the peer
and subagent networks probe `peer_agent_list` and `subagent_list`, and the other
plugins probe their first stable, argument-free tool.

## Appendix C. Fallback register

A fallback is a **temporary** degraded behaviour, and it is the one kind that is
invisible when wrong. Falling back is allowed; falling back undeclared, or
falling back for ever, is not.

**A fallback heals by itself** — a retry, the next run, the next refresh, the
next probe — and the failure is said: to the Agent in the answer it reads, or to
the person as a `degrade` line in the window. A fallback that needs repair is not
one: the operation that needs the damage repaired **hard-fails**, naming what to
fix, and is not registered here. A permanent degraded mode is a defect with a log
line.

**`logger` is not an outlet.** A failure that only reaches `runtime/logs/` is not
registered here — it is a defect. The "failure goes to" column names the Agent
(the tool result or harness pair it reads) or the person (a window line, or a
startup/`status` fact).

The four shapes an undeclared fallback takes:

- **A value that cannot be read is not a value that is absent.** Damage and
  emptiness are different. The empty value is often written back, which makes the
  loss permanent.
- **A write that failed is not a write that happened.** A bookkeeping write either
  lands or is reported. Silence becomes a wrong fact.
- **A failure is not a verdict.** A search whose answer could not be read is not
  "nothing matched"; a tool list that could not be decoded is not "no tools".
- **A weaker path is not a substitute for a missing capability.** Feature
  detection must not silently select a degraded branch.

### Self-healing fallbacks

| Situation | Fallback | Heals by | Failure goes to |
|---|---|---|---|
| The context decision fails | Keep the context in hand | The next delivered input's decision | The `_context_select` pair (Agent) and a window note |
| A selection is heavier than the prompt budget | Drop whole atoms earliest-first until it fits | Within the same rebuild | The report's `budget trimmed N message(s)` note and counts (Agent) |
| The selection decision fails, answers unreadably, or names an id the view does not offer | Compact nothing; the run continues on its full view | The next delivered input's selection | The `_context_trim` pair (Agent) and a window note |
| A catalogue hint cannot be asked | The call keeps its generic "unknown tool" sentence, now naming the failed ask | The next call | The Agent's tool result |
| A run the provider refused with an image attached | Drop every image from the live list, keeping the note; a transient failure keeps them | The next run | The TUI error, the dropped-image sentence, and `[RUN-FAILED:…]` |
| A tunnel liveness or reachability probe cannot answer | Treat the tunnel as alive for the decision; report `reachable: null`, `probe: failed` | The next probe | `tunnel_status`, and the `expose_local_file` caveat |
| A plugin's declaration refresh fails | Keep the rows from the last refresh | The next refresh | `sources_stale` in `tool_search` / `tool_list` |
| A trim through `func_tool_unload` cannot load the catalogue | The tool call fails as text | A later load or unload | The tool result the model reads |
| A stored anchor is not a time | Reset it to `now()` | The next pass reads a whole anchor | A window `degrade` line |
| A WeChat cursor write fails | Retry on the next move | The next cursor write; three failures are a hard failure, not a fallback | `wechat_check_status`'s `cursor_error` and a warning |
| The window's `attached` answer cannot be read | Answer `None`, not "no window" | The next run | The run recorded `FAILED` with the reason |
| The async registry is over `MAX_ASYNC_TASKS` | Drop the oldest finished tasks | `check_async` names the drop; the work can be run again | The tool's refusal |
| A probe threw | Treat the peer as not up | The next probe | The offline line / warning |
| `taskkill` could not run | Poll the pid | The pid may still exit | A warning naming the cause, and `down`'s detail |
| A job's direct `call` answer is not a mapping | Read the content text; `data` is empty | The next call | The job author's `text` and an INFO line |
| A server reports no name | Probe by tool presence | Every connection is checked | An INFO line naming the probe |
| A card has no presence property | Read it as online, marked `presence: assumed` | The card's next claim | `peer_agent_list` |

### Compatibility, platform readings, and tolerances

These are not degrades: nothing failed that a retry could heal, and nothing needs
repair. They are recorded so a reader can tell them from the self-healing
fallbacks above.

| Situation | Reading | Where it is said |
|---|---|---|
| A record file is missing | Read as absent | `status` reports not running; the ordinary first start |
| Text SQLite cannot encode | Normalise surrogates | U+FFFD in the record |
| A bookkeeping file is already gone | `missing_ok` | An idempotent delete is not a fallback |
| A log cannot be rotated | Leave it in place | A startup warning; the log ceiling is diagnostic |
| A progress line cannot be read | Drop it | The record is the channel |
| A lone surrogate reaches tool text | Escape it | Nothing; the request survives |
| Closing a link fails | Suppress the teardown error | A debug line |
| The interface language cannot be detected | English | The window is English |
| An inherited file-tunnel URL is present | Treat it as active | `tunnel_status.inherited`; an exposure refuses |
| A Windows job forbids breakaway | Start without it | A startup warning |
| `wslinfo --networking-mode` cannot answer | Guess from `/sys/class/net/loopback0` | `slife status`'s warnings |
| `SLIFE_LOG_LEVEL` is not a level | Log at INFO and name the value | `slife status`'s warnings |
| A tool fails | `ok: false` with text the model reads | The model reads the text |

Everything not in this register is a defect. A path that substitutes a weaker
behaviour and is not here is an undeclared fallback. A fallback that stops being
needed is deleted rather than left standing, because a designed path that never
runs is a designed path that has stopped being tested.
