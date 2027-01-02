"""The Ctrl+D dashboard: one screen over every owning server's answer.

The screen itself is driven through Textual's pilot, the same way as
`tests/tui/test_tui.py`; the fake clients below stand in for the six owners
(hub, agent server, agent-task, schedule, the two families, the mesh) so each
section's rows, actions and failure lines can be pinned without a server.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fakes import FakeAgentClient, FakeAgentTaskClient, FakeWatchClient
from fastmcp.exceptions import ToolError
from textual.widgets import Static

from slife.clients.toolclient import ServerCounts
from slife.libs.agent.watch import Snapshot
from slife.libs.harness.signature import SignatureRequest
from slife.libs.plugin.vocabulary import SIGN, Handover
from slife.tui.app import SlifeApp
from slife.tui.client import CataloguePage, ServerStates
from slife.tui.dashboard import SECTIONS, DashboardPanel
from slife.tui.watch import WatchScreen
from slife.tui.widgets import (
    ApprovalPrompt,
    ChatView,
    HistoryInput,
    PlanView,
    StatusBar,
    content_text,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SIZE = (110, 34)

MODEL_ROWS = [
    {
        "ref": "local/big",
        "provider": "local",
        "model": "big",
        "name": "Big",
        "marks": ["default", "reasoning"],
        "context_window": 100_000,
        "max_tokens": 0,
    },
    {
        "ref": "local/small",
        "provider": "local",
        "model": "small",
        "name": "Small",
        "marks": ["image"],
        "context_window": 0,
        "max_tokens": 0,
    },
]


class FakeHubClient:
    """A `ServersClient` with scripted states, catalogue rows and verdicts."""

    def __init__(self) -> None:
        self.server_rows: list[dict[str, Any]] = []
        self.catalogue_health = ""
        self.catalogue_rows: list[dict[str, Any]] = []
        self.load_verdict: dict[str, Any] = {
            "loaded": [],
            "refused": [],
            "unloaded": [],
        }
        self.unload_verdict: dict[str, Any] = {
            "unloaded": [],
            "refused": [],
            "no_load_state": [],
            "unknown": [],
            "not_loaded": [],
        }
        self.states_error: Exception | None = None
        self.catalogue_error: Exception | None = None
        self.calls: list[tuple[str, Any]] = []

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def counts(self) -> ServerCounts:
        return ServerCounts.from_rows(self.server_rows)

    async def states(self, fresh: bool = False) -> ServerStates:
        self.calls.append(("states", fresh))
        if self.states_error is not None:
            raise self.states_error
        return ServerStates(
            catalogue=self.catalogue_health,
            servers=[dict(row) for row in self.server_rows],
        )

    async def catalogue(self) -> CataloguePage:
        self.calls.append(("catalogue", None))
        if self.catalogue_error is not None:
            raise self.catalogue_error
        return CataloguePage(
            tools=[dict(row) for row in self.catalogue_rows],
            total=len(self.catalogue_rows),
        )

    async def load_tool(self, name: str) -> dict[str, Any]:
        self.calls.append(("load", name))
        return dict(self.load_verdict)

    async def unload_tool(self, name: str) -> dict[str, Any]:
        self.calls.append(("unload", name))
        return dict(self.unload_verdict)


class FakeFamilyClient:
    """One tool family's enable switch, scripted."""

    def __init__(self) -> None:
        self.switches: list[tuple[str, bool]] = []
        self.error: Exception | None = None

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.switches.append((name, enabled))
        return {
            "name": name,
            "enabled": enabled,
            "state": "ready" if enabled else "off",
        }


class FakeScheduleClient:
    """The schedule ledger, scripted."""

    def __init__(self) -> None:
        self.tasks_answer: list[dict[str, Any]] = []
        self.runs_answer: list[dict[str, Any]] = []
        self.run_nows: list[tuple[str, str]] = []
        self.skips: list[tuple[str, str, str]] = []
        self.tasks_error: Exception | None = None

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def tasks(self) -> list[dict[str, Any]]:
        if self.tasks_error is not None:
            raise self.tasks_error
        return [dict(row) for row in self.tasks_answer]

    async def runs(self, limit: int = 10) -> list[dict[str, Any]]:
        return [dict(row) for row in self.runs_answer][:limit]

    async def run_now(self, name: str, due_at: str = "") -> dict[str, Any]:
        self.run_nows.append((name, due_at))
        return {
            "name": name,
            "due_at": due_at or "now",
            "status": "pending",
            "ran_at": "",
            "note": "",
            "error": "",
            "agent_task_id": "task-1",
        }

    async def skip(self, name: str, due_at: str, note: str = "") -> dict[str, Any]:
        self.skips.append((name, due_at, note))
        return {
            "name": name,
            "due_at": due_at,
            "status": "skipped",
            "ran_at": "",
            "note": note,
            "error": "",
            "agent_task_id": "",
        }


class FakePeerClient:
    """The mesh roster, scripted."""

    def __init__(self) -> None:
        self.roster_answer: dict[str, Any] = {
            "agent_name": "jack",
            "status": "online",
            "agents": [],
            "error": "",
        }
        self.error: Exception | None = None

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def roster(self) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return dict(self.roster_answer)


def dashboard_app(
    *,
    client: FakeAgentClient | None = None,
    tasks: FakeAgentTaskClient | None = None,
    task_watch: FakeWatchClient | None = None,
    watch: FakeWatchClient | None = None,
    hub: FakeHubClient | None = None,
    schedule: FakeScheduleClient | None = None,
    peer: FakePeerClient | None = None,
    mcp_family: FakeFamilyClient | None = None,
    rest_family: FakeFamilyClient | None = None,
    **kwargs: Any,
) -> tuple[SlifeApp, FakeAgentClient]:
    """A window with the dashboard's owners wired to scripted fakes."""
    client = client or FakeAgentClient(lambda prompt, on_event: "ok")
    model = kwargs.get("model", "local/big")
    options: dict[str, Any] = {
        "client_factory": lambda: client,
        "agent": "jack",
        "model": model,
        "model_label": model,
    }
    if tasks is not None:
        options["task_client_factory"] = lambda: tasks
    if task_watch is not None:
        options["task_watch_client_factory"] = lambda name: task_watch
    if watch is not None:
        options["watch_client_factory"] = lambda name: watch
    if hub is not None:
        options["servers_client_factory"] = lambda: hub
    if schedule is not None:
        options["schedule_client_factory"] = lambda: schedule
    if peer is not None:
        options["peer_client_factory"] = lambda: peer
    if mcp_family is not None:
        options["mcp_tools_client_factory"] = lambda: mcp_family
    if rest_family is not None:
        options["restapi_tools_client_factory"] = lambda: rest_family
    options.update(kwargs)
    return SlifeApp("http://test/mcp", **options), client


