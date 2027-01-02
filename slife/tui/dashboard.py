"""The dashboard panel: one strip above the plan for everything the window configures or shows.

`Ctrl+D` shows this panel between the transcript and the plan strip, the way a
surface panel waits there: capped at half the window and scrollable inside, so
the conversation above it and the prompt below it stay readable.  `Esc` (or
`Ctrl+D` again) while the panel has the keys closes it; moving focus elsewhere
— clicking into the prompt or transcript, or `Tab` — leaves it open as a view
and returns the keys to the prompt, and clicking the panel gives it the keys
back.  Every section is a read-through to the server that owns the fact —
nothing here is a second copy of the tool catalogue, the schedule ledger or
the mesh roster.

**Sections are columns of one page, not tabs with state.**  The panel draws
Rich `Text` in a `VerticalScroll` (the same vocabulary as the transcript, the
watch screen and the status bar), so descriptions and errors wrap and the
palette stays the one palette.  The tab bar is docked above the scrolling
body so it stays visible and clickable on long lists.  The border carries the
header and the dynamic key hint; `←/→` or a click on a section's tab moves
between sections, `↑/↓` move the row cursor (or scroll a read-only section),
a click on a row moves the cursor to it, `Enter` runs the selected row's
primary action, `x` its secondary action when one exists, and `r` re-reads
every section.  Every listed row carries its 1-based number, right-aligned
within its list (the schedule numbers its tasks and recent runs separately,
and the read-only peers are numbered too).

**Reads are independent and never fatal.**  One unreachable server is one red
line in its section; the other sections still draw.  A read is repeated on `r`
and after any successful action; nothing polls on a clock.

**A question always wins.**  The window closes this panel before mounting an
approval, a signature or a blocking surface, because the panel is an overview
and the question belongs in front — in the transcript or in the surface strip.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Static
from textual.worker import Worker

from slife.clients.toolclient import ServerCounts, ToolCounts
from slife.libs.agent.context import context_usage
from slife.libs.harness.i18n import t
from slife.libs.plugin.vocabulary import RUNNING as TASK_RUNNING
from slife.tui.theme import GLYPHS, PALETTE
from slife.tui.widgets import (
    HistoryInput,
    ModelChoice,
    content_text,
    model_meta,
)

#: The sections, in the order `←/→` walks them.
SECTIONS: tuple[str, ...] = (
    "overview",
    "models",
    "mcp",
    "rest",
    "tools",
    "subagents",
    "tasks",
    "async",
    "schedule",
    "peers",
)


@dataclass(frozen=True)
class OverviewData:
    """What the overview section shows: the window's own current state."""

    agent: str
    model: str
    mode: str
    connection: str
    connected: bool
    connecting: bool
    context_tokens: int
    context_window: int
    tools: ToolCounts | None = None
    servers: ServerCounts | None = None


@dataclass(frozen=True)
class ModelsData:
    """The model list read for the Models section; `error` when it failed."""

    choices: list[ModelChoice] = field(default_factory=list)
    error: str = ""


@dataclass(frozen=True)
class HubData:
    """The hub's server rows (every kind) and the catalogue's health line."""

    catalogue: str = ""
    servers: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


@dataclass(frozen=True)
class CatalogueData:
    """The whole tool catalogue: loaded state, category, source, description."""

    tools: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    error: str = ""


