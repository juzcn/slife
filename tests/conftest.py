"""Shared test setup.

Four autouse fixtures, each guarding something every test would otherwise have
to remember, and the first is the difference between a test suite and a loaded
gun: **every test runs against its own data directory.**

The reason is the last act of `slife.main`.  When the last client exits it stops
the shared MCP servers, and "the last client" is decided by pid liveness against
whatever data directory is in force.  A test that reaches that path with the
default data directory therefore stops a developer's real daemons — and under a
checkout `data_dir()` resolves to *the checkout itself*, so the default is
exactly the directory they are running against.  The symptom is a server that
keeps disappearing rather than a failing test, which is the worst way for it to
show up.

Autouse, and here rather than in the two modules that first needed it, because
the tests it protects are the ones that never mention the data directory — and
because a hazard guarded in two files out of eight is a hazard that comes back
the next time somebody adds a file.  `test_smoke.py` already calls `main()`
directly from a module that had no such guard.

The second is about a dependency rather than a directory, and it is here for the
same reason: the token estimator will fetch a few megabytes of vocabulary over
the network the first time it is asked for one, and a suite that claims to need
no network must not acquire one because a test happened to size a run.  Its
docstring below says what it pins and how a test opts back in.

The third is **the same gun as the first, pointed at the addresses**.  The two
that guard a directory cover `/agents`; nothing covered the ports, and a port is
what a hand-over needs.

The rest is about the run rather than any one test: a watchdog for a wedged
runner (it names the stuck tests and exits instead of sitting until the CI step
is cancelled) and `--shard K/N`, which CI uses to run half a lane per job.
"""

from __future__ import annotations

import faulthandler
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import slife.helpers.timeouts as _T
from slife.libs.agent import tokens
from slife.libs.host import secrets
from slife.libs.host.paths import MACHINE_ENV_VAR

#: Every module that dials one of *our* servers, and the names it does it
#: through.  Named as strings because importing the plugin stack — `fastmcp`,
#: the loop, the model clients — is not something a conftest should make every
#: worker do at collection time; the fixture resolves them on first use.
#:
#: The list is the whole guard, so it is worth saying what each dial reaches:
#:
#:   * `handover` — the window, and one road only: a delivery that finds no
#:     window is a hard failure.  A subagent's road is not this module's — it is
#:     the a2a plugin's own, and it is the second entry added below.
#:   * `launcher` — two dials, and both reach a home: the readiness probe
#:     `ensure` waits on, and `open_catalogue`'s ask that makes a home's
#:     `agents/tools.db` exist.  The second writes a file, but the file it makes
#:     is *a home's*, so a test that reached a live hub would build a live
#:     directory's catalogue out of a `tmp_path` config — and would leave a real
#:     `tools.db` behind for the next run to find.  `test_a_run_over_the_real_stack`
#:     asks for this one back (`real_dialer`): the servers its launcher probes
#:     are its own, started on ports it picked.
#:   * `agent.runtime` — the hub, the context store and the model for a run,
#:     for the agent server and the agent-task server alike.  A forgotten
#:     `backend=` or client is a live, paid call.
#:   * `schedule_server` — the agent-task plugin it dispatches a run to.
#:   * `agent.core` / `agent.membership` — the cabinet and the subagent
#:     network, the peers a run of the agent's own reaches directly; the leak
#:     that would *write* to a developer's real conversation goes through the
#:     runtime.
#:   * `context_server` — the model its decision needs to choose a context.
#:   * `llm.client` — `open_backend`, which is how anything above reaches a
#:     model server at all.
#:   * `embedder` — the embeddings endpoint, the other paid address.
#:
#: `slife.tui.client` is deliberately **not** here: that one is how a test
#: reaches a server it started itself on an ephemeral port (`test_a2a`,
#: `test_tui_control`), and refusing it would take away the only way to exercise
#: a stream end to end.
_DIALERS: dict[str, tuple[str, ...]] = {
    "slife.libs.harness.handover": ("open_server",),
    "slife.libs.host.launcher": ("open_server",),
    "slife.libs.agent.runtime": ("open_server", "open_backend"),
    "slife.plugins.schedule.server": ("open_server",),
    "slife.plugins.agent.server": ("open_server",),
    "slife.plugins.agent.core": ("open_server",),
    "slife.plugins.agent.membership": ("open_server",),
    "slife.plugins.context.server": ("open_server",),
    "slife.plugins.wechat.server": ("open_server",),
    "slife.clients.model": ("open_server",),
    "slife.clients.embedder": ("open_server",),
    # The a2a plugin, which dials for one thing only: a subagent's run.  A
    # subagent has no window, so a message to it is run on the agent server
    # (`slife.plugins.a2a.server.message_subagent`) — a live, paid model call
    # from a test that forgot `agent_client=`, which is exactly the leak this
    # list exists to make loud.
    "slife.plugins.a2a.server": ("open_server",),
}