async def wait_for(pilot, predicate, what: str) -> None:
    """Wait for `predicate` or fail saying what never happened."""
    for _ in range(500):
        if predicate():
            return
        await pilot.pause(0.01)
    raise AssertionError(what)


def text_of(app: SlifeApp) -> str:
    assert app.dashboard.is_open, "the dashboard is not open"
    return app.dashboard.plain_text()


async def open_dashboard(pilot, app: SlifeApp) -> DashboardPanel:
    await pilot.press("ctrl+d")
    await wait_for(
        pilot,
        lambda: app.dashboard.is_open,
        "the dashboard never opened",
    )
    return app.dashboard


async def goto(pilot, app: SlifeApp, section: str) -> None:
    """Walk the dashboard to `section` with left/right."""
    assert app.dashboard.is_open
    target = SECTIONS.index(section)
    for _ in range(40):
        current = SECTIONS.index(app.dashboard.section)
        if current == target:
            break
        await pilot.press("right" if current < target else "left")
    assert app.dashboard.section == section
    await pilot.pause()


async def wait_text(pilot, app: SlifeApp, needle: str) -> None:
    await wait_for(pilot, lambda: needle in text_of(app), f"never showed {needle!r}")


# --- opening, closing, navigating --------------------------------------------


async def test_ctrl_d_opens_the_dashboard_and_escape_returns_to_the_window() -> None:
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "dashboard — jack")
        await wait_text(pilot, app, "local/big")
        await wait_text(pilot, app, "classic mode")

        text = text_of(app)
        for tab in ("Overview", "Models", "MCP", "REST", "Tools", "Subagents"):
            assert tab in text, tab
        assert "Agent tasks" in text and "Async" in text and "Peers" in text
        assert "Esc close" in text

        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: not app.dashboard.is_open,
            "the dashboard never closed",
        )
        assert isinstance(app.focused, HistoryInput), "the prompt has the keys back"


async def test_ctrl_d_toggles_the_dashboard_panel() -> None:
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await pilot.press("ctrl+d")
        await wait_for(
            pilot, lambda: not app.dashboard.is_open, "a second Ctrl+D did not close it"
        )
        assert isinstance(app.focused, HistoryInput), "the prompt has the keys back"
        assert len(app.screen_stack) == 1, "the dashboard is a panel, never a screen"

        await open_dashboard(pilot, app)
        assert len(app.screen_stack) == 1


async def test_clicking_into_the_prompt_leaves_the_dashboard_open_as_a_view() -> None:
    """The dashboard is a view, not a modal: focus moving to the prompt gives
    it the keys while the panel stays visible, typing reaches the prompt and
    not the panel, and clicking the panel gives it the keys back."""
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "classic mode")

        prompt = app.query_one(HistoryInput)
        await pilot.click(HistoryInput)
        await pilot.pause()
        assert app.dashboard.is_open, "the panel closed when focus left it"
        assert app.dashboard.display
        assert isinstance(app.focused, HistoryInput), "the prompt has the keys"
        await pilot.press("h", "i", "x")
        await pilot.pause()
        assert prompt.text == "hix", "typing did not reach the prompt"
        assert app.dashboard.section == "overview", "a key reached the panel"
        assert app.dashboard.is_open

        # Tab from the panel moves the keys away without closing it either.
        await pilot.click(app.dashboard)
        await pilot.pause()
        assert isinstance(app.focused, DashboardPanel)
        await pilot.press("tab")
        await pilot.pause()
        assert app.dashboard.is_open, "Tab closed the panel"
        assert isinstance(app.focused, HistoryInput)

        # Clicking the panel gives it the keys back; Esc then closes it.
        await pilot.click(app.dashboard)
        await pilot.pause()
        assert isinstance(app.focused, DashboardPanel)
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.dashboard.is_open, "Esc did not close it")
        assert isinstance(app.focused, HistoryInput), "the prompt has the keys back"


async def test_the_dashboard_is_a_panel_above_the_plan_not_a_full_screen() -> None:
    """Half-window strip above the plan: the transcript, plan and prompt stay."""
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        app.query_one(PlanView).set_plan(
            [{"text": "ship the dashboard", "status": "pending"}]
        )
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "classic mode")

        panel = app.dashboard
        plan = app.query_one(PlanView)
        assert len(app.screen_stack) == 1, "the dashboard pushed no screen"
        assert panel.is_open and panel.display
        assert plan.display, "the plan strip is still shown"
        assert panel.region.y < plan.region.y, "the panel sits above the plan"
        assert panel.region.height <= app.size.height // 2 + 1, (
            "the panel is capped at half the window"
        )
        assert app.query_one(HistoryInput).display, "the prompt is still mounted"
        assert isinstance(app.focused, DashboardPanel), "the panel took the keys"


async def test_ctrl_d_no_longer_deletes_right_in_the_prompt_but_delete_does() -> None:
    """The app binding is priority, so the prompt's own ctrl+d never fires."""
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        prompt = app.query_one(HistoryInput)
        prompt.text = "abcd"
        prompt.cursor_location = (0, 0)
        await pilot.pause()

        await pilot.press("ctrl+d")
        await wait_for(
            pilot,
            lambda: app.dashboard.is_open,
            "ctrl+d did not open the dashboard",
        )
        assert prompt.text == "abcd", "ctrl+d deleted a character instead"

        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: not app.dashboard.is_open,
            "the dashboard never closed",
        )
        prompt.focus()
        await pilot.pause()
        await pilot.press("delete")
        await pilot.pause()
        assert prompt.text == "bcd", "Delete still deletes right"


async def test_left_and_right_walk_every_section() -> None:
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        assert app.dashboard.section == "overview"

        for expected in SECTIONS[1:]:
            await pilot.press("right")
            await pilot.pause()
            assert app.dashboard.section == expected

        await pilot.press("right")
        await pilot.pause()
        assert app.dashboard.section == SECTIONS[-1], "the last section is the end"

        for expected in reversed(SECTIONS[:-1]):
            await pilot.press("left")
            await pilot.pause()
            assert app.dashboard.section == expected


async def test_sections_do_not_repeat_their_tab_name_as_a_heading() -> None:
    """The docked tab bar already names the section; a section's body opens
    with its rows instead of a heading that repeats the active tab."""
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": "desk",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": "",
        }
    ]
    hub.catalogue_rows = [
        {
            "name": "calc",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": True,
            "description": "",
        }
    ]
    app, _unused = dashboard_app(client=client, hub=hub)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        static = app.dashboard.query_one("#dashboard-content", Static)
        for section, needle, heading in (
            ("models", "local/big", "Models"),
            ("mcp", "desk", "MCP servers"),
            ("tools", "calc", "Tools"),
        ):
            await goto(pilot, app, section)
            await wait_text(pilot, app, needle)
            body = content_text(static.content)
            assert heading not in body, (
                f"{section} repeated its tab name as a heading: {body!r}"
            )