@dataclass(frozen=True)
class ListData:
    """One section's rows, or why they are missing, or that its source is off."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    configured: bool = True


@dataclass(frozen=True)
class ScheduleData:
    """The schedule ledger: the tasks and the most recent runs."""

    tasks: list[dict[str, Any]] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    tasks_error: str = ""
    runs_error: str = ""
    configured: bool = True


@dataclass(frozen=True)
class PeersData:
    """The A2A mesh roster; `configured=False` when not on the mesh at all."""

    roster: dict[str, Any] | None = None
    error: str = ""
    configured: bool = True


@dataclass(frozen=True)
class _Row:
    """One selectable row of the active section.

    `primary` and `secondary` are action ids the screen dispatches on; the
    labels beside them are what the footer prints for the row under the cursor.
    `data` is whatever that row's action needs — a `ModelChoice`, a server row,
    a tool row, a task, a run.
    """

    kind: str
    data: Any = None
    primary: str = ""
    primary_label: str = ""
    secondary: str = ""
    secondary_label: str = ""


class DashboardSource(Protocol):
    """What the dashboard needs from the window.

    A narrow protocol rather than the app's internals: the screen owns display,
    navigation and confirmation; the window owns the connections, the reads and
    the actions, and writes the model-switch note to its transcript.
    """

    @property
    def agent_name(self) -> str: ...

    def overview(self) -> OverviewData: ...

    async def read_models(self) -> ModelsData: ...

    async def read_hub(self, *, fresh: bool = False) -> HubData: ...

    async def read_catalogue(self) -> CatalogueData: ...

    async def read_subagents(self) -> ListData: ...

    async def read_tasks(self) -> ListData: ...

    async def read_async_tasks(self) -> ListData: ...

    async def read_schedule(self) -> ScheduleData: ...

    async def read_peers(self) -> PeersData: ...

    async def switch_model(self, choice: ModelChoice) -> str: ...

    async def set_server_enabled(
        self, kind: str, name: str, enabled: bool
    ) -> dict[str, Any]: ...

    async def set_tool_loaded(self, name: str, loaded: bool) -> dict[str, Any]: ...

    async def cancel_task(self, name: str) -> dict[str, Any]: ...

    async def cancel_async_task(self, task_id: str) -> dict[str, Any]: ...

    async def schedule_run_now(self, name: str, due_at: str = "") -> dict[str, Any]: ...

    async def schedule_skip(self, name: str, due_at: str) -> dict[str, Any]: ...

    def open_watch(self, kind: str, name: str) -> None: ...

    def toggle_display_mode(self) -> None: ...


# ── rendering helpers ─────────────────────────────────────────────────────────


def _append_line(body: Text, line: Text) -> int:
    """Append one line to *body* and answer its 0-based line index."""
    if body.plain:
        body.append("\n")
    index = body.plain.count("\n")
    body.append_text(line)
    return index


def _pad(text: str, width: int) -> str:
    """*text* padded to *width* terminal cells, not code points.

    CJK characters occupy two cells; `str.ljust` would leave every Chinese
    label short of the column English ones line up in.
    """
    return text + " " * max(0, width - cell_len(text))


def _heading(body: Text, title: str) -> None:
    _append_line(body, Text(title, style=f"bold {PALETTE['text']}"))


def _subheading(body: Text, title: str) -> None:
    _append_line(body, Text(title, style=f"bold {PALETTE['muted']}"))


def _note_line(body: Text, text: str, *, style: str) -> None:
    _append_line(body, Text(text, style=style))


def _cursor_prefix(selected: bool) -> str:
    return f"{GLYPHS['cursor']} " if selected else "  "


def _append_ordinal(line: Text, number: int, count: int, *, selected: bool) -> None:
    """Append the row's 1-based number, right-aligned across the section's rows."""
    width = len(str(max(1, count)))
    line.append(
        f"{number:>{width}}. ",
        PALETTE["amber"] if selected else PALETTE["dim"],
    )


#: How many cells a row's description preview may take before the ellipsis.
_DESCRIPTION_CELLS = 60


def _preview(text: str, width: int = _DESCRIPTION_CELLS) -> str:
    """A one-line preview of *text*, whitespace collapsed and clipped to *width*.

    MCP/REST descriptions and tool catalogue descriptions can be several
    paragraphs long; a row is a list item, not a document.  Collapsing all
    whitespace (newlines included) keeps the description on the row's own
    line, and a clipped preview ends in an ellipsis.
    """
    collapsed = " ".join(text.split())
    if cell_len(collapsed) <= width:
        return collapsed
    ellipsis = GLYPHS["ellipsis"]
    budget = max(0, width - cell_len(ellipsis))
    kept: list[str] = []
    used = 0
    for char in collapsed:
        char_width = cell_len(char)
        if used + char_width > budget:
            break
        kept.append(char)
        used += char_width
    return "".join(kept).rstrip() + ellipsis


def _state_mark(state: str) -> tuple[str, str]:
    """Glyph and colour for one hub server state."""
    if state == "ready":
        return GLYPHS["check"], PALETTE["green"]
    if state == "failed":
        return GLYPHS["failed"], PALETTE["red"]
    if state == "connecting":
        return GLYPHS["running"], PALETTE["amber"]
    return GLYPHS["todo"], PALETTE["dim"]


def _job_mark(status: str) -> tuple[str, str]:
    """Glyph and colour for an agent task's or an async call's status.

    The two tables share one status vocabulary (`running`, `finished`,
    `failed`, `cancelled`), so they share one formatter.
    """
    if status == TASK_RUNNING:
        return GLYPHS["running"], PALETTE["amber"]
    if status == "finished":
        return GLYPHS["check"], PALETTE["green"]
    if status == "failed":
        return GLYPHS["failed"], PALETTE["red"]
    return GLYPHS["interrupted"], PALETTE["dim"]


def _run_mark(status: str) -> tuple[str, str]:
    if status == "pending":
        return GLYPHS["running"], PALETTE["amber"]
    if status == "ran":
        return GLYPHS["check"], PALETTE["green"]
    if status == "failed":
        return GLYPHS["failed"], PALETTE["red"]
    if status == "missed":
        return GLYPHS["failed"], PALETTE["amber"]
    return GLYPHS["interrupted"], PALETTE["dim"]


def _peer_mark(status: str) -> tuple[str, str]:
    if status == "online":
        return GLYPHS["check"], PALETTE["green"]
    return GLYPHS["todo"], PALETTE["dim"]


def _load_notice(name: str, verdict: dict[str, Any]) -> tuple[str, bool]:
    """The notice for `tool_load`'s verdict: loaded, or the refusal's reason."""
    refused = verdict.get("refused")
    if isinstance(refused, list) and refused:
        first = refused[0]
        if isinstance(first, dict):
            return (
                t(
                    "dashboard_notice_tool_refused",
                    name=str(first.get("name") or name),
                    reason=str(first.get("reason") or ""),
                ),
                True,
            )
        return t("dashboard_notice_tool_refused", name=name, reason=str(first)), True
    notice = t("dashboard_notice_tool_loaded", name=name)
    evicted = verdict.get("unloaded")
    if isinstance(evicted, list) and evicted:
        notice += " " + t(
            "dashboard_notice_tool_evicted",
            names=", ".join(str(one) for one in evicted),
        )
    return notice, False


def _tools_loaded_first(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Loaded tools first, then unloaded; each group keeps the server's order."""
    return sorted(tools, key=lambda one: not bool(one.get("loaded")))


def _unload_notice(name: str, verdict: dict[str, Any]) -> tuple[str, bool]:
    """The notice for `tool_unload`'s five-list verdict."""
    if name in (verdict.get("unloaded") or []):
        return t("dashboard_notice_tool_unloaded", name=name), False
    if name in (verdict.get("refused") or []):
        return t("dashboard_notice_tool_unload_refused", name=name), True
    if name in (verdict.get("no_load_state") or []):
        return t("dashboard_notice_tool_no_load_state", name=name), True
    if name in (verdict.get("unknown") or []):
        return t("dashboard_notice_tool_unknown", name=name), True
    if name in (verdict.get("not_loaded") or []):
        return t("dashboard_notice_tool_not_loaded", name=name), False
    return t("dashboard_notice_tool_unloaded", name=name), False