@pytest.fixture(autouse=True)
def no_live_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put this machine's running slife out of every test's reach.

    **A config's addresses are the machine's, and a test's are nobody's.**  The
    data-directory guard above stops a test from stopping real daemons; this one
    stops it from *talking* to them, which is worse because it cannot be told
    apart from success.  A plugin takes its peers as arguments —
    `window_client`, `hub_client`, `context_client`,
    `backend`, `tasks_client` — and `None` means "the real address in the
    config", which in a test is the developer's stack listening on the standard
    ports.  So a test that forgot one does not fail: it types into a live
    conversation, or hands a live conversation a trigger for a task whose ledger
    is in a `tmp_path` the live process has never heard of.

    That is not hypothetical.  It is what a full run of this suite did to a
    running `jack`: a `daily` schedule set in `test_schedule.py` came due against
    the real clock and was handed to the real window, which ran a run asking
    about a task its own ledger has never held — and every `test_agent_task.py`
    answer whose test passed no `window=` arrived in the same conversation, one
    per test, each one naming a task in a registry only the test process has.
    The model on the other end spent a run on each, correctly reporting that
    none of it was its own.

    **`open_server` is the seam because every one of those dials goes through
    it**, and patching it in the *dialling module* is what this codebase already
    does when a test wants to say what a peer answered (`test_wechat`,
    `test_runtime`, `test_server`).  A test that wants a real one still gets it by
    patching the name itself — its `monkeypatch` is this same object and undoes
    first — and a test that merely *left a peer out* now fails with the sentence
    that names what to pass instead, which is the whole point: the leak is loud
    rather than silent.
    """

    def refuse(url: str, *args: Any, **kwargs: Any) -> Any:
        """Stand in for the connection, and say which peer was left out.

        The arguments are only read to name it — every dialler passes a
        different pair (`name=` for a plugin, `server_name=` and a model for a
        backend) — because the sentence is a diagnosis, and "hand over the
        window" is worth more than "hand over the peer".
        """
        left_out = ", ".join(
            str(part)
            for part in (kwargs.get("name"), kwargs.get("server_name"), *args)
            if part
        )
        raise RuntimeError(
            f"a test tried to open a real connection to {url}"
            + (f" ({left_out})" if left_out else "")
            + ". This machine's slife may be running, and a test that reaches it "
            "types into a live conversation. Hand the plugin the peer instead: "
            "`window_client=`, `hub_client=`, `context_client=`, "
            "`backend=`, `tasks_client=`, `agent_client=`, `mesh_client=` — or patch "
            "this name in "
            "the module under "
            "test if the connection is the thing being tested."
        )

    for name, attributes in _DIALERS.items():
        module = importlib.import_module(name)
        for attribute in attributes:
            if hasattr(module, attribute):
                monkeypatch.setattr(module, attribute, refuse)


@pytest.fixture
def real_dialer(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Put a real `open_server` back in one module, and say so at the call site.

    **The escape `no_live_stack` promises, made askable.**  Two tests are *about*
    the dial rather than tripped up by it — one probes a port nothing is
    listening on to assert the sentence `open_server` writes for that, and one
    proves a dispatch that cannot reach its peer still closes the run — and both
    would pass with the refusal in place while testing nothing they claim to.
    Handing them the real function is the same move `real_tokenizer` makes for
    the vocabulary, and it is deliberately a *fixture* rather than each test
    patching the name itself: reaching for the original means importing where the
    original lives, and a test that has to know that is a test that has stopped
    being about its own subject.
    """

    def restore(module: str) -> None:
        real = importlib.import_module("slife.libs.plugin.protocol").open_server
        monkeypatch.setattr(importlib.import_module(module), "open_server", real)

    return restore