async def test_overview_toggles_the_display_mode_and_ctrl_l_moves_it_back() -> None:
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "classic mode")

        await pilot.press("down")  # the model row → the display-mode row
        await pilot.press("enter")
        await wait_text(pilot, app, "Live mode")
        assert app._display_mode == "live"

        await pilot.press("ctrl+l")
        await wait_text(pilot, app, "classic mode")
        assert app._display_mode == "classic"


# --- models ------------------------------------------------------------------


async def test_models_section_switches_and_the_bar_and_transcript_follow() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    app, _unused = dashboard_app(client=client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await pilot.press("enter")  # Overview's model row opens Models
        await wait_for(
            pilot, lambda: app.dashboard.section == "models", "never reached Models"
        )
        await wait_text(pilot, app, "local/small")

        text = text_of(app)
        assert "local/big" in text and "local/small" in text
        assert "ctx 100,000" in text
        assert "Big" in text and "thinking" in text

        # The cursor opens on the model in use, so Enter switches to what is
        # already there — the server's own no-op, as the picker did.
        await pilot.press("enter")
        await wait_for(pilot, lambda: client.switches == ["local/big"], "no switch")

        await pilot.press("down")
        await pilot.press("enter")
        await wait_for(
            pilot, lambda: client.switches == ["local/big", "local/small"], "no switch"
        )
        await wait_text(pilot, app, "is now `local/small`")
        assert "is now `local/small`" in app.query_one(ChatView).plain_text()
        assert "local/small" in str(app.query_one(StatusBar).content)


async def test_models_section_reads_the_list_again_on_refresh() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    app, _unused = dashboard_app(client=client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/small")

        client.models_answer = MODEL_ROWS[:1]
        await pilot.press("r")
        await wait_for(
            pilot,
            lambda: "local/small" not in text_of(app),
            "a deleted model was still offered after refresh",
        )


async def test_a_missing_active_model_picks_nothing_until_a_row_is_chosen() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    app, _unused = dashboard_app(client=client, model="local/gone")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "not one of these")
        assert "local/gone" in text_of(app)

        await pilot.press("enter")
        await pilot.pause()
        assert client.switches == [], "a bare Enter switched a model"

        await pilot.press("down")
        await pilot.press("enter")
        await wait_for(pilot, lambda: client.switches == ["local/big"], "no switch")


async def test_models_section_says_so_when_there_is_nothing_to_switch_to() -> None:
    app, client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "no models are configured")
        await pilot.press("enter")
        await pilot.pause()
        assert client.switches == []


async def test_a_refused_switch_is_a_notice_and_the_model_stays() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    client.switch_error = ToolError("`local/nope` is not a model this config defines.")
    app, _unused = dashboard_app(client=client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/small")
        await pilot.press("down")
        await pilot.press("enter")
        await wait_text(pilot, app, "is not a model")
        assert "local/big" in str(app.query_one(StatusBar).content)


# --- MCP / REST servers ------------------------------------------------------


async def test_mcp_servers_show_their_state_and_toggle_through_the_family() -> None:
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": "desk",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 2,
            "loaded": 1,
            "description": "Desk tools",
        },
        {
            "name": "sleepy",
            "kind": "mcp",
            "transport": "http",
            "state": "off",
            "tools": 0,
            "loaded": 0,
            "description": "",
        },
        {"name": "plug", "kind": "plugin", "state": "ready", "tools": 4, "loaded": 4},
    ]
    family = FakeFamilyClient()
    app, _client = dashboard_app(hub=hub, mcp_family=family)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "mcp")
        await wait_text(pilot, app, "desk")

        text = text_of(app)
        assert "ready" in text and "stdio" in text and "tools 2  loaded 1" in text
        assert "Desk tools" in text
        assert "plug" not in text, "slife's own plugin is not an MCP server row"

        await pilot.press("enter")
        await wait_for(pilot, lambda: family.switches == [("desk", False)], "no switch")
        await wait_text(pilot, app, "desk switched off")
        assert ("states", True) in hub.calls, "a switch re-reads the hub fresh"

        await pilot.press("down")
        await pilot.press("enter")
        await wait_for(pilot, lambda: family.switches[-1] == ("sleepy", True), "no on")
        await wait_text(pilot, app, "sleepy switched on")


async def test_rest_servers_use_the_rest_family() -> None:
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": "registry",
            "kind": "rest",
            "state": "ready",
            "tools": 3,
            "loaded": 0,
            "description": "Package registry",
        }
    ]
    mcp_family = FakeFamilyClient()
    rest_family = FakeFamilyClient()
    app, _client = dashboard_app(
        hub=hub, mcp_family=mcp_family, rest_family=rest_family
    )
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "rest")
        await wait_text(pilot, app, "registry")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: rest_family.switches == [("registry", False)],
            "REST switch did not reach the restapi-tools family",
        )
        assert mcp_family.switches == [], "the wrong family was called"
        await wait_text(pilot, app, "registry switched off")


async def test_empty_and_failing_server_sections_are_lines_of_their_own() -> None:
    hub = FakeHubClient()
    app, client = dashboard_app(hub=hub)
    client.subagents_answer = [{"name": "scout", "role": "subagent", "model": ""}]
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)

        await goto(pilot, app, "mcp")
        await wait_text(pilot, app, "no MCP servers are configured")
        await goto(pilot, app, "rest")
        await wait_text(pilot, app, "no REST servers are configured")

        hub.states_error = ConnectionError("hub down")
        await pilot.press("r")
        await wait_text(pilot, app, "the tool servers could not be listed: hub down")

        await goto(pilot, app, "subagents")
        await wait_text(pilot, app, "scout")
        assert "hub down" not in text_of(app), "a failure leaked into another section"


async def test_an_unconfigured_hub_says_so_in_both_sections() -> None:
    app, _client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "mcp")
        await wait_text(pilot, app, "the toolhub is not configured")
        await goto(pilot, app, "tools")
        await wait_text(pilot, app, "the toolhub is not configured")


# --- tools -------------------------------------------------------------------


