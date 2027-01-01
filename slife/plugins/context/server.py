"""slife-context — a conversation's memory, and the context it runs on.

**The message log and the decision about it are one plugin, because they are
one subject.**  It records every context message, it answers what was said
before, it decides which messages the live context is made of, and it is the
thing that puts a conversation back on its feet after a restart.  The messages
themselves come from the library (`slife.libs.store.db`): the plugin imports
the store directly for the restore path rather than reaching it over MCP.

Messages are a library, not a plugin
------------------------------------
There is exactly one writer — this plugin — and the catalogue has exactly one
writer — the hub; "one writer" is a property of a SQLite file rather than of a
server.  `MessageStore` is therefore imported by the process that writes it,
and this plugin is a serve face over that import: one holder of the schema, one
embedder hop, one startup pass over every file, for the half it owns.

The decision model, and where it sits in a run
-----------------------------------------------
**This plugin owns the store and the model transport; the selected kind owns
its flow.**  A home's `context.yaml` selects a `messages.live_context` kind
(`slife.libs.live_context`), and the kind's package carries its decision
shaping and its pipeline (`store_restore`, `store_rebuild`, `store_trim`).
This module resolves the runtime from the policy the call's home selects
(`registry.kind_runtime`) and dispatches to it — nothing here imports a kind
package.

```
send_message
  └─ the first message for a key → restore      ← the exit-time context, replayed
  └─ per run:
       _check_new_input                          ← the user's message enters as a pair
       first boundary → _context_select             ← keep ∪ recall (select/screen)
       each compact_at crossing → _context_trim      ← transient view shrink
       _check_new_answer                         ← the answer enters as a pair
       remember                                     ← one row per message
```

**The model's tools** are `message_list`, `message_read`, `message_search` and
`message_summarize`; `restore`, `rebuild`, `trim` and `remember` are the
harness's, and no model calls them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Protocol

from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import ToolError

import slife.helpers.timeouts as _T
from slife.clients.embedder import EmbedderConnection
from slife.clients.model import StreamStallError
from slife.helpers.clock import shown
from slife.helpers.threads import off_loop
from slife.helpers.timeutil import InvalidTimeBound
from slife.lab.trace import write_event
from slife.libs.agent.context import failure_text
from slife.libs.agent.messages import StreamChatResult, Usage
from slife.libs.host.config import (
    API_SERVER_NAMES,
    CONTEXT_SERVER_NAME,
    Config,
    for_the_call,
    load_cached,
)
from slife.libs.host.context_config import TraceSettings
from slife.libs.host.paths import agents_dir, home, home_key
from slife.libs.live_context.contract import (
    DecisionMaterial,
    StoreServices,
    Unanswered,
)
from slife.libs.live_context.registry import kind_runtime
from slife.libs.paging import page_window
from slife.libs.plugin.audience import FOR_THE_MODEL
from slife.libs.plugin.protocol import (
    close_server,
    conversation_reader,
    describe,
    house_server,
    open_server,
    serve_plugin,
    unreadable,
)
from slife.libs.plugin.vocabulary import MESSAGE_SUMMARIZE
from slife.libs.store.answer import search_answer
from slife.libs.store.db import (
    LiveAppend,
    MessageStore,
    read_store_for,
    store_for,
)
from slife.libs.store.index import MAX_PAGE, Embedder, page_limit, time_window
from slife.libs.store.textindex import terms

logger = logging.getLogger(__name__)

SERVER_NAME = CONTEXT_SERVER_NAME

#: This server's key in the config's `servers:` table, and the name the agent
#: server connects to it by.
CONFIG_KEY = "context"

#: The page a `message_list` that names no size gets — the same convention every
#: listing in this system uses (`slife.libs.paging.page_window`): a caller
#: that names no size must not get the smallest legal page.
DEFAULT_MESSAGE_PAGE = 20


def _checked_window(since: str | None, until: str | None) -> None:
    """Judge a time window as the tool's refusal, not an internal error.

    The boundary's own exception is a `ValueError`; left alone it reaches the
    model behind FastMCP's `Error calling tool` prefix and logs a traceback for
    a typo the model can correct itself.
    """
    try:
        time_window(since, until)
    except InvalidTimeBound as exc:
        raise ToolError(str(exc)) from None


INSTRUCTIONS = (
    "One conversation's memory, addressed by `(agent, subagent)`. Call "
    "`remember` after a run: it is a record, not an interpretation, and it "
    "writes what it is given. `message_list` browses, `message_search` finds a "
    "message by what it was about or by an exact string from its record (a "
    "path, a command, an error, a tool name), `message_summarize` annotates one "
    "for the words leg, and `message_read` returns one message whole — all four "
    "are the model's, and none names an agent, because they answer about the "
    "conversation the call came from. `restore`, `rebuild` and `trim` are the "
    "harness's: they decide which messages a conversation is made of, and no "
    "model calls them."
)


#: The decision-model call, as a seam: the conversation in, the decision tool's
#: raw argument text out.  A test injects one; production uses the model server
#: named by the conversation's model.
#:
#: **One call, and no parse.**  The text is handed to the tool the arguments are
#: for; that tool checks legality and answers with a tool error when they are
#: wrong.  There is no repair round and no second check here.
class DecisionModel(Protocol):
    def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        *,
        usage: str = "",
    ) -> Awaitable[str]: ...


#: A decision call's facts, as the plugin reports them to an observer.
#:
#: One dict per call: `kind` (`select`, `screen` or `trim`), `agent`,
#: `subagent`, `model`, `usage` (the model server's wire usage, or `None` when
#: a test seam answered and nothing was measured), `elapsed_ms` and `error`
#: (empty on success).  The run's own bill does not include these calls; an
#: observer is how the eval lane accounts for them.
DecisionObserver = Callable[[Mapping[str, Any]], None]


def _report_decision(observer: DecisionObserver | None, facts: dict[str, Any]) -> None:
    """Hand one decision call's facts to *observer*; an observer never fails it.

    **Instrumentation, never a failure** — the rule `write_trace` follows.  A
    recorder that cannot write is logged and the decision's answer still goes
    back to the pipeline.
    """
    if observer is None:
        return
    try:
        observer(facts)
    except Exception as exc:  # noqa: BLE001 — instrumentation, not the work
        logger.warning("decision_observer_failed reason=%s", failure_text(exc))


def _decision_facts(
    kind: str,
    agent: str,
    subagent: str,
    model: str,
    *,
    usage: Mapping[str, int] | None,
    began: float,
    error: str = "",
) -> dict[str, Any]:
    """One decision call's facts in the observer's shape."""
    return {
        "kind": kind,
        "agent": agent,
        "subagent": subagent,
        "model": model,
        "usage": dict(usage) if usage is not None else None,
        "elapsed_ms": round((time.monotonic() - began) * 1000, 1),
        "error": error,
    }


class Selector(Protocol):
    """The compaction selector, as a seam: the visible document in, the model's
    JSON reply text out.

    One call and no parse here: the trim body parses the reply and treats an
    unreadable one as a failed trim.
    """

    def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
        selectable: list[str],
        *,
        usage: str = "",
    ) -> Awaitable[str]: ...


class Screener(Protocol):
    """The recall screen, as a seam: the merged document in — the kept
    messages and the recalled ones together, in the kind's order — the model's
    JSON reply text out.

    One call and no parse here: `_screen_into` reads the reply and treats an
    unreadable one as a failed screen.
    """

    def __call__(
        self,
        agent: str,
        subagent: str,
        model: str,
        messages: list[dict[str, Any]],
    ) -> Awaitable[str]: ...


async def _ask_material(
    config: Config,
    clients: dict[str, Client],
    opening: asyncio.Lock,
    agent: str,
    subagent: str,
    model: str,
    role: str,
    material: DecisionMaterial,
    *,
    usage: str = "",
    observer: DecisionObserver | None = None,
) -> str:
    """One structured decision call, shaped by the selected kind and sent silently.

    **The kind shapes; the plugin transports.**  The policy's runtime
    (`registry.kind_runtime`) builds the message list and the log label from
    the material (`MessagesRuntime.decision_call`); its instruction asks the
    model to output one JSON object, and this function calls the model server's
    `stream_chat` with no tool advertised and returns that reply text.

    **The answer is raw and unchecked.**  No parser runs here and nothing is
    asked twice: the kind's pipeline checks the answer.  A reply with no text
    is `Unanswered`, which the caller reports the same way.

    **Thinking follows `messages.live_context.decision_thinking`.**  The
    decision call is one-shot and returns only structured data, so thinking is
    neither read nor replayed; the setting chooses explicit off (`disabled`),
    the model's own default (`omit`), or configured thinking (`enabled`, the
    shipped default).  The temperature is zero: a decision is a selection,
    not prose, so sampling can only add variance to the same answer.

    **Every call is reported to *observer* when one is given** — success with
    the model server's usage, failure with the error — before the answer is
    read, so an empty reply still counts its tokens.

    The transport's rules — the kept client, the silence, the absence of a
    timeout and the refusal of an unreadable answer — are `_stream_chat`'s.
    """
    runtime = kind_runtime(config.messages_policy)
    plan = runtime.decision_call(role, material)
    began = time.monotonic()
    try:
        result = await _stream_chat(
            config,
            clients,
            opening,
            agent,
            subagent,
            model,
            plan.messages,
            thinking=config.messages_decision_thinking,
            kind=plan.kind,
        )
    except BaseException as exc:
        _report_decision(
            observer,
            _decision_facts(
                role,
                agent,
                subagent,
                model,
                usage=None,
                began=began,
                error=failure_text(exc),
            ),
        )
        raise
    _report_decision(
        observer,
        _decision_facts(
            role,
            agent,
            subagent,
            model,
            usage=result.usage.to_wire(),
            began=began,
        ),
    )
    return decision_text(result)


async def _ask_model(
    config: Config,
    clients: dict[str, Client],
    opening: asyncio.Lock,
    agent: str,
    subagent: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    usage: str = "",
    observer: DecisionObserver | None = None,
) -> str:
    """The select decision, as the model's raw JSON reply text.

    One decision call over the conversation's document; `usage` is the context
    figure the instruction prints — the same one the status bar and the
    selector read.  The call rules are `_ask_material`'s, and the answer is
    unchecked: the kind's pipeline checks it.
    """
    return await _ask_material(
        config,
        clients,
        opening,
        agent,
        subagent,
        model,
        "select",
        DecisionMaterial(messages=messages, usage=usage),
        usage=usage,
        observer=observer,
    )


async def _ask_selector(
    config: Config,
    clients: dict[str, Client],
    opening: asyncio.Lock,
    agent: str,
    subagent: str,
    model: str,
    messages: list[dict[str, Any]],
    selectable: list[str],
    *,
    usage: str = "",
    observer: DecisionObserver | None = None,
) -> str:
    """The trim decision, as the model's raw JSON reply text.

    The kind shapes the document from the messages; `selectable` is the seam's
    candidate set, handed to an injected selector so a test can script an
    answer against it.
    """
    return await _ask_material(
        config,
        clients,
        opening,
        agent,
        subagent,
        model,
        "trim",
        DecisionMaterial(messages=messages, selectable=list(selectable), usage=usage),
        usage=usage,
        observer=observer,
    )


async def _ask_screen(
    config: Config,
    clients: dict[str, Client],
    opening: asyncio.Lock,
    agent: str,
    subagent: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    observer: DecisionObserver | None = None,
) -> str:
    """The recall screen decision, as the model's raw JSON reply text.

    **The keep question over the assembled context**: the document sent is the
    kept messages and the recalled ones together, in the kind's order, as the
    kind shapes it.  The call is consumed inside the rebuild and is never
    written into a conversation.
    """
    return await _ask_material(
        config,
        clients,
        opening,
        agent,
        subagent,
        model,
        "screen",
        DecisionMaterial(messages=messages),
        observer=observer,
    )


async def _watched_stream_call(client: Client, arguments: dict[str, Any]) -> Any:
    """One `stream_chat` call with the agent loop's stall watchdog.

    **A stall, not a total clock.**  The deadline sits on the wait for the next
    progress chunk and every chunk restarts it — the rule
    `slife.clients.model.MCPBackend._drain` states for a run's own model call:
    a slow-but-live answer is never cut, and a provider that has gone quiet for
    `work.stall` seconds is indistinguishable from one that has hung.  The
    progress handler exists only to feed that clock; its notifications stay on
    this hop and reach no transcript or observer.
    """
    stall = _T.timeouts.work.stall
    last = time.monotonic()

    async def on_progress(
        progress: float, total: float | None, message: str | None
    ) -> None:
        nonlocal last
        last = time.monotonic()

    task = asyncio.create_task(
        client.call_tool("stream_chat", arguments, progress_handler=on_progress)
    )
    try:
        while True:
            remaining = stall - (time.monotonic() - last)
            if remaining <= 0:
                raise StreamStallError(stall)
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if task in done:
                return await task
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(BaseException):
            await task


async def _stream_chat(
    config: Config,
    clients: dict[str, Client],
    opening: asyncio.Lock,
    agent: str,
    subagent: str,
    model: str,
    asked: list[dict[str, Any]],
    *,
    thinking: str,
    kind: str,
) -> StreamChatResult:
    """One silent `stream_chat` call: the transport every decision shares.

    **The call is silent.**  No tool is advertised; the instruction in `asked`
    asks for one JSON object in the reply text, and `thinking` is the
    decision's thinking mode.  The progress handler attached below exists only
    to feed the stall watchdog: the server reports progress only to a caller
    that asked for a token, and those notifications stay on this hop, so a
    decision reaches no transcript and no observer.

    The client is opened once per *model server* and kept for the process — the
    agent server's arrangement, for the agent server's reason: a handshake per
    call is a handshake per call.  Keyed by URL because a server speaks one wire
    format for every provider that uses it.

    **No total timeout, but a stall watchdog.**  A slow-but-live answer is the
    model service's business and only makes the run late; a provider that sends
    no chunk for `work.stall` is declared stalled (`StreamStallError`), the same
    rule the loop's own model call applies, so the caller's fail-open path
    reports the reason instead of the run hanging on the context RPC's clock.

    **An answer this build cannot read is refused, not read as a silent one.**
    FastMCP leaves `CallToolResult.data` as `None` whenever the far end sent no
    structured content, and `StreamChatResult.from_wire(None)` builds an empty
    result — so a model server from another build would arrive here as "the model
    answered with nothing": the caller raises, logs the call as failed and keeps
    the context, with the log pointing at the model's output rather than at the
    transport.  `slife.clients.model` raises for exactly this on the loop's own
    hop, and this is the same check with the same sentence, because the cause is
    the same: a daemon from another build.
    """
    name, provider, settings = config.resolve(model)
    url = config.server(provider.api).url
    async with opening:
        if url not in clients:
            clients[url] = await open_server(
                url,
                name=API_SERVER_NAMES[provider.api],
                fallback_tool="stream_chat",
            )
    arguments: dict[str, Any] = {
        "provider": name,
        "model": settings.model,
        "agent": agent,
        "subagent": subagent,
        # The model server's usage line says whose call it served and what
        # kind: reading the decision apart from the run's own calls is the
        # whole reason the word travels.
        "kind": kind,
        "tools": [],
        "thinking": thinking,
        # **Zero sampling.**  The decision is a selection, so the same
        # conversation should produce the same answer; a provider that is
        # configured for variety is overridden for this call only.
        "temperature": 0.0,
        "messages": asked,
    }
    cap = _decision_output_cap(config)
    if cap > 0:
        # **The decision's own output allowance, not the model's.**  The answer
        # is one keep-list; the policy's `decision_output` is what the pager
        # reserved for it.  Left to the model's configured `max_tokens` (hundreds
        # of thousands of tokens) a repeating model streams until the caller's
        # request clock — a screen answer of 356k tokens ran 768 s while the
        # rebuild's own RPC deadline is 300 s — and the stalled answer is then
        # reported as a transport timeout.
        if thinking == "enabled":
            # Thinking is paid out of the same cap (the adapters budget it at
            # half of `max_tokens`), so a thinking decision is given twice the
            # allowance: the answer keeps its whole `decision_output`.
            cap *= 2
        arguments["max_tokens"] = cap
    try:
        result = await _watched_stream_call(clients[url], arguments)
    except Exception as exc:  # noqa: BLE001 — a model server from another build
        # **A model server that predates the `max_tokens` parameter refuses the
        # keyword before calling the provider** ("1 validation error for
        # call[stream_chat]: max_tokens — Unexpected keyword argument").  The
        # decision still works without the cap, so retry once without it rather
        # than fail every decision until the fleet is restarted together.
        if (
            "max_tokens" in arguments
            and "max_tokens" in str(exc)
            and "Unexpected keyword argument" in str(exc)
        ):
            arguments = {
                key: value for key, value in arguments.items() if key != "max_tokens"
            }
            result = await _watched_stream_call(clients[url], arguments)
        else:
            raise
    if not isinstance(result.data, dict):
        raise unreadable("the model server", "return a stream_chat result", result.data)
    try:
        return StreamChatResult.from_wire(result.data)
    except KeyError as exc:
        raise unreadable(
            "the model server", "return a stream_chat result", result.data
        ) from exc


def _decision_output_cap(config: Config) -> int:
    """The most tokens one decision answer may generate: the policy's
    `decision_output`.

    **The setting is the call's cap, not only a page-budget reservation.**  A
    policy that asks no decision model has no such field, and answers 0 so the
    call keeps the model's configured completion request.
    """
    settings = getattr(config.messages_policy, "settings", None)
    return int(getattr(settings, "decision_output", 0) or 0)


def decision_text(result: StreamChatResult) -> str:
    """The structured reply's text, as the raw text the caller will parse.

    A decision asks for one JSON object in the reply; a reply with no text is
    an `Unanswered`.
    """
    text = (result.text or "").strip()
    if not text:
        raise Unanswered("the reply held no structured answer")
    return text


def build_server(
    config: Config,
    *,
    source: Callable[[], Config] | None = None,
    embedder: Embedder | None = None,
    ask: DecisionModel | None = None,
    select: Selector | None = None,
    screen: Screener | None = None,
    on_decision: DecisionObserver | None = None,
) -> FastMCP:
    """Build the context server.

    `embedder` and `ask` are injectable so the whole plugin — save, read, recall,
    restore, rebuild — can be exercised over the in-memory transport with no
    network at all.  In production the embedder is opened once against the
    embeddings server, because a run is written with its vector in one
    transaction and a store that cannot embed stores nothing; and `ask` is the
    real model call, opened once per model server.  `screen` is the recall
    screen's seam, injectable for the same reason.

    `ask` is the *decision's* seam rather than the transport's, which is the one
    worth having: what a test of a rebuild wants to vary is what the model
    answered, and a fake model server would make it vary the wire instead.
    The mechanical half a rebuild runs is the policy `config.messages_policy`
    resolves from the home's `context.yaml` (`slife.libs.live_context`); a
    test varies it by handing in a config whose `context_config` defines
    another policy.  The trace switch is the same file's `trace:` section.

    `on_decision` is the observer every decision call's facts are reported to
    (`DecisionObserver`) — the missing usage beside the run's own bill, which
    the model server logs but nothing reads.  It is instrumentation: an
    observer that raises is logged and the decision still answers.
    """
    #: The embedder, opened on first use.
    #:
    #: **One per home**, because the endpoint comes from `servers:` and is the
    #: machine's, while the model and its width come from the embeddings
    #: plugin's `describe` — which answers for the home the call came from.
    #: One connection for the process would fix the first home's model on every
    #: other, and an index built at one width cannot be searched at another.
    #: The hub states the same rule for its catalogue (`embedding_for`).
    embeddings: dict[str, EmbedderConnection] = {}

    def embedding_for() -> EmbedderConnection:
        """The embedder of the home this call is for, opened on first use."""
        found = embeddings.get(home_key())
        if found is None:
            found = EmbedderConnection(current(), embedder=embedder)
            embeddings[home_key()] = found
        return found

    async def embedding_of_call() -> Embedder:
        """The embedder of the home this call is for, ready to use."""
        return await embedding_for().get()

    def current() -> Config:
        """The config this call is served from, not the one this daemon started on.

        This process is shared by every home on the machine, and the model a
        `rebuild` names comes from the caller's conversation.  Resolving that
        reference against the daemon's own `slife.yaml` made every rebuild in a
        second home fail as a `ConfigError` — swallowed as "keep the context",
        so recall never ran there.  `for_the_call` is the rule the agent server
        and the hub already use.
        """
        return for_the_call(source, config)

    async def write_trace(
        trace: TraceSettings, trace_root: Path, event: dict[str, Any]
    ) -> None:
        """Append one rebuild event, when this home asked for tracing.

        **Instrumentation, never a failure.**  A trace that cannot be written
        is logged and the rebuild continues: the research record must not take
        a conversation down with it.
        """
        if not trace.enabled:
            return
        try:
            await off_loop(
                write_event,
                trace_root,
                str(event.get("agent") or ""),
                str(event.get("subagent") or ""),
                event,
            )
        except Exception as exc:  # noqa: BLE001 — instrumentation, not the work
            logger.warning("context_trace_failed reason=%s", failure_text(exc))

    #: Files whose indexes have been brought up to date, once per process.  A
    #: file created after the startup pass is not re-synced: its own save writes
    #: the vector for the run it is saving, and the only thing a sync would add
    #: is re-embedding runs that do not exist yet.
    synced: set[Path] = set()

    #: **The check and the sync are one step per file.**  Two callers reaching
    #: a file created after the startup pass together would both run `indexed`
    #: — the membership check sits before a network-length await — and both
    #: place vectors for the same runs: `message_chunk` has no uniqueness on
    #: `(message_id, chunk_index)`, so the duplicates persist, consume KNN places
    #: and inflate the index's vector count.  A lock per path makes the second
    #: caller wait and then see the mark.
    syncing: dict[Path, asyncio.Lock] = {}

    async def indexed(store: MessageStore, model: Embedder) -> None:
        """Bring one file up to date with `model`, or say why it cannot be."""
        await store.sync_indexes(model)
        status = store.index_status(model)
        if not status["ready"]:
            raise RuntimeError(
                f"the messages at {store.path} cannot be searched semantically: "
                + "; ".join(status["problems"])
            )
        synced.add(store.path)
        logger.info("indexed %s (%s)", store.path, status)

    async def sync_once(store: MessageStore) -> None:
        """Bring one file up to date once, whoever asks first (`syncing`)."""
        if store.path in synced:
            return
        lock = syncing.setdefault(store.path, asyncio.Lock())
        async with lock:
            if store.path not in synced:
                await indexed(store, await embedding_of_call())

    async def store_of(agent: str, subagent: str) -> MessageStore:
        """One conversation's store, with its indexes brought up to date."""
        store = await off_loop(store_for, agent, subagent)
        await sync_once(store)
        return store

    async def read_store_of(agent: str, subagent: str) -> MessageStore | None:
        """As `store_of`, for a read: `None` when the conversation was never written.

        **A read must not create the conversation it is reading.**  See
        `slife.libs.store.db.read_store_for` — a stale subagent name would
        otherwise come back as a directory with no record.
        """
        store = await off_loop(read_store_for, agent, subagent)
        if store is not None:
            await sync_once(store)
        return store

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncGenerator[dict[str, Any]]:
        """Start without touching any home's stores.

        **A store is brought up to date on first use**, by the call that is for
        its home and with that home's embedding model (`sync_once`).  A daemon
        that walked every known home at start-up would be doing work nobody
        asked for, and one home from another build — a file or configuration
        this build refuses — would take the daemon down before it served anyone.
        The refusal belongs to the call that uses it.

        The hook still owns what the process opened: one embedder per home and
        one connection per model server, closed on the way out.
        """
        try:
            yield {}
        finally:
            # Both halves of what this process holds open: the embedder it opened
            # for a call, and one connection per model server it was asked to
            # decide with.  Cleared as well as closed, because this hook is not
            # the process's lifetime over the in-memory transport — a client left
            # in place is one the next connection is handed already shut, and
            # every `rebuild` of it would fail at its first ask.
            for connection in embeddings.values():
                await connection.close()
            for client in list(model_clients.values()):
                await close_server(client)
            model_clients.clear()

    mcp: FastMCP = house_server(
        SERVER_NAME, instructions=INSTRUCTIONS, lifespan=lifespan
    )

    #: The decision-model call: one client per model server kept for the
    #: process, and one opener at a time for the lazily-built connections.
    model_clients: dict[str, Client] = {}
    opening = asyncio.Lock()

    injected_ask = ask
    injected_select = select
    injected_screen = screen

    async def observed(
        kind: str,
        agent: str,
        subagent: str,
        model: str,
        call: Callable[[], Awaitable[str]],
    ) -> str:
        """Run an injected seam and report its call without a measured usage.

        A test seam answers with text only, so its tokens are unmeasured; the
        call itself is still reported, so an observer counting calls sees it.
        """
        began = time.monotonic()
        try:
            answer = await call()
        except BaseException as exc:
            _report_decision(
                on_decision,
                _decision_facts(
                    kind,
                    agent,
                    subagent,
                    model,
                    usage=None,
                    began=began,
                    error=failure_text(exc),
                ),
            )
            raise
        _report_decision(
            on_decision,
            _decision_facts(kind, agent, subagent, model, usage=None, began=began),
        )
        return answer

    async def ask_seam(
        agent: str,
        subagent: str,
        model: str,
        material: DecisionMaterial,
        *,
        usage: str = "",
    ) -> str:
        """The selected kind's durable decision: an injected model or the real call."""
        if injected_ask is not None:
            injected = injected_ask
            return await observed(
                "select",
                agent,
                subagent,
                model,
                lambda: injected(
                    agent, subagent, model, material.messages, usage=usage
                ),
            )
        return await _ask_model(
            current(),
            model_clients,
            opening,
            agent,
            subagent,
            model,
            material.messages,
            usage=usage,
            observer=on_decision,
        )

    async def select_seam(
        agent: str,
        subagent: str,
        model: str,
        material: DecisionMaterial,
        *,
        usage: str = "",
    ) -> str:
        """The live selector: an injected selector or the real call."""
        if injected_select is not None:
            injected = injected_select
            return await observed(
                "trim",
                agent,
                subagent,
                model,
                lambda: injected(
                    agent,
                    subagent,
                    model,
                    material.messages,
                    material.selectable,
                    usage=usage,
                ),
            )
        return await _ask_selector(
            current(),
            model_clients,
            opening,
            agent,
            subagent,
            model,
            material.messages,
            material.selectable,
            usage=usage,
            observer=on_decision,
        )

    async def screen_seam(
        agent: str,
        subagent: str,
        model: str,
        material: DecisionMaterial,
    ) -> str:
        """The recall screen: an injected screener or the real call."""
        if injected_screen is not None:
            injected = injected_screen
            return await observed(
                "screen",
                agent,
                subagent,
                model,
                lambda: injected(agent, subagent, model, material.messages),
            )
        return await _ask_screen(
            current(),
            model_clients,
            opening,
            agent,
            subagent,
            model,
            material.messages,
            observer=on_decision,
        )

    async def services_for(
        *,
        agent: str,
        subagent: str,
        store: Any | None = None,
        model: str = "",
        prompt_window: int = 0,
        context_tokens: int = 0,
    ) -> StoreServices:
        """What a kind's store-side runtime is handed for one call.

        The plugin owns the store, the model transport and the embedder
        connections; the runtime owns the pipeline.  The config is read per
        call (`current`), because one daemon serves every home.
        """
        config_now = current()
        trace = config_now.context_config.trace
        trace_root = config_now.context_config.trace_root(home())

        async def trace_event(event: dict[str, Any]) -> None:
            await write_trace(trace, trace_root, event)

        async def rerank(
            query: str, documents: list[str], top_n: int
        ) -> list[tuple[int, float]] | None:
            return await embedding_for().rerank(query, documents, top_n=top_n)

        return StoreServices(
            policy=config_now.messages_policy,
            store=store,
            agent=agent,
            subagent=subagent,
            model=model,
            prompt_window=prompt_window,
            context_tokens=context_tokens,
            ask=ask_seam,
            select=select_seam,
            screen=screen_seam,
            embedder=embedding_of_call,
            rerank=rerank,
            trace=trace_event,
            tracing=trace.enabled,
            logger=logger,
            keyword_weight=config_now.messages_keyword_weight,
        )

    @mcp.tool
    async def remember(
        agent: str,
        messages: list[dict[str, Any]],
        subagent: str = "",
        token_count: int = 0,
        context_tokens: int = 0,
        usage: dict[str, int] | None = None,
        who_helped: str = "",
        what_model: str = "",
        channel: str = "",
        summary: str = "",
        tags: str = "",
        created_at: str | None = None,
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist one run's context messages, one row per message.

        Store the messages as they are; this is a record, not an interpretation.
        **The new messages join the live context in the same transaction**,
        which is why this answers with their ids: the caller appends those ids
        and a caller that did not get them back would have to guess what the
        store had just written.

        Args:
            agent: Whose memory.  With `subagent` it names the database file, so
                conversations are isolated from each other by construction.
            messages: The messages the run appended, in order: the user input
                delivered as the `_check_new_input` pair, every assistant
                message, tool call and result, and the `_check_new_answer` pair
                that ends it.
            subagent: Which of that agent's conversations; empty for its own.
            token_count: What the run cost, summed over every model call in it.
            context_tokens: The last model call's prompt plus completion — how
                large the conversation had become.  A different question from
                `token_count`: one is a bill, the other is what the context
                window has to hold.
            usage: The bill's breakdown — `prompt_tokens`, `completion_tokens`,
                `cache_read`, `cache_creation` — as `Usage.to_wire()` spells it.
            who_helped: The agent that answered.
            what_model: Which model answered, as `provider/model`.
            channel: Where the run's input came in from — `tui`, or a
                channel's key.
            summary: The summary a `message_summarize` call wrote for this run
                in flight; the agent server captures it at the save point.
            tags: The tags from that call, comma-separated.
            created_at: When the run's input arrived.  Defaults to now.
            completed_at: When the run ended.  Defaults to now.

        Returns:
            `message_ids` of the stored messages, in order, and the file they
            went into.
        """
        store = await store_of(agent, subagent)
        policy = current().messages_policy
        runtime = kind_runtime(policy)

        def extend(
            payload: Any, message_ids: list[int], saved: list[dict[str, Any]]
        ) -> Any:
            try:
                state = runtime.decode_state(payload)
            except ValueError as exc:
                raise ToolError(str(exc)) from None
            runtime.on_run_saved(state, message_ids)
            return runtime.encode_state(state)

        message_ids = await store.save_messages(
            messages=messages,
            embedder=await embedding_of_call(),
            token_count=token_count,
            context_tokens=context_tokens,
            usage=Usage.from_wire(usage) if usage is not None else None,
            who_helped=who_helped,
            what_model=what_model,
            channel=channel,
            summary=summary,
            tags=tags,
            created_at=created_at,
            completed_at=completed_at,
            live=LiveAppend(extend=extend),
        )
        logger.info(
            "stored %d message(s) %s for %s",
            len(message_ids),
            message_ids[:3],
            describe((agent, subagent)),
        )
        return {"message_ids": message_ids, "database": str(store.path)}

    def _caller(ctx: Context) -> tuple[str, str]:
        """Whose memory a model's call is about — read from the request.

        **There is no `agent` argument, and that is the whole point.**  A model
        that could name a database could read somebody else's memory, and the
        only thing standing between it and that would be a sentence in its own
        system prompt — which is an instruction, not a boundary.  The
        conversation is a fact the caller's side holds (`slife.clients.toolclient`
        attaches it to the call) and this side reads; the model neither sees it
        nor can write it.

        Raises:
            ToolError: If the call arrived without one.  Every real caller is
                the hub, which forwards what the agent gave it, so this is a
                caller that reached this server directly — a test, or a plugin
                that is not the agent — and it is better told than quietly served
                whatever it named.

        **The refusal is the house sentence with this plugin's own `why`**, which
        is the hole `slife.libs.plugin.audience.unaddressed` leaves for exactly
        this case: the situation is the shared one — a call that did not say
        whose it is, on a process that serves everybody — but the *reason* is
        this plugin's, because the road that always supplies an identity is the
        hub, and a reader who is told so knows where to look.
        """
        return conversation_reader(
            "memory to read",
            "the memory",
            why="it is reached through the toolhub, which forwards the "
            "caller's identity (`slife.libs.plugin.audience`)",
        )(ctx)

    # This docstring is the model's description, so it says what the tool
    # answers and nothing about why it is shaped this way.  The two arguments
    # that reasoning belongs to, kept here instead: **a bound narrows what you
    # see and never decides it** — a default window would hide runs with
    # nothing saying they were hidden, which is the one thing a browse must not
    # do — and **there is no argument naming whose memory to read**, because a
    # model that could name one could read somebody else's.
    @mcp.tool(meta=FOR_THE_MODEL)
    async def message_list(
        ctx: Context,
        since: str | None = None,
        until: str | None = None,
        limit: int = DEFAULT_MESSAGE_PAGE,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Browse the conversation's saved messages, newest first, one line per message.

        Each line carries `message_id`, when the message was written, its `role`,
        `kind` and `channel`, and a short `preview`; a damaged row says
        `unreadable: true` with an empty preview. Read one whole with
        `message_read`. A run's messages are saved when the run ends. Your own
        history: no argument names whose memory to read.

        Args:
            since: Lower bound on when the message was written — an ISO date or
                datetime, or one of: today, yesterday, tomorrow, now,
                last|this week|month|quarter|year, or '<N> day(s)|week(s)|month(s)|year(s) ago'.
                Omit for no lower bound.
            until: Upper bound — an ISO date or datetime, or one of: today,
                yesterday, tomorrow, now,
                last|this week|month|quarter|year, or '<N> day(s)|week(s)|month(s)|year(s) ago'.
                A date means the whole day. Omit for no upper bound.
            limit: How many messages this page may hold. Omit for the default
                page; zero or less means the same.
            offset: How many messages to skip — that is how you page back; more
                remain while `offset + len(entries) < total`.

        Returns:
            `entries` (`message_id`, `created_at`, `role`, `kind`, `channel`,
            `preview`, `unreadable` per message), `total` (messages in the
            window), `limit` and `offset`.
        """
        # `read_store_for` and not `store_of`: reading history needs the run
        # table and nothing else, so it must not need an embedding model.  A
        # browse that failed because the embeddings endpoint was down would be
        # a read coupled to a write's dependency.  Nor may it create the file:
        # a browse of a conversation that has never run is the empty page, not
        # a store this call invented (`read_store_for`).  Building the store is
        # still a blocking call — it opens the file and runs the schema — so it
        # goes off the loop like every other one here.
        agent, subagent = _caller(ctx)
        # **The window is the caller's input, so it is judged before the history
        # is.**  A spelling the grammar cannot place is refused even when the
        # conversation has never run and the page is empty — the refusal is
        # about what was asked, not about what was found.
        _checked_window(since, until)
        # The applied numbers are the answer's, so a caller pages by the size
        # this call actually used (`page_window`'s convention).
        size, start = page_window(
            limit, offset, unset=DEFAULT_MESSAGE_PAGE, cap=MAX_PAGE
        )
        store = await off_loop(read_store_for, agent, subagent)
        if store is None:
            return {"entries": [], "total": 0, "limit": size, "offset": start}
        records, total = await off_loop(
            store.messages, since=since, until=until, limit=size, offset=start
        )
        return {
            "entries": [record.to_listing() for record in records],
            "total": total,
            "limit": size,
            "offset": start,
        }

    @mcp.tool(meta=FOR_THE_MODEL)
    async def message_read(ctx: Context, message_id: int) -> dict[str, Any]:
        """One message in full, by the id `message_list` gave you.

        The stored message — role, content, tool calls, tool call id — with its
        `kind`, `summary`, `tags`, `created_at`, `channel` and `what_model`. Your
        own history, like `message_list` — an id resolves inside it and nowhere
        else.

        Args:
            message_id: The message to read, as `message_list` reported it.

        Returns:
            `message_id`, `message` (the stored wire message), `kind`, `summary`,
            `tags`, `created_at`, `channel` and `what_model`.
        """
        agent, subagent = _caller(ctx)
        store = await off_loop(read_store_for, agent, subagent)
        record = (
            await off_loop(store.message, message_id) if store is not None else None
        )
        if record is None:
            raise ToolError(f"no message {message_id} in {describe((agent, subagent))}")
        if record.body_unreadable:
            raise ToolError(
                f"the stored body of message {message_id} in "
                f"{describe((agent, subagent))} cannot be read; repair the message "
                f"store (restore a backup, or delete it and start afresh)"
            )
        wire = record.to_wire()
        # **The bill fields answer the operator's question, not this reader's.**
        # A reader of this message acts on its content, and the result is
        # bounded before it enters the conversation.  `unreadable` is a
        # listing's flag — a damaged body is refused above, so in a read it
        # could only ever be false.
        wire.pop("token_count", None)
        wire.pop("context_tokens", None)
        wire.pop("who_helped", None)
        wire.pop("usage", None)
        wire.pop("unreadable", None)
        wire["created_at"] = shown(wire["created_at"])
        return wire

    @mcp.tool(meta=FOR_THE_MODEL)
    async def message_search(
        ctx: Context,
        keywords: list[str] | None = None,
        sentences: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        exclude_context: bool = False,
    ) -> dict[str, Any]:
        """Search the conversation's saved messages by what one was about, or by what it did.

        `keywords` are words and exact strings from a message's content, tool
        calls and results; `sentences` are what it was about. Words and meaning
        combine; a message found by both ranks first. Each hit is the one line
        `message_list` gives, plus `similarity` (the meaning score, or `null`
        when only its words matched). Read one whole with `message_read`.

        **A hit need not contain the keywords.**  Meaning ranks the nearest
        messages whether or not they carry them; there is no exact-only mode.

        The whole log is searched by default, including messages the live
        context already holds; `exclude_context` leaves those out. Give at
        least one keyword or sentence; both empty is refused — `message_list`
        is the browse.

        Args:
            keywords: Words to look for — names, paths, an exact string. They
                rank messages that carry them first, but they are not a filter:
                when `sentences` is empty the same words are also read by
                meaning, so a hit may be a message that does not contain them.
            sentences: What to recall, in your own words, one sentence per idea.
                Read by meaning; another sentence is another chance to be found.
            since: Lower bound on when the message was written — an ISO date or
                datetime, or one of: today, yesterday, tomorrow, now,
                last|this week|month|quarter|year, or '<N> day(s)|week(s)|month(s)|year(s) ago'.
                Omit for no lower bound.
            until: Upper bound — an ISO date or datetime, or one of: today,
                yesterday, tomorrow, now,
                last|this week|month|quarter|year, or '<N> day(s)|week(s)|month(s)|year(s) ago'.
                A date means the whole day. Omit for no upper bound.
            limit: How many hits this page may hold.
            exclude_context: Leave the messages the live context already holds
                out of the answer. False by default: a message in the context
                is still one you may want to read or name.

        Returns:
            The one search answer: `results` (`message_id`, `created_at`, `role`,
            `kind`, `channel`, `preview`, `unreadable`, `similarity`), `best`,
            `confidence` (`sure`, `weak`, `none`), `browsed` (always false here;
            `message_list` is the browse) and `limit`.
        """
        agent, subagent = _caller(ctx)
        words = [word for word in (keywords or []) if terms(word)]
        asked = [sentence.strip() for sentence in (sentences or []) if sentence.strip()]
        if not words and not asked:
            raise ToolError(
                "message_search needs something to look for — `keywords`, "
                "`sentences`, or `message_list` to browse the history without one."
            )
        # **The window is the caller's input, so it is judged before the
        # history is** — `message_list`'s rule.  Reaching the store first would
        # make a bad `since` wait behind an index sync and report that failure
        # instead of this refusal.
        _checked_window(since, until)
        store = await read_store_of(agent, subagent)
        if store is None:
            # A conversation that was never written has no history to search,
            # and the answer is the empty page rather than a store invented to
            # have searched it.
            return search_answer([], scores=[], worded=False, limit=page_limit(limit))
        # The store's keyword leg reads one string, and its terms are ANDed
        # either way; those same words are the meaning query when no sentence is
        # given.
        query = " ".join(words)
        # The search runs on the caller's `keyword_weight`, the same vote the
        # rebuild's recall reads: one home, one weight between the legs.
        # **The live list is the caller's choice, not the tool's rule.**  A run
        # in the context is still history the model may want to read or name,
        # so it is included unless `exclude_context` asks otherwise; only the
        # rebuild's recall treats "in hand" as "not missing" (`_recall_into`).
        live: list[int] = []
        if exclude_context:
            runtime = kind_runtime(current().messages_policy)
            try:
                stored = await off_loop(store.context)
                live = (
                    runtime.state_messages(runtime.decode_state(stored))
                    if stored is not None
                    else []
                )
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        ranked = (
            await store.recall(
                query=query,
                sentences=asked,
                embedder=await embedding_of_call(),
                since=since,
                until=until,
                limit=limit,
                exclude=live,
                keyword_weight=current().messages_keyword_weight,
            )
        )[: page_limit(limit)]
        # **A damaged hit is flagged, not fatal.**  A search page is a read like
        # the browse, not a conversation to rebuild: one row whose body cannot
        # be read travels as its listing line (`unreadable: true`, empty
        # preview) and the rest of the page still answers.  `messages_by_ids`
        # is the context's strict reader; an id no row has (a stale index
        # entry) is skipped.
        found, _ = await off_loop(
            store.fetch_messages, [message_id for message_id, _ in ranked]
        )
        records = {record.message_id: record for record in found}
        entries: list[dict[str, Any]] = []
        for message_id, similarity in ranked:
            record = records.get(message_id)
            if record is None:
                continue
            entry = record.to_listing()
            entry["similarity"] = similarity
            entries.append(entry)
        # **Word evidence comes from the keyword leg, not from a missing
        # score.**  A hit found by both legs carries the meaning score, so a
        # page whose every hit really does contain the words has no `None`
        # similarity — and reporting `confidence: none` for an exact match
        # hides the one certain fact the page has.  The page's own ids are what
        # is asked about: evidence outside the page is not evidence about it.
        worded = bool(
            words
            and await off_loop(
                store.matched_words,
                query,
                [entry["message_id"] for entry in entries],
            )
        )
        return search_answer(
            entries,
            scores=[entry["similarity"] for entry in entries],
            worded=worded,
            limit=page_limit(limit),
        )

    @mcp.tool(name=MESSAGE_SUMMARIZE, meta=FOR_THE_MODEL)
    async def message_summarize(
        ctx: Context,
        message_id: int | None = None,
        summary: str | None = None,
        tags: str | None = None,
    ) -> dict[str, Any]:
        """Write a summary and tags for a message, so a keyword search can find it.

        A summary is one or two sentences about what the message was about; tags
        are comma-separated words. Either or both. They join what a search by
        words reads, so the message can be found by words it never said.

        Omit `message_id` to annotate the run being executed: the annotation is
        captured now and written when this run is saved, on its answer message
        (or its last message when the run has no answer). With a `message_id`,
        an earlier message is annotated at once.

        Args:
            message_id: The message to annotate; omit for the run being executed.
            summary: What the message was about, in a sentence or two. Empty
                clears the summary; omit to keep it.
            tags: Comma-separated words to file it under. Empty clears the
                tags; omit to keep them.

        Returns:
            `status` (`captured` for the running run, `updated` for a written
            message), `message_id` (`null` for a captured one) and, when
            captured, `message` — a sentence saying when it is written.
        """
        agent, subagent = _caller(ctx)
        # **`None` means "not named", `""` means "clear this field".**  The
        # refusal is for a call that named neither, not for one that named an
        # empty field: `{"summary": ""}` clears the summary and keeps the tags.
        summary = None if summary is None else summary.strip()
        tags = None if tags is None else tags.strip()
        if summary is None and tags is None:
            raise ToolError(f"{MESSAGE_SUMMARIZE} needs a summary and/or tags")
        if message_id is None:
            return {
                "status": "captured",
                "message_id": None,
                "message": (
                    "annotation captured for the current run — written when "
                    "this run is saved"
                ),
            }
        store = await off_loop(store_for, agent, subagent)
        changed = await off_loop(
            store.update_summary, message_id, summary=summary, tags=tags
        )
        if not changed:
            raise ToolError(f"no message {message_id} in {describe((agent, subagent))}")
        logger.info(
            "summarized message %s for %s", message_id, describe((agent, subagent))
        )
        return {"status": "updated", "message_id": message_id}

    # --- the two decisions ---------------------------------------------------
    #
    #  Harness RPCs, unmarked, and the caller is the agent server (or a direct
    #  RPC caller).  They carry the conversation id as an ordinary argument
    #  rather than in `_meta`: the agent server already knows whose conversation
    #  it is running, unlike a model's own read above.  The selected kind's
    #  runtime owns what each endpoint computes; this block owns the store
    #  lookup, the kind-mismatch refusal and the wiring.

    def _configured_prompt_window(model: str) -> int:
        """The prompt budget the config gives *model*: window minus `max_tokens`.

        **The fallback for a caller that names none.**  The run-running
        callers pass the conversation's own budget (`prompt_window`), because
        that is the number the conversation was started on and an edit must not
        reach a run already running.  A direct RPC caller — a test, a tool —
        has no conversation, and `0` asks this plugin to resolve the model's
        from the caller's home config.  The model entry states the window and
        the loader refuses an entry that does not, so this is a real number.

        **A model the config cannot resolve is a failure, not a zero.**  A
        window that cannot be *asked for* fails the rebuild — its tool result
        is the sentence the model reads, and the run keeps the context it had
        — rather than leaving a recall to spend by retrieval width with no
        token cap (SDD Appendix C: a weaker path is not a substitute for a
        missing capability).
        """
        return int(current().resolve(model)[2].prompt_window)

    @mcp.tool
    async def forget(agent: str, subagent: str = "") -> dict[str, Any]:
        """Clear a conversation's live context, and keep every message of it.

        Called by the agent server's `reset`: dropping the in-memory loop alone
        is not clearing the conversation, because the next message under that
        key restores — so the stored state is replaced with the selected kind's
        fresh state (no kept messages).

        **The messages are not deleted.**  They are the log, and the log is
        storage rather than state: `message_list` goes on finding all of them,
        and what changed is only which of them this conversation is made of.

        **A conversation that was never written is answered, not created.**
        Opening a store makes its directory and file; a reset of a name that
        never ran has nothing to clear, and creating a store to clear it would
        leave a conversation behind.

        Args:
            agent: Whose conversation.
            subagent: Which of that agent's conversations; empty for its own.

        Returns:
            `forgotten`: whether there was a stored context to clear.
        """
        store = await read_store_of(agent, subagent)
        if store is None:
            return {"forgotten": False}
        runtime = kind_runtime(current().messages_policy)
        await off_loop(store.set_context, runtime.encode_state(runtime.fresh_state()))
        logger.info("forgot the context of %s", describe((agent, subagent)))
        return {"forgotten": True}

    @mcp.tool
    async def restore(
        agent: str,
        messages: list[dict[str, Any]],
        subagent: str = "",
    ) -> dict[str, Any]:
        """Put a conversation back on the context it had when it last stopped.

        Called **once, when a conversation starts** — the first message under a
        key — which is the moment a process that restarted, or a loop that was
        reaped for being idle, finds out it is continuing something.

        The selected kind's runtime renders the stored value (`store_restore`):
        its codec decodes the opaque stored state and the kept message rows are
        replayed from `messages.db`.  A conversation whose context has never
        been recorded gets its own messages back unchanged, which is the honest
        answer for a key that is genuinely new.

        Args:
            agent: Whose conversation.
            messages: What the caller holds now — the fixed head (the system
                prompt and the opening user message).  It is preserved in front
                of the restored rows.
            subagent: Which of that agent's conversations; empty for its own.

        Returns:
            The kind's restore answer: `messages` (the rebuilt list), the
            stored selection, `rows` (the stored record rows themselves), and
            the damage lists `missing` / `unreadable`.  **The damage is
            reported, not dropped**: the live-context caller refuses a restore
            with either list non-empty, while the window's transcript reader
            draws the rows it has and names the damage.
        """
        policy = current().messages_policy
        store = await read_store_of(agent, subagent)
        stored = await off_loop(store.context) if store is not None else None
        services = await services_for(agent=agent, subagent=subagent, store=store)
        return await kind_runtime(policy).store_restore(services, stored, messages)

    @mcp.tool
    async def trim(
        agent: str,
        messages: list[dict[str, Any]],
        state: dict[str, Any] | None = None,
        hidden: list[str] | None = None,
        carried: int = 0,
        subagent: str = "",
        model: str = "",
        prompt_window: int = 0,
        context_tokens: int = 0,
    ) -> dict[str, Any]:
        """Run the selected kind's transient selection over the live view.

        The kind asks its decision inside the tool body, and this is the RPC
        face of that decision: the live list, the live state and the run's
        hidden set go in; the selection and the kind's report come back.
        Nothing is persisted.
        """
        policy = current().messages_policy
        store = await store_of(agent, subagent)
        if prompt_window <= 0:
            prompt_window = _configured_prompt_window(model)
        services = await services_for(
            agent=agent,
            subagent=subagent,
            store=store,
            model=model,
            prompt_window=prompt_window,
            context_tokens=context_tokens,
        )
        return await kind_runtime(policy).store_trim(
            services, messages, state, list(hidden or []), carried
        )

    @mcp.tool
    async def rebuild(
        agent: str,
        messages: list[dict[str, Any]],
        state: dict[str, Any] | None = None,
        subagent: str = "",
        model: str = "",
        carried: int = 0,
        publish: bool = True,
        context_tokens: int = 0,
        prompt_window: int = 0,
    ) -> dict[str, Any]:
        """Decide what this run's context is: the selected kind's rebuild pipeline.

        Called from the harness tool after the run's input was delivered — at
        the first boundary, or mid-run after a cut-in.  The running run's
        messages have no saved id yet; `carried` carries them back verbatim, so
        the selection is the saved context only.

        **The pipeline is the kind's** (`store_rebuild`): the decision call,
        the recall funnel, the screen, the new live state and the answer's
        report shape.  This endpoint owns the store lookup, the kind-mismatch
        refusal, the prompt-window fallback and the injections the selected
        definition's settings and transport need.

        Args:
            agent: Whose conversation.
            messages: The conversation as the caller holds it.  This is what
                the decision model reads — not a re-render of the stored
                messages, which would be a second opinion about what is in hand.
            state: The caller's live state payload (the kind's encoded state);
                None for a caller with no state yet.
            subagent: Which of that agent's conversations; empty for its own.
            model: Which model this conversation runs on, as `provider/model`.
            carried: How many messages at the **end** of `messages` are the
                running run's unsaved messages; they are re-appended verbatim.
            publish: Whether the decision is written back to the conversation's
                live state (`False` for an agent task's private clone).
            context_tokens: The last LLM call's size, for the decision's figure.
            prompt_window: The space a request's prompt has, in tokens.
        """
        policy = current().messages_policy
        store = await store_of(agent, subagent)
        if prompt_window <= 0:
            if not model:
                logger.info("recall_window_default_model")
            prompt_window = _configured_prompt_window(model)
        services = await services_for(
            agent=agent,
            subagent=subagent,
            store=store,
            model=model,
            prompt_window=prompt_window,
            context_tokens=context_tokens,
        )
        return await kind_runtime(policy).store_rebuild(
            services, messages, state, carried, publish
        )

    return mcp


def main(argv: list[str] | None = None) -> int:
    return serve_plugin(
        argv,
        server_name=SERVER_NAME,
        config_key=CONFIG_KEY,
        build=lambda config: build_server(config, source=load_cached),
        logger=logger,
        note=lambda _config: f"messages in {agents_dir()}",
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