#: The real resolver, captured before anything patches it.  `monkeypatch`
#: replaces the module *attribute*, so holding the function object is what lets
#: `real_tokenizer` put it back.
_REAL_RESOLVER = tokens._openai_encoding


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every test at its own data directory — **and its own runtime**.

    Two roots, because they are two kinds of fact (`slife.libs.host.paths`): the
    data directory is the home a test works in, and the runtime directory is
    where the *machine's* daemons record themselves.  The second one defaults to
    `~/.slife/runtime`, which on a developer's machine is a directory their own
    running stack is using — so a suite that did not redirect it would write
    records, claims and locks into the real one, and a test that passed here
    would be one that fails on a machine with nothing running.

    **And the home is given the files it requires** — its `slife.yaml`, without
    which a home is refused at load (`load`, SDD §4.1), and its `AGENTS.md`,
    without which it is refused when the first system prompt is rendered.  A
    test that is about either refusal removes the file; every other test reads
    a home the same way a running slife does.
    """
    data = tmp_path / "data"
    monkeypatch.setenv("SLIFE_DATA_DIR", str(data))
    monkeypatch.setenv("SLIFE_RUNTIME_DIR", str(tmp_path / "runtime"))
    # The machine config is one file per machine, and the developer's is not
    # this test's: point every test at its own, whether or not it writes one.
    monkeypatch.setenv(MACHINE_ENV_VAR, str(tmp_path / "machine.yaml"))
    # `providers:` is the one section a file cannot leave out, so the shared
    # `A_HOME_CONFIG` supplies it and nothing else; every other section keeps
    # the built-in default the suite has always run on.
    from tests.fakes import home_config

    data.mkdir(parents=True, exist_ok=True)
    home_config(data)
    # The platform rule shifts ports on WSL in mirrored mode; a test asserts the
    # config it names, not the networking mode of the machine it runs on.
    import slife.libs.host.config as config_module

    monkeypatch.setattr(config_module, "_wsl_mirrored", lambda: False)
    return data


@pytest.fixture(autouse=True)
def clean_registered_secrets():
    """**The masking registry is per process, and the suite is one process.**

    A test that resolves a credential registers it for masking; without this the
    next test's log or tool output could be masked by a value it never saw.  The
    registry is emptied around every test, so each one starts from the same
    state a fresh server process would.
    """
    secrets.reset()
    yield
    secrets.reset()


#: The deterministic stand-in the suite uses for the vocabulary: the old script
#: measure, kept here rather than in production.  Its numbers are what every
#: other test was written against, so pinning it keeps those tests about their
#: own subject; a test that is about the tokenizer asks for `real_tokenizer`.
_FAKE_NON_ASCII = re.compile("[^\x00-\x7f]")


def _fake_measure(text: str) -> int:
    _ascii_only, non_ascii = _FAKE_NON_ASCII.subn("", text)
    return non_ascii + (len(text) - non_ascii + 3) // 4


class _FakeEncoding:
    """What `_openai_encoding` answers in the suite: a cheap deterministic BPE."""

    def encode_ordinary(self, text: str) -> list[int]:
        return [0] * _fake_measure(text)


@pytest.fixture(autouse=True)
def no_tokenizer_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off the real vocabulary: no parse per worker.

    `slife.libs.agent.tokens` sizes a conversation with `tiktoken`'s `o200k_base`
    when it can read the bundled vocabulary, and reading it is a few megabytes
    parsed per *process* — under `-n auto`, once per worker, for a question most
    tests never ask.  The resolver is pinned to a deterministic fake with the
    old script measure's numbers, so every test that sizes a run stays on the
    numbers it was written against.  `tests/libs/agent/test_tokens.py` puts the
    real one back by asking for the `real_tokenizer` fixture, and the bundle is
    part of the package, so that fixture does not reach the network either.
    """
    monkeypatch.setattr(tokens, "_openai_encoding", lambda: _FakeEncoding())


@pytest.fixture(autouse=True)
def english_window() -> None:
    """Pin the window's language to English, whatever locale this machine is in.

    `slife.libs.harness.i18n` resolves the language from the OS at import, and a
    contributor's Chinese Windows answers `zh` — which would flip every string
    the TUI draws and turn the suite's English assertions (`"Arguments"`,
    `"restored 3 messages"`, `"running"`, `"Switched to "` …) red for a reason that
    has nothing to do with the change being tested.  Pinning here keeps those
    assertions about the code, and it is autouse because the tests it protects
    are the ones that never mention a language: a widget test asserting on a
    panel's words has no idea it is asserting on a translation.

    It is set *before* each test rather than restored after, so a test that
    switches language (`tests/tui/test_i18n.py`) cannot leak into the next one
    in either direction.
    """
    from slife.libs.harness.i18n import set_language

    set_language("en")