async def test_tools_section_lists_the_catalogue_and_loads_and_unloads() -> None:
    hub = FakeHubClient()
    hub.catalogue_rows = [
        {
            "name": "calc",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": True,
            "description": "Do arithmetic",
        },
        {
            "name": "search",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": False,
            "description": "Find things",
        },
        {
            "name": "cli:yt-dlp",
            "category": "cli",
            "source": "cli",
            "status": "disabled",
            "loaded": False,
            "description": "Download video",
        },
    ]
    hub.unload_verdict = {
        "unloaded": ["calc"],
        "refused": [],
        "no_load_state": [],
        "unknown": [],
        "not_loaded": [],
    }
    hub.load_verdict = {"loaded": ["search"], "refused": [], "unloaded": []}
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "tools")
        await wait_text(pilot, app, "calc")

        text = text_of(app)
        assert "tools 1/3" in text
        assert "Do arithmetic" in text and "Find things" in text
        assert "disabled" in text

        await pilot.press("enter")  # calc is loaded → unload
        await wait_for(pilot, lambda: ("unload", "calc") in hub.calls, "no unload")
        await wait_text(pilot, app, "unloaded calc")

        await pilot.press("down")
        await pilot.press("enter")  # search is unloaded → load
        await wait_for(pilot, lambda: ("load", "search") in hub.calls, "no load")
        await wait_text(pilot, app, "loaded search")


async def test_a_refused_load_shows_the_hubs_reason() -> None:
    hub = FakeHubClient()
    hub.catalogue_rows = [
        {
            "name": "cli:yt-dlp",
            "category": "cli",
            "source": "cli",
            "status": "enabled",
            "loaded": False,
            "description": "Download video",
        }
    ]
    hub.load_verdict = {
        "loaded": [],
        "refused": [
            {"name": "cli:yt-dlp", "reason": "it is a command already installed"}
        ],
        "unloaded": [],
    }
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "tools")
        await wait_text(pilot, app, "cli:yt-dlp")
        await pilot.press("enter")
        await wait_text(pilot, app, "it is a command already installed")


# --- subagents and agent tasks ------------------------------------------------


async def test_subagents_section_watches_one_and_refreshes_on_return() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.subagents_answer = [{"name": "scout", "role": "subagent", "model": ""}]
    watch = FakeWatchClient((Snapshot([]),))
    app, _unused = dashboard_app(client=client, watch=watch)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "subagents")
        await wait_text(pilot, app, "scout")

        await pilot.press("enter")
        await wait_for(
            pilot, lambda: isinstance(app.screen, WatchScreen), "no watch screen"
        )
        await asyncio.wait_for(watch.watching.wait(), timeout=30)

        # Something changed while the watch was up; returning re-reads.
        client.subagents_answer = [
            {"name": "scout", "role": "subagent", "model": ""},
            {"name": "researcher", "role": "subagent", "model": ""},
        ]
        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: not isinstance(app.screen, WatchScreen) and app.dashboard.is_open,
            "the watch did not return to the window with the panel open",
        )
        assert app.dashboard.section == "subagents"
        await wait_text(pilot, app, "researcher")

    assert watch.closed is True


async def test_tasks_section_watches_and_cancels_with_a_confirmation() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    tasks = FakeAgentTaskClient()
    tasks.tasks_answer = [
        {"name": "research", "status": "running", "description": "Find the retry"},
        {"name": "done", "status": "finished", "description": "Old work"},
    ]
    task_watch = FakeWatchClient((Snapshot([]),))
    app, _unused = dashboard_app(client=client, tasks=tasks, task_watch=task_watch)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "tasks")
        await wait_text(pilot, app, "research")
        text = text_of(app)
        assert "done" in text and "finished" in text and "running" in text

        await pilot.press("enter")
        await wait_for(
            pilot, lambda: isinstance(app.screen, WatchScreen), "no watch screen"
        )
        await asyncio.wait_for(task_watch.watching.wait(), timeout=30)
        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: not isinstance(app.screen, WatchScreen) and app.dashboard.is_open,
            "the watch did not return to the window with the panel open",
        )
        await wait_text(pilot, app, "research")

        # `x` on a running task asks first; `n` leaves it alone.
        await pilot.press("x")
        await wait_text(pilot, app, "Cancel task research?")
        await pilot.press("n")
        await wait_for(
            pilot,
            lambda: "Cancel task research?" not in text_of(app),
            "the question did not close",
        )
        assert tasks.cancels == []

        await pilot.press("x")
        await wait_text(pilot, app, "Cancel task research?")
        await pilot.press("y")
        await wait_for(pilot, lambda: tasks.cancels == ["research"], "no cancel")
        await wait_text(pilot, app, "task research: cancelled")

        # A finished task has no cancel action; `x` does nothing there.
        await pilot.press("down")
        await pilot.press("x")
        await pilot.pause()
        assert "Cancel task done?" not in text_of(app)
        assert tasks.cancels == ["research"]


# --- async tools -------------------------------------------------------------


async def test_async_section_lists_the_table_and_cancels_a_running_call() -> None:
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.async_tasks_answer = [
        {
            "task_id": "a1",
            "tool": "slow",
            "call_id": "c1",
            "status": "running",
            "subagent": "",
            "delivered": False,
        },
        {
            "task_id": "a2",
            "tool": "fast",
            "call_id": "c2",
            "status": "finished",
            "subagent": "scout",
            "delivered": True,
        },
    ]
    app, _unused = dashboard_app(client=client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "async")
        await wait_text(pilot, app, "slow")
        text = text_of(app)
        assert "#a1" in text and "running" in text
        assert "fast" in text and "#a2" in text and "subagent scout" in text

        await pilot.press("enter")
        await wait_text(pilot, app, "Cancel async call slow (a1)?")
        await pilot.press("y")
        await wait_for(pilot, lambda: client.async_cancels == ["a1"], "no cancel")
        await wait_text(pilot, app, "async call a1: cancelled")

        await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
        assert "Cancel async call" not in text_of(app), "a finished call offered cancel"


# --- schedule ----------------------------------------------------------------


