"""Who a log line is about: the conversation a call is serving, and its run.

**A server here is one process for every conversation, and its log is one
file.**  Without a name on the line, `tool_search failed` says nothing about
which conversation paid for it.  So the conversation is a *context*: set once
where a call's arguments name it (`TraceMiddleware`, in
`slife.libs.plugin.protocol`) and read by every record the formatter writes
(`TraceFilter`).

**The run is the other half of the same question.**  A conversation runs one
run at a time, but one run crosses several processes — the context store, a
model backend — and one conversation can be served by two processes at once
(the agent server and an agent task).  `agent/subagent` therefore cannot say
which run a line in a shared daemon's log belongs to.  A run token is minted
when the run starts (`new_run`, or `begin_run` where its scope crosses an
await), carried on every hop's `_meta` (`slife.libs.plugin.audience.ROUND`),
read back by the receiving server's `TraceMiddleware`, and printed beside the
conversation.

**Why a contextvar and not a parameter.**  The code that logs deepest —
`slife.libs.agent.loop`, `slife.clients.gateway` — deliberately does not know
which conversation it is serving, and threading a name through every call
would make it know.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import uuid
from collections.abc import Generator

#: The conversation a call is serving, as `agent` or `agent/subagent`.  Empty
#: outside a call: a server's start-up, a poll loop, a shutdown.
_trace: contextvars.ContextVar[str] = contextvars.ContextVar(
    "slife_log_trace", default=""
)

#: The run a call is serving, as an opaque token.  Empty outside a run: the
#: same start-up, a poll loop, a call that names no conversation.
_run: contextvars.ContextVar[str] = contextvars.ContextVar(
    "slife_log_run", default=""
)


def describe(agent: str, subagent: str = "") -> str:
    """The conversation as a log line names it: `jack` or `jack/echo`.

    The same spelling `slife.plugins.agent.core.describe` uses in its own
    lines, kept here so that a trace and a message cannot disagree about one
    conversation.
    """
    return f"{agent}/{subagent}" if subagent else agent


@contextlib.contextmanager
def tracing(agent: str, subagent: str = "") -> Generator[None]:
    """Name the conversation for every log record written inside this block.

    **A call that names nobody leaves the trace alone.**  Not every tool serves
    a conversation — a clock, a search, a catalogue read — and clearing the trace
    for one of them would lose the conversation of the run that called it.  So
    the empty case is a no-op rather than a reset.
    """
    if not agent:
        yield
        return
    token = _trace.set(describe(agent, subagent))
    try:
        yield
    finally:
        _trace.reset(token)


@contextlib.contextmanager
def running(token: str) -> Generator[None]:
    """Put a run token on every record written inside this block.

    **An empty token is a no-op**, for `tracing`'s reason: a call that names no
    run keeps whatever run its caller is executing, and clearing it would lose
    the run of the hop that made the call.
    """
    if not token:
        yield
        return
    handle = _run.set(token)
    try:
        yield
    finally:
        _run.reset(handle)


def new_run() -> str:
    """A fresh run token, minted where a run starts.

    **Opaque and minted rather than a store id**, because no row id exists
    until the run is recorded — and a cancelled run often never gets one.  The
    token exists from the run's first step, which is what lets a line written
    in another process be joined to the run that caused it.
    """
    return uuid.uuid4().hex


def begin_run() -> tuple[str, contextvars.Token[str]]:
    """Mint a token and put it on the records written from here.

    **The pair form of `running`**, for the agent server: its run is closed
    after the `run_done` line.  `end_run` is the reset.
    """
    token = new_run()
    return token, _run.set(token)


def end_run(handle: contextvars.Token[str]) -> None:
    """Undo `begin_run`, restoring the run that was there before."""
    _run.reset(handle)


def current() -> str:
    """The conversation being served, or `""` outside one."""
    return _trace.get()


def current_run() -> str:
    """The run being served, or `""` outside one."""
    return _run.get()


class TraceFilter(logging.Filter):
    """Put the ambient conversation and run on every record, for the formatter.

    A filter rather than a `LoggerAdapter`, because the loggers that matter are
    module-level and shared: an adapter would have to be threaded through every
    call site that already exists.  The formatter decides how it reads; the
    filter only says whether there is one.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        trace = _trace.get()
        run = _run.get()
        # Leading space so the formatter's own separator is unchanged when there
        # is no conversation: `slife.db: ...` stays as it was.
        if trace and run:
            record.slife_trace = f" [{trace} run={run}]"
        elif trace:
            record.slife_trace = f" [{trace}]"
        elif run:
            # A call may carry a run without a conversation — a model backend
            # whose caller named no key.  The run is still worth printing:
            # hiding it would make one run's lines the only unjoinable ones.
            record.slife_trace = f" [run={run}]"
        else:
            record.slife_trace = ""
        return True