@pytest.fixture
def tokenizer_resolver():
    """The real vocabulary resolver, for a test that wants to drive the load itself.

    Handed out rather than patched back in place, because what such a test wants
    is usually to decide *how* the load goes — `tests/libs/agent/test_tokens.py`
    makes it raise,
    to check that a failure is paid for once rather than once per message.
    """
    return _REAL_RESOLVER


@pytest.fixture
def real_tokenizer(monkeypatch: pytest.MonkeyPatch, tokenizer_resolver) -> None:
    """Undo `no_tokenizer_download`, for the tests that are *about* the tokenizer.

    The vocabulary ships with the package, so this does not reach the network;
    a checkout whose bundle is missing skips with the packaging defect named
    rather than fetching to cover it.
    """
    bundled = tokens._BUNDLED_CACHE / tokens._CACHE_KEY
    if not bundled.is_file():
        pytest.skip(f"the bundled o200k_base vocabulary is missing: {bundled}")
    monkeypatch.setattr(tokens, "_openai_encoding", tokenizer_resolver)


# ── the controller's hang watchdog, and sharding ──────────────────────────
#
# pytest-xdist can wedge after most tests are done: the controller waits in
# `dsession.loop_once` for worker events, the workers sit parked in
# `TestQueue.get`, and nothing is running — so the per-test faulthandler timer
# never fires (pytest-dev/pytest-xdist#1313).  A CI job sees that as "stuck at
# 97%" until someone cancels it, and the log names nothing.
#
# A daemon thread in the controller watches for the silence.  Every test start
# and finish writes that worker's current nodeid to a status file under a
# per-run directory, so the watchdog can name what each worker was doing even
# when its events never arrive.  At the report bound it prints the stall once,
# so a CI log says what is stuck while the run is still going; at the abort
# bound it prints the controller's stacks, kills the workers and exits non-zero,
# so a wedged run fails in minutes with a diagnosis instead of sitting until
# the job timeout.
#
# `--shard K/N` is the other half of keeping CI quick: the workflow runs each
# shard as its own parallel job, which halves the wall time of the slow
# Windows lane.  Sharding is round-robin over the collected items, so a file of
# slow tests is spread across shards instead of landing whole in one.

_STATUS_DIR_ENV = "SLIFE_PYTEST_WATCHDOG_DIR"

#: Seconds of no test activity before the controller prints a stall report.
#: The slowest legitimate test on a loaded Windows runner has been seen at
#: ~44 s; a genuine hang is silent for minutes.  The e2e lane derives its own,
#: larger bound from the launcher's readiness budget.
STALL_REPORT_SECONDS = 120.0  # timeouts: the watchdog's patience, not a budget
#: Seconds of no test activity before the controller aborts.  The per-test
#: faulthandler timeout is 180 s, so a silence past that is one xdist did not
#: recover from (a worker faulthandler killed should have reported a crash).
STALL_ABORT_SECONDS = 240.0  # timeouts: the watchdog's patience, not a budget


class _Watchdog:
    """One process's view of the run: who writes status, who watches silence."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Start clean — a process running pytest twice gets a fresh run."""
        self.config: pytest.Config | None = None
        #: The xdist worker id ("gw0") in a worker, "main" in a serial run,
        #: and `None` in the xdist controller (which runs no tests itself).
        self.worker: str | None = None
        self.owns_dir = False
        self.status_dir: Path | None = None
        self.report_after = STALL_REPORT_SECONDS
        self.abort_after = STALL_ABORT_SECONDS
        self.last_activity = time.monotonic()
        self.finished = 0
        self.warned = False
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        #: The console's stderr, captured before pytest's capture redirects it,
        #: so a report is visible whichever capture mode this run uses.
        self.err_fd: int | None = None
        self.own_fd = False

    def touch(self) -> None:
        self.last_activity = time.monotonic()
        self.warned = False


_WATCHDOG = _Watchdog()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("slife").addoption(
        "--shard",
        action="store",
        default=None,
        metavar="K/N",
        help="run only shard K (0-based) of N, round-robin over the collected items",
    )