async def test_schedule_section_lists_tasks_runs_and_runs_or_skips_with_confirm() -> (
    None
):
    schedule = FakeScheduleClient()
    schedule.tasks_answer = [
        {
            "name": "daily",
            "cron": "0 9 * * *",
            "next_run": "2027-01-03T09:00:00",
            "enabled": True,
            "description": "Morning digest",
        },
        {
            "name": "off",
            "cron": "0 0 * * *",
            "next_run": "2027-01-04T00:00:00",
            "enabled": False,
            "description": "",
        },
    ]
    schedule.runs_answer = [
        {
            "name": "daily",
            "due_at": "2027-01-02T09:00:00",
            "status": "missed",
            "error": "",
            "note": "",
        },
        {
            "name": "daily",
            "due_at": "2027-01-01T09:00:00",
            "status": "ran",
            "error": "",
            "note": "ok",
        },
    ]
    app, _client = dashboard_app(schedule=schedule)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "schedule")
        await wait_text(pilot, app, "daily")
        text = text_of(app)
        assert "0 9 * * *" in text and "next 2027-01-03T09:00:00" in text
        assert "Morning digest" in text
        assert "off" in text and "missed" in text and "ran" in text
        assert "Tasks" not in text, "the schedule tab already means scheduled tasks"
        assert "Recent runs" in text

        # A task row: Enter asks before starting a run (which spends a model call).
        await pilot.press("enter")
        await wait_text(pilot, app, "Run daily now?")
        await pilot.press("y")
        await wait_for(pilot, lambda: schedule.run_nows == [("daily", "")], "no run")
        await wait_text(pilot, app, "started daily now")

        # Rows: daily(task) → off(task) → daily(missed) → daily(ran).
        await pilot.press("down")
        await pilot.press("down")
        await pilot.press("enter")
        await wait_text(pilot, app, "Run daily again (due 2027-01-02T09:00:00)?")
        await pilot.press("y")
        await wait_for(
            pilot,
            lambda: schedule.run_nows[-1] == ("daily", "2027-01-02T09:00:00"),
            "no backfill",
        )

        await pilot.press("down")  # the `ran` row: no action
        await pilot.press("enter")
        await pilot.press("x")
        await pilot.pause()
        assert "Run daily" not in text_of(app) and "Skip daily" not in text_of(app)

        await pilot.press("up")  # back on the `missed` row
        await pilot.press("x")
        await wait_text(pilot, app, "Skip daily due 2027-01-02T09:00:00?")
        await pilot.press("y")
        await wait_for(pilot, lambda: len(schedule.skips) == 1, "no skip")
        assert schedule.skips == [
            ("daily", "2027-01-02T09:00:00", "skipped from the dashboard")
        ]
        await wait_text(pilot, app, "skipped daily due 2027-01-02T09:00:00")


async def test_schedule_section_when_empty_or_unconfigured() -> None:
    schedule = FakeScheduleClient()
    app, _client = dashboard_app(schedule=schedule)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "schedule")
        await wait_text(pilot, app, "no scheduled tasks")
        await wait_text(pilot, app, "no runs yet")

    bare, _client = dashboard_app()
    async with bare.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, bare)
        await goto(pilot, bare, "schedule")
        await wait_text(pilot, bare, "the schedule server is not configured")


# --- peers -------------------------------------------------------------------


async def test_peers_section_shows_the_roster_and_is_read_only() -> None:
    peer = FakePeerClient()
    peer.roster_answer = {
        "agent_name": "jack",
        "status": "online",
        "agents": [
            {"agent_name": "jack", "status": "online"},
            {
                "agent_name": "jill",
                "status": "online",
                "post": "coder.dev",
                "description": "Writes code",
            },
            {"agent_name": "old", "status": "offline", "presence": "assumed"},
        ],
        "error": "",
    }
    app, _client = dashboard_app(peer=peer)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "peers")
        await wait_text(pilot, app, "jill")
        text = text_of(app)
        assert "jack(you)  online" in text
        assert "you  jack" not in text, "the own row is in the list, not a line above"
        assert "jill" in text and "coder.dev" in text and "Writes code" in text
        assert "old" in text and "offline" in text and "assumed" in text
        assert "Enter" not in text and "x " not in text, "peers have no actions"

        await pilot.press("enter")
        await pilot.pause()
        assert app.dashboard.is_open, "Enter closed the dashboard"


async def test_peers_section_when_unconfigured_or_failing() -> None:
    bare, _client = dashboard_app()
    async with bare.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, bare)
        await goto(pilot, bare, "peers")
        await wait_text(pilot, bare, "not on the A2A mesh")

    peer = FakePeerClient()
    peer.error = ConnectionError("broker down")
    app, _client = dashboard_app(peer=peer)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "peers")
        await wait_text(pilot, app, "the peer roster could not be read: broker down")


async def test_peers_section_when_alone_lists_itself_and_says_no_peers() -> None:
    """Without cards a roster still names its reader; the own row is the list."""
    app, _client = dashboard_app(peer=FakePeerClient())
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "peers")
        await wait_text(pilot, app, "no peers on the mesh")
        assert "jack(you)  online" in text_of(app)


# --- questions and the dashboard ---------------------------------------------


async def test_an_approval_arriving_over_the_dashboard_closes_it() -> None:
    app, client = dashboard_app()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        app._ask_approval("req-1", "sensitive", {"path": "/tmp/notes.md"})
        await wait_for(
            pilot,
            lambda: not app.dashboard.is_open,
            "the dashboard stayed over the question",
        )
        await wait_for(
            pilot,
            lambda: bool(list(app.screen.query(ApprovalPrompt))),
            "the row was not mounted on the window",
        )
        assert app._approval is not None and app._approval.pending

        await pilot.press("y")
        await wait_for(pilot, lambda: app._approval is None, "the answer never left")

    assert client.answers == [("req-1", True)]


async def test_a_signature_arriving_over_the_dashboard_closes_it() -> None:
    app, _client = dashboard_app()
    signature = SignatureRequest(
        requester="jill",
        post="coder.dev",
        tool="send_message",
        arguments={"to": "jack"},
    )
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        app._ask_signature(Handover(7, json.dumps(signature.to_wire()), "", SIGN))
        await wait_for(
            pilot,
            lambda: not app.dashboard.is_open,
            "the dashboard stayed over the signature",
        )
        await wait_for(
            pilot,
            lambda: bool(list(app.screen.query(ApprovalPrompt))),
            "the signature row was not mounted on the window",
        )
        assert app._signature is not None and app._signature.pending


async def test_a_pending_approval_comes_back_to_the_window_when_the_watch_closes() -> (
    None
):
    """Watch is pushed over the window; the panel underneath closes for the
    question, and closing the watch re-homes the row on the window."""
    tasks = FakeAgentTaskClient()
    tasks.tasks_answer = [{"name": "research", "status": "running", "description": ""}]
    watch = FakeWatchClient(())
    app, client = dashboard_app(tasks=tasks, task_watch=watch)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "tasks")
        await wait_text(pilot, app, "research")
        await pilot.press("enter")
        await wait_for(
            pilot, lambda: isinstance(app.screen, WatchScreen), "the watch never opened"
        )
        await asyncio.wait_for(watch.watching.wait(), timeout=30)

        app._ask_approval("req-1", "sensitive", {"path": "/tmp/notes.md"})
        await wait_for(
            pilot,
            lambda: bool(list(app.screen.query(ApprovalPrompt))),
            "no row on the watch screen",
        )
        app.screen.dismiss(None)
        await wait_for(
            pilot,
            lambda: (
                not isinstance(app.screen, WatchScreen)
                and not app.dashboard.is_open
                and bool(list(app.screen.query(ApprovalPrompt)))
            ),
            "the row was not re-homed on the window",
        )
        assert app._approval is not None and app._approval.pending

        await pilot.press("n")
        await wait_for(pilot, lambda: app._approval is None, "the answer never left")

    assert client.answers == [("req-1", False)]