class DashboardPanel(VerticalScroll):
    """The `Ctrl+D` overview: a half-window strip above the plan.

    **A panel, not a pushed screen.**  It lives in the window's own screen
    between the surface strip and the plan strip, hidden until `Ctrl+D` shows
    it; the transcript above stays readable and the prompt below stays one key
    away.  The tab bar is a docked first row, so it stays visible and
    clickable while the section body scrolls under it.  The panel is
    focusable, so its own bindings receive the keys while it has focus;
    moving focus elsewhere (a click on the prompt or transcript, or `Tab`)
    leaves it open as a view, and clicking the panel gives it the keys back.
    """

    can_focus = True

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("left", "previous_section", "Previous section", show=False),
        Binding("right", "next_section", "Next section", show=False),
        Binding("up", "cursor_up", "Up", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("pageup", "page_up", "Page up", show=False),
        Binding("pagedown", "page_down", "Page down", show=False),
        Binding("home", "first", "First", show=False),
        Binding("end", "last", "Last", show=False),
        Binding("enter", "activate", "Select", show=False),
        Binding("x", "secondary", "Secondary", show=False),
        Binding("r", "reload", "Refresh", show=False),
        Binding("y", "confirm_yes", "Yes", show=False),
        Binding("n", "confirm_no", "No", show=False),
    ]

    def __init__(self, source: DashboardSource) -> None:
        super().__init__()
        self._source = source
        self._agent = source.agent_name
        self._section = "overview"
        #: Whether the panel is showing.  Not `display` alone: a hidden widget
        #: is still mounted while the app runs, and the reads check this flag.
        self._open = False
        #: One cursor per section, clamped on every render.
        self._cursors: dict[str, int] = {}
        #: `None` is "not read yet"; a dataclass is the last answer.
        self._models: ModelsData | None = None
        self._hub: HubData | None = None
        self._catalogue: CatalogueData | None = None
        self._subagents: ListData | None = None
        self._tasks: ListData | None = None
        self._async: ListData | None = None
        self._schedule: ScheduleData | None = None
        self._peers: PeersData | None = None
        #: The selectable rows of the section on screen, built by the render.
        self._rows: list[_Row] = []
        self._row_lines: list[int] = []
        #: The section body as drawn, for mapping rows to their wrapped lines.
        self._text: Text | None = None
        #: `(start_cell, end_cell, section)` of each tab in the docked bar.
        self._tab_spans: list[tuple[int, int, str]] = []
        #: The tool a load/unload just touched; the next catalogue draw puts
        #: the cursor on it after the loaded-first reorder.
        self._tool_focus = ""
        #: `(text, is_error)` of the last action's result, shown in the section.
        self._notice: tuple[str, bool] | None = None
        #: `(prompt, action)` while a confirmation is waiting for `y`/`n`.
        self._confirm: (
            tuple[str, Callable[[], Awaitable[tuple[str, bool] | None]]] | None
        ) = None
        self._hub_fresh = False
        self._loading = False
        self._reload_pending = False
        self._busy = False
        self._load_worker: Worker[None] | None = None
        self._action_worker: Worker[None] | None = None
        #: Bumped when a load or action starts and when the panel closes: a
        #: worker that wakes after the fact must not overwrite a newer one's
        #: state or flags.
        self._load_generation = 0
        self._action_generation = 0
        self.display = False

    # --- showing and hiding --------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(Text(""), id="dashboard-tabs")
        yield Static(Text(""), id="dashboard-content")

    def on_unmount(self) -> None:
        for worker in (self._load_worker, self._action_worker):
            if worker is not None:
                worker.cancel()

    @property
    def is_open(self) -> bool:
        """Whether the panel is showing."""
        return self._open

    @property
    def section(self) -> str:
        """The section on screen, for tests and the window's own hooks."""
        return self._section

    def open(self) -> None:
        """Show the panel above the plan, reset to the overview and read."""
        if self._open:
            return
        self._section = "overview"
        self._cursors.clear()
        self._notice = None
        self._confirm = None
        self._tool_focus = ""
        self._hub_fresh = False
        self._models = None
        self._hub = None
        self._catalogue = None
        self._subagents = None
        self._tasks = None
        self._async = None
        self._schedule = None
        self._peers = None
        self._open = True
        self.display = True
        self.scroll_to(y=0, animate=False)
        self._draw()
        self.focus()
        self._start_load()

    def close(self) -> None:
        """Hide the panel and drop any read or action still in flight."""
        if not self._open:
            return
        self._open = False
        self._confirm = None
        self._tool_focus = ""
        self.display = False
        self._load_generation += 1
        self._action_generation += 1
        for worker in (self._load_worker, self._action_worker):
            if worker is not None:
                worker.cancel()
        self._load_worker = None
        self._action_worker = None
        self._loading = False
        self._busy = False
        self._reload_pending = False

    def on_click(self, event: events.Click) -> None:
        """A click gives the panel the keys; a tab or a row click selects it.

        The docked `#dashboard-tabs` row switches sections, using the cell
        spans recorded when it was drawn.  A click inside `#dashboard-content`
        moves the cursor to the row under the pointer, mapped through the
        body's wrapped visual lines.  Clicks on the border, the scrollbar or
        empty lines only take the keys.
        """
        if not self._open:
            return
        self.focus()
        if self._blocked():
            return
        tabs = self.query_one("#dashboard-tabs", Static)
        if tabs.region.contains(event.screen_x, event.screen_y):
            x = event.screen_x - tabs.region.x
            for start, end, section in self._tab_spans:
                if start <= x < end:
                    if section != self._section:
                        self._set_section(section)
                    return
            return
        static = self.query_one("#dashboard-content", Static)
        if static.region.contains(event.screen_x, event.screen_y):
            self._select_row_at(event.screen_y - static.region.y)

    def plain_text(self) -> str:
        """Everything the panel is showing, for tests."""
        tabs = content_text(self.query_one("#dashboard-tabs", Static).content)
        content = content_text(self.query_one("#dashboard-content", Static).content)
        parts = [
            str(self.border_title or ""),
            tabs,
            content,
            str(self.border_subtitle or ""),
        ]
        return "\n".join(part for part in parts if part)

    def reload(self) -> None:
        """Re-read every section — `r`, and a return from a watch screen."""
        if self._open:
            self._start_load()

    def overview_changed(self) -> None:
        """The window's display mode moved under an open panel."""
        if self._open and self._section == "overview":
            self._draw()

    # --- reading -------------------------------------------------------------

    def _start_load(self) -> None:
        if not self._open:
            return
        if self._loading:
            self._reload_pending = True
            return
        self._loading = True
        self._load_generation += 1
        generation = self._load_generation
        self._load_worker = self.run_worker(
            self._load(generation), group="dashboard-load", exit_on_error=False
        )

    async def _load(self, generation: int) -> None:
        """Read every section independently; each draws when its own read lands.

        **One slow or unreachable server must not hold the others hostage.**
        Awaiting all eight reads before drawing left every section on
        `loading…` until the slowest connection timed out; each read now
        assigns its own section and re-renders as soon as it answers.  A read
        that finishes after the panel closed or a newer load started is
        dropped by generation.
        """
        fresh = self._hub_fresh
        self._hub_fresh = False
        readers: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ("_models", self._source.read_models),
            ("_hub", lambda: self._source.read_hub(fresh=fresh)),
            ("_catalogue", self._source.read_catalogue),
            ("_subagents", self._source.read_subagents),
            ("_tasks", self._source.read_tasks),
            ("_async", self._source.read_async_tasks),
            ("_schedule", self._source.read_schedule),
            ("_peers", self._source.read_peers),
        ]

        async def read(attr: str, load: Callable[[], Awaitable[Any]]) -> None:
            try:
                result = await load()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a display failure is a line
                if self._open and generation == self._load_generation:
                    self._notice = (t("dashboard_load_failed", err=exc), True)
                    self._draw()
                return
            if not self._open or generation != self._load_generation:
                return
            setattr(self, attr, result)
            if attr == "_catalogue" and isinstance(result, CatalogueData):
                self._follow_tool(result)
            self._draw()

        try:
            await asyncio.gather(*(read(attr, load) for attr, load in readers))
        except asyncio.CancelledError:
            raise
        finally:
            if generation == self._load_generation:
                self._loading = False
        if self._open and generation == self._load_generation and self._reload_pending:
            self._reload_pending = False
            self._start_load()

    # --- keyboard ------------------------------------------------------------

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """`y`/`n` only answer a pending confirmation; otherwise they are inert."""
        if action in ("confirm_yes", "confirm_no") and self._confirm is None:
            return False
        return super().check_action(action, parameters)

    def _blocked(self) -> bool:
        return self._busy or self._confirm is not None

    def action_close(self) -> None:
        """Leave — or, with a confirmation waiting, cancel the confirmation.

        **An action in flight does not trap the panel.**  Closing cancels the
        local wait and drops the notice; the call already sent may still apply
        on its server, which the next read reflects.
        """
        if self._confirm is not None:
            self._confirm = None
            self._draw()
            return
        self.close()
        self.app.query_one(HistoryInput).focus()

    def action_previous_section(self) -> None:
        if self._blocked():
            return
        index = SECTIONS.index(self._section)
        if index > 0:
            self._set_section(SECTIONS[index - 1])

    def action_next_section(self) -> None:
        if self._blocked():
            return
        index = SECTIONS.index(self._section)
        if index < len(SECTIONS) - 1:
            self._set_section(SECTIONS[index + 1])

    def _set_section(self, section: str) -> None:
        self._section = section
        self._notice = None
        self._confirm = None
        self.scroll_to(y=0, animate=False)
        self._draw()

    def action_cursor_up(self) -> None:
        if self._blocked():
            return
        if not self._rows:
            self._scroll_by(-1)
            return
        cursor = self._cursor()
        if cursor > 0:
            self._cursors[self._section] = cursor - 1
            self._draw()

    def action_cursor_down(self) -> None:
        if self._blocked():
            return
        if not self._rows:
            self._scroll_by(1)
            return
        cursor = self._cursor()
        if cursor < len(self._rows) - 1:
            self._cursors[self._section] = cursor + 1
            self._draw()

    def action_page_up(self) -> None:
        if self._blocked():
            return
        self._scroll_by(-self._page_height())

    def action_page_down(self) -> None:
        if self._blocked():
            return
        self._scroll_by(self._page_height())

    def action_first(self) -> None:
        if self._blocked():
            return
        if self._rows:
            self._cursors[self._section] = 0
            self._draw()
        else:
            self.scroll_to(y=0, animate=False)

    def action_last(self) -> None:
        if self._blocked():
            return
        if self._rows:
            self._cursors[self._section] = len(self._rows) - 1
            self._draw()
        else:
            self.scroll_end(animate=False)

    def action_activate(self) -> None:
        self._fire(secondary=False)

    def action_secondary(self) -> None:
        self._fire(secondary=True)

    def action_reload(self) -> None:
        if self._blocked():
            return
        self._notice = None
        self._draw()
        self._start_load()

    def action_confirm_yes(self) -> None:
        if self._confirm is None or self._busy:
            return
        _prompt, run = self._confirm
        self._confirm = None
        self._start_action(run)

    def action_confirm_no(self) -> None:
        if self._confirm is None:
            return
        self._confirm = None
        self._draw()

    # --- scrolling -----------------------------------------------------------

    def _page_height(self) -> int:
        """How many body lines fit below the docked tab bar."""
        return max(1, self.content_size.height - 1)

    def _scroll_by(self, lines: int) -> None:
        self.scroll_to(y=max(0, int(self.scroll_y) + lines), animate=False)

    def _keep_cursor_visible(self) -> None:
        cursor = self._cursor()
        if 0 <= cursor < len(self._row_lines):
            self.call_after_refresh(self._scroll_row_into_view, self._row_lines[cursor])

    def _wrapped_heights(self, lines: list[str], width: int) -> list[int]:
        """How many visual lines each logical line occupies at *width*.

        The Static wraps its Rich `Text` with `Text.wrap` at the content
        width (`RichVisual.get_height`), so the same call gives the row's
        real position: a long tool description or server description wraps
        to two or more lines, and the scroll target is its visual span, not
        its logical line index.
        """
        console = self.app.console
        return [
            max(1, len(Text(line).wrap(console, width, tab_size=8))) for line in lines
        ]

    def _line_spans(self, width: int) -> tuple[list[int], list[int]] | None:
        """Visual start and height of every logical line of the body."""
        combined = self._text
        if combined is None:
            return None
        heights = self._wrapped_heights(combined.plain.split("\n"), width)
        starts: list[int] = []
        offset = 0
        for height in heights:
            starts.append(offset)
            offset += height
        return starts, heights

    def _body_width(self) -> int:
        return self.query_one("#dashboard-content", Static).content_size.width

    def _scroll_row_into_view(self, logical: int) -> None:
        """Scroll the body so the row's whole wrapped span is visible."""
        width = self._body_width()
        if width <= 0:
            if self.is_mounted:
                self.call_after_refresh(self._scroll_row_into_view, logical)
            return
        spans = self._line_spans(width)
        if spans is None:
            return
        starts, heights = spans
        if not 0 <= logical < len(starts):
            return
        visible = self._page_height()
        top = int(self.scroll_y)
        start = starts[logical]
        end = start + heights[logical]
        if start < top:
            self.scroll_to(y=start, animate=False)
        elif end > top + visible:
            self.scroll_to(y=end - visible, animate=False)

    def _follow_tool(self, data: CatalogueData) -> None:
        """Put the cursor on the tool a load/unload just moved.

        The catalogue is re-sorted with loaded tools first, so the toggled
        row can change index; following it by name keeps the cursor on it.
        """
        name = self._tool_focus
        self._tool_focus = ""
        if not name or data.error:
            return
        names = [str(one.get("name") or "") for one in _tools_loaded_first(data.tools)]
        if name in names:
            self._cursors["tools"] = names.index(name)

    def _select_row_at(self, visual_y: int) -> None:
        """Move the cursor to the row drawn at body visual line *visual_y*."""
        width = self._body_width()
        if width <= 0 or not self._rows:
            return
        spans = self._line_spans(width)
        if spans is None:
            return
        starts, heights = spans
        for index, logical in enumerate(self._row_lines):
            if not 0 <= logical < len(starts):
                continue
            start = starts[logical]
            if start <= visual_y < start + heights[logical]:
                if self._cursor() != index:
                    self._cursors[self._section] = index
                    self._draw()
                return

    def _cursor(self) -> int:
        return self._cursors.get(self._section, -1)

    def _current_row(self) -> _Row | None:
        cursor = self._cursor()
        if 0 <= cursor < len(self._rows):
            return self._rows[cursor]
        return None

    def _cursor_start(
        self,
        section: str,
        *,
        default: int,
        count: int,
        allow_none: bool = False,
    ) -> int:
        """The cursor this section opens on, clamped to `count` rows.

        A stored `-1` only ever comes from a default that had no row to pick
        (the Models section's active model missing from the list).  When a
        later read offers that model again the default applies; otherwise the
        missing model would leave the list without a cursor forever after.
        """
        if count <= 0:
            self._cursors[section] = -1
            return -1
        value = self._cursors.get(section, default)
        if value == -1 and 0 <= default < count:
            value = default
        if value >= count:
            value = count - 1
        if value < 0 and not allow_none:
            value = default if 0 <= default < count else 0
        if value < -1:
            value = -1
        self._cursors[section] = value
        return value

    # --- rendering -----------------------------------------------------------

    def _draw(self) -> None:
        if not self._open:
            return
        body = Text()
        rows: list[_Row] = []
        lines: list[int] = []
        renderer = getattr(self, f"_draw_{self._section}")
        renderer(body, rows, lines)
        if self._notice is not None and self._confirm is None:
            text, is_error = self._notice
            _note_line(
                body,
                text,
                style=f"bold {PALETTE['red']}" if is_error else PALETTE["green"],
            )
        self._rows = rows
        self._row_lines = list(lines)
        self._text = body
        self.border_title = t("dashboard_header", agent=self._agent)
        self.border_subtitle = self._footer_text()
        self.query_one("#dashboard-tabs", Static).update(self._tabs())
        self.query_one("#dashboard-content", Static).update(body)
        self._keep_cursor_visible()

    def _tabs(self) -> Text:
        bar = Text()
        spans: list[tuple[int, int, str]] = []
        x = 0
        for index, section in enumerate(SECTIONS):
            if index:
                bar.append("  ")
                x += 2
            active = section == self._section
            start = x
            marker = f"{GLYPHS['cursor']} " if active else "  "
            bar.append(marker, PALETTE["amber"])
            x += cell_len(marker)
            label = t(f"dashboard_tab_{section}")
            bar.append(
                label,
                f"bold {PALETTE['text']}" if active else PALETTE["muted"],
            )
            x += cell_len(label)
            spans.append((start, x, section))
        self._tab_spans = spans
        return bar

    def _footer_text(self) -> str:
        if self._confirm is not None:
            prompt, _run = self._confirm
            return t("dashboard_confirm_hint", prompt=prompt)
        parts = [t("dashboard_key_sections"), t("dashboard_key_rows")]
        row = self._current_row()
        if row is not None:
            if row.primary_label:
                parts.append(f"Enter {row.primary_label}")
            if row.secondary_label:
                parts.append(f"x {row.secondary_label}")
        parts.append(t("dashboard_key_refresh"))
        parts.append(t("dashboard_key_close"))
        return "  ".join(parts)

    # --- the sections --------------------------------------------------------

    def _overview_entries(self, data: OverviewData) -> list[tuple[str, str, str, str]]:
        mode_label = t(
            "status_mode_live" if data.mode == "live" else "status_mode_classic"
        )
        context = context_usage(data.context_tokens, data.context_window)[0] or "—"
        tools = "—"
        if data.tools is not None and data.tools.total:
            tools = t(
                "status_tools_loaded",
                loaded=data.tools.loaded,
                total=data.tools.total,
            )
        servers = "—"
        if data.servers is not None and data.servers.wanted:
            servers = t(
                "status_servers", ready=data.servers.ready, total=data.servers.wanted
            )
            if data.servers.failed:
                names = ", ".join(data.servers.failed_names) or str(data.servers.failed)
                servers += f" {GLYPHS['failed']}{names}"
        return [
            ("model", t("dashboard_row_model"), data.model or "—", "open_models"),
            ("mode", t("dashboard_row_mode"), mode_label, "toggle_mode"),
            ("agent", t("dashboard_row_agent"), data.agent or "—", ""),
            ("connection", t("dashboard_row_connection"), data.connection or "—", ""),
            ("context", t("dashboard_row_context"), context, ""),
            ("tools", t("dashboard_row_tools"), tools, ""),
            ("servers", t("dashboard_row_servers"), servers, ""),
        ]

    def _draw_overview(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._source.overview()
        entries = self._overview_entries(data)
        cursor = self._cursor_start("overview", default=0, count=len(entries))
        label_width = max((cell_len(entry[1]) for entry in entries), default=0) + 2
        for index, (kind, label, value, action) in enumerate(entries):
            selected = index == cursor
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(entries), selected=selected)
            line.append(
                _pad(label, label_width),
                PALETTE["text"] if selected else PALETTE["muted"],
            )
            colour = PALETTE["text"]
            if kind == "connection" and not data.connected:
                colour = PALETTE["amber"] if data.connecting else PALETTE["red"]
            line.append(value, f"bold {PALETTE['text']}" if selected else colour)
            label_for_action = ""
            if action == "open_models":
                label_for_action = t("dashboard_act_models")
            elif action == "toggle_mode":
                label_for_action = t("dashboard_act_toggle")
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="overview",
                    data=action,
                    primary=action,
                    primary_label=label_for_action,
                )
            )

    def _draw_models(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._models
        _heading(body, t("dashboard_title_models"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        choices = data.choices
        if not choices:
            _note_line(body, t("no_models"), style=PALETTE["dim"])
            return
        active = self._source.overview().model
        active_index = next(
            (i for i, one in enumerate(choices) if one.ref == active), -1
        )
        cursor = self._cursor_start(
            "models", default=active_index, count=len(choices), allow_none=True
        )
        if active_index < 0:
            _note_line(
                body,
                t("models_missing", name=active or t("models_in_use")),
                style=PALETTE["red"],
            )
        for index, choice in enumerate(choices):
            selected = index == cursor
            current = index == active_index
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(choices), selected=selected)
            line.append(
                f"{GLYPHS['current']} " if current else "  ",
                PALETTE["amber"] if current else PALETTE["dim"],
            )
            line.append(
                choice.ref,
                f"bold {PALETTE['text']}" if selected or current else PALETTE["text"],
            )
            if choice.label and choice.label != choice.ref:
                line.append(f"  {choice.label}", PALETTE["muted"])
            meta = model_meta(choice)
            if meta:
                line.append(f"  {meta}", PALETTE["dim"])
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="model",
                    data=choice,
                    primary="switch_model",
                    primary_label=t("dashboard_act_switch"),
                )
            )

    def _draw_mcp(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        self._draw_servers(body, rows, lines, "mcp")

    def _draw_rest(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        self._draw_servers(body, rows, lines, "rest")

    def _draw_servers(
        self, body: Text, rows: list[_Row], lines: list[int], kind: str
    ) -> None:
        data = self._hub
        _heading(body, t(f"dashboard_title_{kind}"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if data.catalogue:
            _note_line(
                body,
                t("dashboard_catalogue_error", err=data.catalogue),
                style=PALETTE["red"],
            )
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        servers = [one for one in data.servers if one.get("kind") == kind]
        if not servers:
            _note_line(body, t(f"dashboard_empty_{kind}"), style=PALETTE["dim"])
            return
        cursor = self._cursor_start(kind, default=0, count=len(servers))
        name_width = (
            min(max(cell_len(str(one.get("name") or "")) for one in servers), 32) + 2
        )
        state_width = max(cell_len(str(one.get("state") or "")) for one in servers) + 2
        for index, server in enumerate(servers):
            selected = index == cursor
            state = str(server.get("state") or "")
            mark, colour = _state_mark(state)
            name = str(server.get("name") or "")
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(servers), selected=selected)
            line.append(f"{mark} ", colour)
            line.append(
                _pad(name, name_width),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            line.append(_pad(state, state_width), colour)
            transport = str(server.get("transport") or "")
            if transport:
                line.append(f"{transport}  ", PALETTE["dim"])
            line.append(
                f"tools {server.get('tools', '?')}  loaded {server.get('loaded', '?')}",
                PALETTE["dim"],
            )
            description = _preview(str(server.get("description") or ""))
            if description:
                line.append(f"  {description}", PALETTE["muted"])
            error = str(server.get("error") or "")
            enabled_now = state != "off"
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="server",
                    data=server,
                    primary="toggle_server",
                    primary_label=t(
                        "dashboard_act_disable"
                        if enabled_now
                        else "dashboard_act_enable"
                    ),
                )
            )
            if error:
                _note_line(body, f"    {error}", style=PALETTE["red"])

    def _draw_tools(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._catalogue
        _heading(body, t("dashboard_title_tools"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        if not data.tools:
            _note_line(body, t("dashboard_empty_tools"), style=PALETTE["dim"])
            return
        loaded_count = sum(1 for one in data.tools if one.get("loaded"))
        _note_line(
            body,
            t("status_tools_loaded", loaded=loaded_count, total=data.total),
            style=PALETTE["dim"],
        )
        # Loaded tools come first, then unloaded; each group keeps the
        # server's order (the sort is stable).
        tools = _tools_loaded_first(data.tools)
        cursor = self._cursor_start("tools", default=0, count=len(tools))
        name_width = (
            min(max(cell_len(str(one.get("name") or "")) for one in tools), 44) + 2
        )
        for index, tool in enumerate(tools):
            selected = index == cursor
            loaded = bool(tool.get("loaded"))
            name = str(tool.get("name") or "")
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(tools), selected=selected)
            line.append(
                "* " if loaded else "  ",
                PALETTE["green"] if loaded else PALETTE["dim"],
            )
            line.append(
                _pad(name, name_width),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            category = str(tool.get("category") or "")
            source = str(tool.get("source") or "")
            where = " ".join(part for part in (category, source) if part)
            if where:
                line.append(f"{where}  ", PALETTE["dim"])
            status = str(tool.get("status") or "")
            if status and status != "enabled":
                line.append(
                    f"{status}  ",
                    PALETTE["red"] if status == "error" else PALETTE["dim"],
                )
            description = _preview(str(tool.get("description") or ""))
            if description:
                line.append(description, PALETTE["muted"])
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="tool",
                    data=tool,
                    primary="toggle_tool",
                    primary_label=t(
                        "dashboard_act_unload" if loaded else "dashboard_act_load"
                    ),
                )
            )

    def _draw_subagents(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._subagents
        _heading(body, t("dashboard_title_subagents"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        if not data.rows:
            _note_line(
                body,
                t("dashboard_empty_subagents", agent=self._agent),
                style=PALETTE["dim"],
            )
            return
        cursor = self._cursor_start("subagents", default=0, count=len(data.rows))
        for index, one in enumerate(data.rows):
            selected = index == cursor
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(data.rows), selected=selected)
            line.append(
                str(one.get("name") or ""),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            role = str(one.get("role") or "")
            if role:
                line.append(f"  {role}", PALETTE["muted"])
            model = str(one.get("model") or "")
            if model:
                line.append(f"  {model}", PALETTE["dim"])
            error = str(one.get("error") or "")
            if one.get("unreadable") and error:
                line.append(f"  {error}", PALETTE["red"])
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="subagent",
                    data=one,
                    primary="watch_subagent",
                    primary_label=t("dashboard_act_watch"),
                )
            )

    def _draw_tasks(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._tasks
        _heading(body, t("dashboard_title_tasks"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if not data.configured:
            _note_line(body, t("dashboard_tasks_unconfigured"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        if not data.rows:
            _note_line(body, t("dashboard_empty_tasks"), style=PALETTE["dim"])
            return
        cursor = self._cursor_start("tasks", default=0, count=len(data.rows))
        for index, one in enumerate(data.rows):
            selected = index == cursor
            status = str(one.get("status") or "")
            mark, colour = _job_mark(status)
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(data.rows), selected=selected)
            line.append(f"{mark} ", colour)
            line.append(
                str(one.get("name") or ""),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            line.append(f"  {status}", colour)
            description = _preview(str(one.get("description") or ""))
            if description:
                line.append(f"  {description}", PALETTE["muted"])
            cancellable = status == TASK_RUNNING
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="task",
                    data=one,
                    primary="watch_task",
                    primary_label=t("dashboard_act_watch"),
                    secondary="cancel_task" if cancellable else "",
                    secondary_label=t("dashboard_act_cancel") if cancellable else "",
                )
            )

    def _draw_async(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._async
        _heading(body, t("dashboard_title_async"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        if not data.rows:
            _note_line(body, t("dashboard_empty_async"), style=PALETTE["dim"])
            return
        cursor = self._cursor_start("async", default=0, count=len(data.rows))
        for index, one in enumerate(data.rows):
            selected = index == cursor
            status = str(one.get("status") or "")
            mark, colour = _job_mark(status)
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, index + 1, len(data.rows), selected=selected)
            line.append(f"{mark} ", colour)
            line.append(
                str(one.get("tool") or ""),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            line.append(f"  {status}", colour)
            line.append(f"  #{one.get('task_id', '')}", PALETTE["dim"])
            subagent = str(one.get("subagent") or "")
            if subagent:
                line.append(f"  subagent {subagent}", PALETTE["muted"])
            cancellable = status == "running"
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="async",
                    data=one,
                    primary="cancel_async" if cancellable else "",
                    primary_label=t("dashboard_act_cancel") if cancellable else "",
                )
            )

    def _draw_schedule(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._schedule
        _heading(body, t("dashboard_title_schedule"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if not data.configured:
            _note_line(body, t("dashboard_schedule_unconfigured"), style=PALETTE["dim"])
            return
        count = len(data.tasks) + len(data.runs)
        cursor = self._cursor_start("schedule", default=0, count=count)
        index = 0
        _subheading(body, t("dashboard_schedule_tasks_heading"))
        if data.tasks_error:
            _note_line(body, data.tasks_error, style=PALETTE["red"])
        elif not data.tasks:
            _note_line(body, t("dashboard_empty_schedule_tasks"), style=PALETTE["dim"])
        for task_index, task in enumerate(data.tasks):
            selected = index == cursor
            index += 1
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, task_index + 1, len(data.tasks), selected=selected)
            line.append(
                str(task.get("name") or ""),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            line.append(f"  {task.get('cron', '')}", PALETTE["muted"])
            next_run = str(task.get("next_run") or "")
            if next_run:
                colour = (
                    PALETTE["red"]
                    if next_run.startswith("unreachable")
                    else PALETTE["dim"]
                )
                line.append(f"  {t('dashboard_schedule_next', when=next_run)}", colour)
            if not task.get("enabled", True):
                line.append(f"  {t('dashboard_schedule_off')}", PALETTE["dim"])
            description = _preview(str(task.get("description") or ""))
            if description:
                line.append(f"  {description}", PALETTE["muted"])
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="schedule_task",
                    data=task,
                    primary="schedule_run",
                    primary_label=t("dashboard_act_run_now"),
                )
            )
        _subheading(body, t("dashboard_schedule_runs_heading"))
        if data.runs_error:
            _note_line(body, data.runs_error, style=PALETTE["red"])
        elif not data.runs:
            _note_line(body, t("dashboard_empty_schedule_runs"), style=PALETTE["dim"])
        for run_index, run in enumerate(data.runs):
            selected = index == cursor
            index += 1
            status = str(run.get("status") or "")
            mark, colour = _run_mark(status)
            line = Text()
            line.append(_cursor_prefix(selected), PALETTE["amber"])
            _append_ordinal(line, run_index + 1, len(data.runs), selected=selected)
            line.append(f"{mark} ", colour)
            line.append(
                str(run.get("name") or ""),
                f"bold {PALETTE['text']}" if selected else PALETTE["text"],
            )
            line.append(f"  {run.get('due_at', '')}", PALETTE["dim"])
            line.append(f"  {status}", colour)
            error = str(run.get("error") or "")
            note = str(run.get("note") or "")
            if error:
                line.append(f"  {error}", PALETTE["red"])
            elif note:
                line.append(f"  {note}", PALETTE["muted"])
            redoable = status in ("missed", "failed")
            lines.append(_append_line(body, line))
            rows.append(
                _Row(
                    kind="schedule_run",
                    data=run,
                    primary="schedule_rerun" if redoable else "",
                    primary_label=t("dashboard_act_run_again") if redoable else "",
                    secondary="schedule_skip" if redoable else "",
                    secondary_label=t("dashboard_act_skip") if redoable else "",
                )
            )

    def _draw_peers(self, body: Text, rows: list[_Row], lines: list[int]) -> None:
        data = self._peers
        _heading(body, t("dashboard_title_peers"))
        if data is None:
            _note_line(body, t("dashboard_loading"), style=PALETTE["dim"])
            return
        if not data.configured:
            _note_line(body, t("dashboard_peers_unconfigured"), style=PALETTE["dim"])
            return
        if data.error:
            _note_line(body, data.error, style=PALETTE["red"])
            return
        roster = data.roster or {}
        own_name = str(roster.get("agent_name") or "")
        own_status = str(roster.get("status") or "")
        _note_line(
            body,
            t("dashboard_peers_you", agent=own_name, status=own_status),
            style=f"bold {PALETTE['text']}",
        )
        error = str(roster.get("error") or "")
        if error:
            _note_line(body, error, style=PALETTE["red"])
        agents = roster.get("agents")
        cards = agents if isinstance(agents, list) else []
        peers = [one for one in cards[1:] if isinstance(one, dict)]
        if not peers:
            _note_line(body, t("dashboard_empty_peers"), style=PALETTE["dim"])
            return
        for peer_index, peer in enumerate(peers):
            status = str(peer.get("status") or "")
            mark, colour = _peer_mark(status)
            line = Text()
            line.append("  ")
            _append_ordinal(line, peer_index + 1, len(peers), selected=False)
            line.append(f"{mark} ", colour)
            line.append(str(peer.get("agent_name") or ""), PALETTE["text"])
            line.append(f"  {status}", colour)
            post = str(peer.get("post") or "")
            if post:
                line.append(f"  {GLYPHS['post']} {post}", PALETTE["amber"])
            if peer.get("presence") == "assumed":
                line.append(f"  {t('dashboard_peers_assumed')}", PALETTE["dim"])
            description = _preview(str(peer.get("description") or ""))
            if description:
                line.append(f"  {description}", PALETTE["muted"])
            _append_line(body, line)

    # --- actions -------------------------------------------------------------

    def _fire(self, *, secondary: bool) -> None:
        if self._blocked():
            return
        row = self._current_row()
        if row is None:
            return
        action = row.secondary if secondary else row.primary
        if not action:
            return
        self._run_action(row, action)

    def _run_action(self, row: _Row, action: str) -> None:
        if action == "open_models":
            self._set_section("models")
            return
        if action == "toggle_mode":
            self._source.toggle_display_mode()
            self._draw()
            return
        if action in ("watch_subagent", "watch_task"):
            data = row.data if isinstance(row.data, dict) else {}
            self._source.open_watch(
                "subagent" if action == "watch_subagent" else "task",
                str(data.get("name") or ""),
            )
            return
        prompt = self._confirm_prompt(row, action)
        if prompt:
            self._confirm = (prompt, lambda: self._execute(row, action))
            self._draw()
            return
        self._start_action(lambda: self._execute(row, action))

    def _confirm_prompt(self, row: _Row, action: str) -> str:
        data = row.data if isinstance(row.data, dict) else {}
        if action == "cancel_task":
            return t("dashboard_confirm_cancel_task", name=str(data.get("name") or ""))
        if action == "cancel_async":
            return t(
                "dashboard_confirm_cancel_async",
                tool=str(data.get("tool") or ""),
                task_id=str(data.get("task_id") or ""),
            )
        if action == "schedule_run":
            return t("dashboard_confirm_schedule_run", name=str(data.get("name") or ""))
        if action == "schedule_rerun":
            return t(
                "dashboard_confirm_schedule_rerun",
                name=str(data.get("name") or ""),
                due=str(data.get("due_at") or ""),
            )
        if action == "schedule_skip":
            return t(
                "dashboard_confirm_schedule_skip",
                name=str(data.get("name") or ""),
                due=str(data.get("due_at") or ""),
            )
        return ""

    async def _execute(self, row: _Row, action: str) -> tuple[str, bool] | None:
        source = self._source
        if action == "switch_model":
            try:
                note = await source.switch_model(row.data)
            except Exception as exc:  # noqa: BLE001 - the window's sentence, shown as a notice
                raise RuntimeError(t("model_switch_failed", err=exc)) from exc
            return note, False
        if action == "toggle_server":
            server = row.data
            kind = str(server.get("kind") or "")
            name = str(server.get("name") or "")
            enabled = str(server.get("state") or "") == "off"
            answer = await source.set_server_enabled(kind, name, enabled)
            self._hub_fresh = True
            switched_on = bool(answer.get("enabled", enabled))
            key = (
                "dashboard_notice_server_on"
                if switched_on
                else "dashboard_notice_server_off"
            )
            return t(key, name=str(answer.get("name") or name)), False
        if action == "toggle_tool":
            tool = row.data
            name = str(tool.get("name") or "")
            self._tool_focus = name
            if bool(tool.get("loaded")):
                return _unload_notice(name, await source.set_tool_loaded(name, False))
            return _load_notice(name, await source.set_tool_loaded(name, True))
        if action == "cancel_task":
            name = str(row.data.get("name") or "")
            answer = await source.cancel_task(name)
            return (
                t(
                    "dashboard_notice_task_cancel",
                    name=name,
                    status=str(answer.get("status") or ""),
                ),
                False,
            )
        if action == "cancel_async":
            task_id = str(row.data.get("task_id") or "")
            answer = await source.cancel_async_task(task_id)
            return (
                t(
                    "dashboard_notice_async_cancel",
                    task_id=task_id,
                    status=str(answer.get("status") or ""),
                ),
                False,
            )
        if action == "schedule_run":
            name = str(row.data.get("name") or "")
            await source.schedule_run_now(name)
            return t("dashboard_notice_schedule_started", name=name), False
        if action == "schedule_rerun":
            name = str(row.data.get("name") or "")
            due = str(row.data.get("due_at") or "")
            await source.schedule_run_now(name, due)
            return (
                t("dashboard_notice_schedule_rerun", name=name, due=due),
                False,
            )
        if action == "schedule_skip":
            name = str(row.data.get("name") or "")
            due = str(row.data.get("due_at") or "")
            await source.schedule_skip(name, due)
            return (
                t("dashboard_notice_schedule_skipped", name=name, due=due),
                False,
            )
        return None

    def _start_action(
        self, run: Callable[[], Awaitable[tuple[str, bool] | None]]
    ) -> None:
        if self._busy:
            return
        self._busy = True
        self._notice = None
        self._draw()
        self._action_generation += 1
        generation = self._action_generation
        self._action_worker = self.run_worker(
            self._do_action(generation, run),
            group="dashboard-action",
            exit_on_error=False,
        )

    async def _do_action(
        self,
        generation: int,
        run: Callable[[], Awaitable[tuple[str, bool] | None]],
    ) -> None:
        outcome: tuple[str, bool] | None = None
        try:
            outcome = await run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a refusal is a notice, never a crash
            outcome = (str(exc), True)
        finally:
            if generation == self._action_generation:
                self._busy = False
        if not self._open or generation != self._action_generation:
            return
        self._notice = outcome
        if outcome is None or outcome[1]:
            self._tool_focus = ""
        if outcome is None or not outcome[1]:
            self._start_load()
        else:
            self._draw()