def _selects_e2e(expression: str) -> bool:
    """Whether a `-m` expression runs e2e-marked items."""
    from _pytest.mark.expression import Expression

    try:
        return Expression.compile(expression).evaluate(lambda mark: mark == "e2e")
    except Exception:  # noqa: BLE001 — pytest refuses a malformed expression itself
        return False


def _stall_bounds(config: pytest.Config) -> tuple[float, float]:
    """(report after, abort after) seconds of silence the controller tolerates."""
    expression = config.getoption("markexpr", default="") or ""
    if expression and _selects_e2e(expression):
        # `tests/e2e/conftest.py` re-arms the per-test timer to the launcher's
        # readiness budget plus its own margin; the controller's patience sits
        # above that so a slow but honest stack start is never called a hang.
        budget = _T.timeouts.ready.plugin_start + 120.0
        return budget + 30.0, budget + 180.0
    timeout = float(config.getini("faulthandler_timeout") or 0)
    abort = (
        max(STALL_ABORT_SECONDS, timeout + 60.0) if timeout > 0 else STALL_ABORT_SECONDS
    )
    return max(STALL_REPORT_SECONDS, abort / 2.0), abort


def pytest_configure(config: pytest.Config) -> None:
    watchdog = _WATCHDOG
    watchdog.reset()
    watchdog.config = config
    watchdog.report_after, watchdog.abort_after = _stall_bounds(config)
    if hasattr(config, "workerinput"):
        watchdog.worker = str(config.workerinput.get("workerid", "worker"))
        raw = os.environ.get(_STATUS_DIR_ENV)
        watchdog.status_dir = Path(raw) if raw else None
    else:
        # The controller (or a serial run) owns one fresh directory, and the
        # env var hands it to the workers xdist is about to spawn.
        watchdog.owns_dir = True
        watchdog.status_dir = Path(tempfile.mkdtemp(prefix="slife-pytest-"))
        os.environ[_STATUS_DIR_ENV] = str(watchdog.status_dir)


def pytest_sessionstart(session: pytest.Session) -> None:
    watchdog = _WATCHDOG
    watchdog.last_activity = time.monotonic()
    if watchdog.worker is not None or watchdog.config is None:
        return  # an xdist worker: the controller watches
    from _pytest.faulthandler import (
        fault_handler_stderr_fd_key,
        get_stderr_fileno,
    )

    fd = watchdog.config.stash.get(fault_handler_stderr_fd_key, None)
    if fd is None:
        try:
            fd = os.dup(get_stderr_fileno())
            watchdog.own_fd = True
        except Exception:  # noqa: BLE001 — no fd: fall back to sys.stderr
            fd = None
    watchdog.err_fd = fd
    if watchdog.config.pluginmanager.getplugin("dsession") is None:
        # A serial run executes tests in this process; it writes the status too.
        watchdog.worker = "main"
    watchdog.thread = threading.Thread(
        target=_watch, args=(watchdog,), name="pytest-hang-watchdog", daemon=True
    )
    watchdog.thread.start()