async def test_a_slow_source_does_not_hold_the_other_sections_hostage() -> None:
    """**Sections draw as their own reads land.**  One hanging server must not
    leave every other section on `loading…` until its timeout."""

    class SlowSchedule(FakeScheduleClient):
        def __init__(self) -> None:
            super().__init__()
            self.gate = asyncio.Event()

        async def tasks(self) -> list[dict[str, Any]]:
            await self.gate.wait()
            return await super().tasks()

    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    schedule = SlowSchedule()
    app, _unused = dashboard_app(client=client, schedule=schedule)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/small")

        schedule.gate.set()
        await wait_for(
            pilot,
            lambda: not app.dashboard._loading,
            "the sections never finished loading",
        )


async def test_a_refresh_reacquires_the_active_model_cursor() -> None:
    """A list that was missing its active model selects it again on refresh.

    The cursor started at `-1` (nothing to pick); storing that `-1` forever
    left the list without a cursor even after the model became available.
    """
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS
    app, _unused = dashboard_app(client=client, model="local/gone")
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "not one of these")

        client.models_answer = [
            {
                "ref": "local/gone",
                "provider": "local",
                "model": "gone",
                "name": "Gone",
                "marks": ["default"],
                "context_window": 0,
                "max_tokens": 0,
            },
            *MODEL_ROWS,
        ]
        await pilot.press("r")
        await wait_for(
            pilot,
            lambda: "not one of these" not in text_of(app),
            "the missing-model notice stayed after the refresh",
        )
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: client.switches == ["local/gone"],
            "the cursor did not open on the now-present active model",
        )


async def test_escape_closes_the_dashboard_while_an_action_is_in_flight() -> None:
    """Closing cancels the local wait instead of trapping the keys in the panel."""
    started = asyncio.Event()
    release = asyncio.Event()
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = MODEL_ROWS

    async def slow_switch(ref: str) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"default": ref, "previous": "local/big", "moved": 0}

    client.switch_model = slow_switch  # type: ignore[method-assign]
    app, _unused = dashboard_app(client=client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/small")
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), timeout=30)
        assert app.dashboard._busy

        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: not app.dashboard.is_open,
            "Esc could not close the panel while an action ran",
        )
        assert app.is_running
        assert app.dashboard._busy is False
        release.set()
        await pilot.pause()


async def test_escape_cancels_a_waiting_confirmation_before_closing() -> None:
    schedule = FakeScheduleClient()
    schedule.tasks_answer = [
        {
            "name": "daily",
            "cron": "0 9 * * *",
            "next_run": "2027-01-03T09:00:00",
            "enabled": True,
            "description": "",
        }
    ]
    app, _client = dashboard_app(schedule=schedule)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "schedule")
        await wait_text(pilot, app, "daily")
        await pilot.press("enter")
        await wait_text(pilot, app, "Run daily now?")

        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: "Run daily now?" not in text_of(app),
            "Esc did not cancel the confirmation",
        )
        assert app.dashboard.is_open
        assert schedule.run_nows == []

        await pilot.press("escape")
        await wait_for(
            pilot, lambda: not app.dashboard.is_open, "the second Esc did not close"
        )


async def test_overview_columns_line_up_in_chinese() -> None:
    """**Cell width, not code-point count.**  CJK labels occupy two cells each;
    `str.ljust` pads by code points and leaves every Chinese label short."""
    from rich.cells import cell_len

    from slife.libs.harness.i18n import set_language

    set_language("zh")
    try:
        app, _client = dashboard_app()
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause()
            await open_dashboard(pilot, app)
            await wait_text(pilot, app, "local/big")
            text = text_of(app)
    finally:
        set_language("en")

    def value_column(label: str) -> int:
        # Cursor marker (2 cells) then the row's ordinal ("1. ", 3 cells).
        line = next(ln for ln in text.splitlines() if ln[5:].startswith(label))
        idx = 5 + len(label)
        rest = line[idx:]
        stripped = rest.lstrip(" ")
        return cell_len(line[: idx + len(rest) - len(stripped)])

    columns = [
        value_column(label)
        for label in ("模型", "显示模式", "agent", "连接", "上下文", "工具", "服务器")
    ]
    assert len(set(columns)) == 1, f"columns misaligned: {columns}"


async def test_a_long_model_list_scrolls_to_keep_the_cursor_in_view() -> None:
    """The body is capped by the terminal, not by the list: the cursor stays visible."""
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = [
        {
            "ref": f"local/m{index}",
            "provider": "local",
            "model": f"m{index}",
            "name": f"m{index}",
            "marks": [],
            "context_window": 0,
            "max_tokens": 0,
        }
        for index in range(30)
    ]
    app, _unused = dashboard_app(client=client, model="local/m0")
    async with app.run_test(size=(100, 15)) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/m29")

        for _ in range(25):
            await pilot.press("down")
        await pilot.pause()
        await pilot.pause()
        body = app.dashboard
        assert body.scroll_y > 0, "the capped list did not scroll to follow the cursor"

        await pilot.press("home")
        await pilot.pause()
        await pilot.pause()
        assert body.scroll_y <= 2, "Home jumped back to the first row"


async def _assert_cursor_row_fully_visible(app: SlifeApp) -> None:
    """The cursor row's whole wrapped span is inside the visible body."""
    panel = app.dashboard
    static = panel.query_one("#dashboard-content", Static)
    starts, heights = panel._line_spans(static.content_size.width)
    logical = panel._row_lines[panel._cursor()]
    top = int(panel.scroll_y)
    visible = panel._page_height()
    assert starts[logical] >= top, (
        f"cursor row starts at visual line {starts[logical]}, above scroll {top}"
    )
    assert starts[logical] + heights[logical] <= top + visible, (
        f"cursor row ({starts[logical]}+{heights[logical]}) extends below "
        f"scroll {top} + {visible}"
    )


async def test_wrapped_tool_and_mcp_rows_scroll_with_the_cursor() -> None:
    """Clipped description previews still wrap at a narrow width; the scroll
    follows the row's visual span, not its logical line count, and paging
    leaves the docked tab bar out of the page height."""
    long_description = "A description long enough to wrap inside the dashboard " * 3
    hub = FakeHubClient()
    hub.catalogue_rows = [
        {
            "name": f"tool_{index:02d}",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": False,
            "description": long_description,
        }
        for index in range(24)
    ]
    hub.server_rows = [
        {
            "name": f"server_{index:02d}",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": long_description,
        }
        for index in range(10)
    ]
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=(70, 20)) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        for section, last in (("mcp", "server_09"), ("tools", "tool_23")):
            await goto(pilot, app, section)
            await wait_text(pilot, app, last)
            panel = app.dashboard
            static = panel.query_one("#dashboard-content", Static)
            starts, heights = panel._line_spans(static.content_size.width)
            assert heights[panel._row_lines[0]] >= 2, "the fixture did not wrap"
            assert panel._page_height() == panel.content_size.height - 1

            await pilot.press("pagedown")
            await pilot.pause()
            await pilot.pause()
            assert int(panel.scroll_y) == panel._page_height()

            for _ in range(8):
                await pilot.press("down")
                await pilot.pause()
                await pilot.pause()
                await _assert_cursor_row_fully_visible(app)
            assert panel.scroll_y > 0
            for _ in range(8):
                await pilot.press("up")
                await pilot.pause()
                await pilot.pause()
                await _assert_cursor_row_fully_visible(app)