def _write_status(nodeid: str | None, started: float | None = None) -> None:
    """Publish the test this process is in, for the controller's watchdog."""
    watchdog = _WATCHDOG
    if watchdog.worker is None or watchdog.status_dir is None:
        return
    payload: dict[str, Any] = {
        "worker": watchdog.worker,
        "pid": os.getpid(),
        "nodeid": nodeid,
    }
    if started is not None:
        payload["started"] = started
    try:
        (watchdog.status_dir / f"{watchdog.worker}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
    except OSError:
        return  # a diagnostic, never a reason to fail a test


def _read_status(watchdog: _Watchdog) -> list[tuple[str, int, str, float]]:
    """(worker, pid, nodeid, seconds in that test) for every active worker."""
    if watchdog.status_dir is None:
        return []
    now = time.time()
    entries: list[tuple[str, int, str, float]] = []
    try:
        paths = list(watchdog.status_dir.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        nodeid = payload.get("nodeid")
        started = payload.get("started")
        if not nodeid or not isinstance(started, (int, float)):
            continue
        entries.append(
            (
                str(payload.get("worker", path.stem)),
                int(payload.get("pid", 0)),
                str(nodeid),
                max(0.0, now - float(started)),
            )
        )
    entries.sort(key=lambda entry: entry[3], reverse=True)
    return entries


def _report_stall(watchdog: _Watchdog, silence: float, *, aborting: bool) -> None:
    state = "ABORTING" if aborting else "STALLED"
    lines = [
        "",
        f"[watchdog] {state}: no test activity for {silence:.0f}s "
        f"({watchdog.finished} tests finished)",
    ]
    entries = _read_status(watchdog)
    if entries:
        lines.append("  workers' current tests (elapsed):")
        for worker, pid, nodeid, elapsed in entries:
            lines.append(f"    {worker} pid={pid} {elapsed:6.0f}s  {nodeid}")
    else:
        lines.append(
            "  no worker has started a test — collection or worker start-up is stuck"
        )
    if aborting:
        if watchdog.worker == "main":
            lines.append("  No test is making progress; see the stacks above.")
        else:
            lines.append(
                "  The controller is waiting for worker events that are not "
                "coming (pytest-xdist#1313).  Re-run a named test alone to "
                "see it."
            )
    _write_console(watchdog, "\n".join(lines) + "\n")


def _write_console(watchdog: _Watchdog, text: str) -> None:
    """Write to the real console, not whichever capture object is current."""
    if watchdog.err_fd is not None:
        try:
            os.write(watchdog.err_fd, text.encode("utf-8", "replace"))
            return
        except OSError:
            pass
    sys.stderr.write(text)
    sys.stderr.flush()


def _kill_workers(config: pytest.Config | None) -> None:
    """Kill the xdist workers before exiting; a wedged pipe cannot shut them."""
    if config is None:
        return
    dsession = config.pluginmanager.getplugin("dsession")
    for node in list(getattr(dsession, "_active_nodes", ()) or ()):
        gateway = getattr(node, "gateway", None)
        popen = getattr(getattr(gateway, "_io", None), "popen", None)
        if popen is None:
            continue
        try:
            popen.kill()
        except OSError:
            pass


def _watch(watchdog: _Watchdog) -> None:
    while not watchdog.stop.wait(1.0):
        silence = time.monotonic() - watchdog.last_activity
        if silence < watchdog.report_after:
            continue
        if not watchdog.warned:
            watchdog.warned = True
            _report_stall(watchdog, silence, aborting=False)
        if silence >= watchdog.abort_after:
            _dump_stacks(watchdog)
            _report_stall(watchdog, silence, aborting=True)
            _kill_workers(watchdog.config)
            os._exit(2)


def _dump_stacks(watchdog: _Watchdog) -> None:
    """Every thread of the controller, to the real console if it can take it."""
    if watchdog.err_fd is not None:
        try:
            faulthandler.dump_traceback(file=watchdog.err_fd, all_threads=True)
            return
        except (OSError, ValueError):
            pass
    target = sys.__stderr__ or sys.stderr
    faulthandler.dump_traceback(file=target.fileno(), all_threads=True)


def pytest_runtest_logstart(nodeid: str, location: Any) -> None:
    _WATCHDOG.touch()
    _write_status(nodeid, time.time())


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    _WATCHDOG.touch()
    _WATCHDOG.finished += 1
    _write_status(None)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _WATCHDOG.touch()


def pytest_collection_finish(session: pytest.Session) -> None:
    _WATCHDOG.touch()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    watchdog = _WATCHDOG
    watchdog.stop.set()
    if watchdog.thread is not None:
        watchdog.thread.join(timeout=2.0)
    if watchdog.own_fd and watchdog.err_fd is not None:
        try:
            os.close(watchdog.err_fd)
        except OSError:
            pass
        watchdog.err_fd = None
    if watchdog.owns_dir and watchdog.status_dir is not None:
        shutil.rmtree(watchdog.status_dir, ignore_errors=True)
        watchdog.status_dir = None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """`--shard K/N`: keep every Nth item, starting at K."""
    option = config.getoption("shard", default=None)
    if not option:
        return
    try:
        index_text, count_text = str(option).split("/", 1)
        index, count = int(index_text), int(count_text)
    except ValueError as exc:
        raise pytest.UsageError(f"--shard expects K/N, got {option!r}") from exc
    if count < 1 or not 0 <= index < count:
        raise pytest.UsageError(
            f"--shard K/N needs N >= 1 and 0 <= K < N, got {option!r}"
        )
    selected = [
        item for position, item in enumerate(items) if position % count == index
    ]
    deselected = [
        item for position, item in enumerate(items) if position % count != index
    ]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