async def test_clicking_tabs_and_rows_drives_the_dashboard() -> None:
    """The tab bar is docked and clickable even while the body scrolls, and a
    click on a row (or its wrapped continuation line) moves the cursor to it."""
    long_description = "A description long enough to wrap inside the dashboard " * 3
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": f"server_{index:02d}",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": long_description,
        }
        for index in range(4)
    ]
    hub.catalogue_rows = [
        {
            "name": f"tool_{index:02d}",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": False,
            "description": "Short description",
        }
        for index in range(20)
    ]
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=(100, 20)) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "local/big")
        panel = app.dashboard
        tabs = panel.query_one("#dashboard-tabs", Static)
        static = panel.query_one("#dashboard-content", Static)
        spans = {section: (start, end) for start, end, section in panel._tab_spans}

        start, end = spans["tools"]
        assert await pilot.click(tabs, offset=((start + end) // 2, 0))
        await pilot.pause()
        assert panel.section == "tools"
        await wait_text(pilot, app, "tool_19")

        for _ in range(6):
            await pilot.press("down")
        await pilot.pause()
        await pilot.pause()
        assert panel.scroll_y > 0
        assert tabs.region.y == panel.region.y + 1, "the tab bar scrolled away"

        # A tab stays clickable while the body is scrolled under it.
        start, end = spans["mcp"]
        assert await pilot.click(tabs, offset=((start + end) // 2, 0))
        await pilot.pause()
        assert panel.section == "mcp"
        await wait_text(pilot, app, "server_03")

        # Clicking the second visual line of a wrapped row selects that row,
        # and the footer names the clicked row's action.
        starts, heights = panel._line_spans(static.content_size.width)
        second = panel._row_lines[1]
        assert heights[second] >= 2, "the server row did not wrap"
        assert starts[second] + 1 < panel._page_height()
        assert await pilot.click(static, offset=(4, starts[second] + 1))
        await pilot.pause()
        assert panel._cursor() == 1
        assert "Enter disable" in text_of(app)

        # Clicking the border only takes the keys; it changes nothing.
        await pilot.click(panel, offset=(2, 0))
        await pilot.pause()
        assert panel.section == "mcp" and panel._cursor() == 1


async def test_every_section_numbers_its_rows() -> None:
    """Every displayed list numbers its rows from 1; the schedule numbers its
    tasks and recent runs as two separate lists, and peers are numbered too."""
    client = FakeAgentClient(lambda prompt, on_event: "ok")
    client.models_answer = [dict(row) for row in MODEL_ROWS]
    client.subagents_answer = [
        {"name": "scout", "role": "subagent", "model": ""},
        {"name": "researcher", "role": "subagent", "model": ""},
    ]
    client.async_tasks_answer = [
        {
            "task_id": "a1",
            "tool": "slow",
            "call_id": "c1",
            "status": "running",
            "subagent": "",
            "delivered": False,
        },
        {
            "task_id": "a2",
            "tool": "fast",
            "call_id": "c2",
            "status": "finished",
            "subagent": "",
            "delivered": True,
        },
    ]
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": "desk",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 2,
            "loaded": 1,
            "description": "",
        },
        {
            "name": "sleepy",
            "kind": "mcp",
            "transport": "http",
            "state": "off",
            "tools": 0,
            "loaded": 0,
            "description": "",
        },
        {
            "name": "registry",
            "kind": "rest",
            "transport": "http",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": "",
        },
    ]
    hub.catalogue_rows = [
        {"name": "calc", "category": "mcp", "source": "desk", "loaded": True},
        {"name": "search", "category": "mcp", "source": "desk", "loaded": False},
    ]
    tasks = FakeAgentTaskClient()
    tasks.tasks_answer = [
        {"name": "research", "status": "running", "description": ""},
        {"name": "done", "status": "finished", "description": ""},
    ]
    schedule = FakeScheduleClient()
    schedule.tasks_answer = [
        {"name": "daily", "cron": "0 9 * * *", "next_run": "", "enabled": True},
        {"name": "off", "cron": "0 0 * * *", "next_run": "", "enabled": False},
    ]
    schedule.runs_answer = [
        {"name": "daily", "due_at": "t1", "status": "missed", "error": "", "note": ""},
        {"name": "daily", "due_at": "t2", "status": "ran", "error": "", "note": ""},
    ]
    peer = FakePeerClient()
    peer.roster_answer = {
        "agent_name": "jack",
        "status": "online",
        "agents": [
            {"agent_name": "jack", "status": "online"},
            {"agent_name": "jill", "status": "online"},
            {"agent_name": "old", "status": "offline"},
        ],
        "error": "",
    }
    app, _unused = dashboard_app(
        client=client, hub=hub, tasks=tasks, schedule=schedule, peer=peer
    )
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await wait_text(pilot, app, "local/big")

        def numbered_lines() -> list[str]:
            found: list[str] = []
            for line in text_of(app).splitlines():
                if line[:2] not in ("▸ ", "  "):
                    continue
                number, dot, _rest = line[2:].lstrip().partition(".")
                if dot and number.isdigit():
                    found.append(line)
            return found

        def numbers() -> list[str]:
            return [line[2:].lstrip().split(".", 1)[0] for line in numbered_lines()]

        def row(name: str) -> str:
            for line in numbered_lines():
                if name in line:
                    return line
            raise AssertionError(f"no numbered row shows {name!r}")

        # Overview: all seven rows carry their position.
        assert numbers() == ["1", "2", "3", "4", "5", "6", "7"]
        assert row("local/big").startswith("▸ 1. model")
        assert row("classic mode").startswith("  2. display mode")

        await goto(pilot, app, "models")
        await wait_text(pilot, app, "local/small")
        assert numbers() == ["1", "2"]
        assert row("local/big").startswith("▸ 1. ") and "★" in row("local/big")
        assert row("local/small").startswith("  2. ")

        await goto(pilot, app, "mcp")
        await wait_text(pilot, app, "desk")
        assert numbers() == ["1", "2"]
        assert row("desk").startswith("▸ 1. ") and row("sleepy").startswith("  2. ")

        await goto(pilot, app, "rest")
        await wait_text(pilot, app, "registry")
        assert numbers() == ["1"]
        assert row("registry").startswith("▸ 1. ")

        await goto(pilot, app, "tools")
        await wait_text(pilot, app, "search")
        assert numbers() == ["1", "2"]
        assert row("calc").startswith("▸ 1. ") and row("search").startswith("  2. ")

        await goto(pilot, app, "subagents")
        await wait_text(pilot, app, "researcher")
        assert numbers() == ["1", "2"]
        assert row("scout").startswith("▸ 1. ") and row("researcher").startswith(
            "  2. "
        )

        await goto(pilot, app, "tasks")
        await wait_text(pilot, app, "research")
        assert numbers() == ["1", "2"]
        assert row("research").startswith("▸ 1. ") and row("done").startswith("  2. ")

        await goto(pilot, app, "async")
        await wait_text(pilot, app, "slow")
        assert numbers() == ["1", "2"]
        assert row("slow").startswith("▸ 1. ") and row("fast").startswith("  2. ")

        await goto(pilot, app, "schedule")
        await wait_text(pilot, app, "daily")
        assert numbers() == ["1", "2", "1", "2"]
        assert row("off").startswith("  2. ")
        assert row("missed").startswith("  1. ") and row("ran").startswith("  2. ")

        await goto(pilot, app, "peers")
        await wait_text(pilot, app, "jill")
        assert numbers() == ["1", "2", "3"]
        assert row("jack").startswith("▸ 1. ") and "jack(you)" in row("jack")
        assert row("jill").startswith("  2. ") and row("old").startswith("  3. ")


async def test_tools_mark_loaded_with_star_list_loaded_first_and_follow_toggled() -> (
    None
):
    """A `*` marks loaded tools (unloaded rows carry no mark), loaded tools
    come first while each group keeps the server's order, and after a
    load/unload the cursor follows the tool that moved."""

    class MutatingHub(FakeHubClient):
        async def unload_tool(self, name: str) -> dict[str, Any]:
            for row in self.catalogue_rows:
                if row["name"] == name:
                    row["loaded"] = False
            return {
                "unloaded": [name],
                "refused": [],
                "no_load_state": [],
                "unknown": [],
                "not_loaded": [],
            }

        async def load_tool(self, name: str) -> dict[str, Any]:
            for row in self.catalogue_rows:
                if row["name"] == name:
                    row["loaded"] = True
            return {"loaded": [name], "refused": [], "unloaded": []}

    hub = MutatingHub()
    hub.catalogue_rows = [
        {
            "name": name,
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": loaded,
            "description": "",
        }
        for name, loaded in (
            ("alpha", False),
            ("beta", True),
            ("gamma", False),
            ("delta", True),
        )
    ]
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        await goto(pilot, app, "tools")
        await wait_text(pilot, app, "gamma")

        def tool_rows() -> list[str]:
            return [
                line
                for line in text_of(app).splitlines()
                if line[:2] in ("▸ ", "  ")
                and line[2:].lstrip().partition(".")[2]
                and line[2:].lstrip().partition(".")[0].isdigit()
            ]

        lines = tool_rows()
        expected = [
            ("▸ 1. * ", "beta"),
            ("  2. * ", "delta"),
            ("  3.   ", "alpha"),
            ("  4.   ", "gamma"),
        ]
        assert len(lines) == len(expected), lines
        for line, (prefix, name) in zip(lines, expected, strict=True):
            assert line.startswith(prefix), line
            assert name in line, line

        # Unload the selected tool (beta): it moves into the unloaded group
        # and the cursor follows it there rather than staying on row 1.
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: hub.calls.count(("catalogue", None)) >= 2,
            "the catalogue was not re-read",
        )
        await wait_text(pilot, app, "unloaded beta")
        lines = tool_rows()
        expected_after = [
            ("  1. * ", "delta"),
            ("  2.   ", "alpha"),
            ("▸ 3.   ", "beta"),
            ("  4.   ", "gamma"),
        ]
        assert len(lines) == len(expected_after), lines
        for line, (prefix, name) in zip(lines, expected_after, strict=True):
            assert line.startswith(prefix), line
            assert name in line, line
        assert app.dashboard._cursor() == 2


async def test_long_descriptions_are_clipped_one_line_previews() -> None:
    """MCP/REST and catalogue descriptions can be many paragraphs long: the
    row shows a single-line preview with whitespace collapsed and an ellipsis
    when clipped, so a row never grows into a document."""
    first = "Fast summary of what this does."
    tail = "TAIL-MARKER-SHOULD-NOT-SHOW"
    long_description = (
        f"{first}\nSecond line\n\n" + "more explanation text " * 20 + tail
    )
    hub = FakeHubClient()
    hub.server_rows = [
        {
            "name": "desk",
            "kind": "mcp",
            "transport": "stdio",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": long_description,
        },
        {
            "name": "registry",
            "kind": "rest",
            "transport": "http",
            "state": "ready",
            "tools": 1,
            "loaded": 0,
            "description": long_description,
        },
    ]
    hub.catalogue_rows = [
        {
            "name": "calc",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": True,
            "description": long_description,
        },
        {
            "name": "search",
            "category": "mcp",
            "source": "desk",
            "status": "enabled",
            "loaded": False,
            "description": long_description,
        },
    ]
    app, _client = dashboard_app(hub=hub)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        await open_dashboard(pilot, app)
        panel = app.dashboard
        static = panel.query_one("#dashboard-content", Static)

        for section, names in (
            ("mcp", ("desk",)),
            ("rest", ("registry",)),
            ("tools", ("calc", "search")),
        ):
            await goto(pilot, app, section)
            await wait_text(pilot, app, names[0])
            text = text_of(app)
            assert tail not in text, f"{section} drew the whole description"
            starts, heights = panel._line_spans(static.content_size.width)
            for name in names:
                line = next(ln for ln in text.splitlines() if name in ln)
                assert first in line, line
                assert "Second line" in line, "newlines were not collapsed"
                assert line.rstrip().endswith("…"), line
                logical = next(
                    ln
                    for ln in panel._row_lines
                    if name in panel._text.plain.split("\n")[ln]  # type: ignore[union-attr]
                )
                assert heights[logical] <= 2, (
                    f"{name} wrapped to {heights[logical]} visual lines"
                )
