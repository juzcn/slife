"""Every built-in model tool's schema, measured as the model receives it.

One test builds the built-in plugin servers with the default configuration and
inspects every tool marked for the model, plus the four toolhub descriptors.
It pins the cross-cutting contracts the audit found:

* every tool has a description and every top-level parameter has one;
* the model's description budget (a single tool and the whole catalogue);
* the `Returns:` block FastMCP strips reaches a model-facing description;
* time bounds document the shared `BOUND_GRAMMAR`;
* relative-path descriptions name the directory they are resolved against.
"""

from __future__ import annotations

import pytest

from slife.helpers.timeutil import BOUND_GRAMMAR
from slife.libs.host.config import default_config
from slife.libs.plugin.audience import for_the_model

pytestmark = pytest.mark.unit

#: The description budget for one tool, after its `Returns:` block is shown.
MAX_TOOL_DESCRIPTION = 1_500
#: The description budget for every model-facing built-in tool together.
MAX_TOTAL_DESCRIPTIONS = 60_000


async def _builtin_tools() -> dict[str, dict]:
    """Every model-facing built-in tool: `{name: {description, parameters}}`."""
    from slife.libs.host.config import LOCAL
    from slife.plugins.a2a.server import build_server as a2a_server
    from slife.plugins.a2ui.server import build_server as a2ui_server
    from slife.plugins.agent.server import build_server as agent_server
    from slife.plugins.agent_task.server import build_server as agent_task_server
    from slife.plugins.cabinet.server import build_server as cabinet_server
    from slife.plugins.cli.server import build_server as cli_server
    from slife.plugins.context.server import build_server as context_server
    from slife.plugins.file_tunnel.server import build_server as file_tunnel_server
    from slife.plugins.jobs.server import build_server as jobs_server
    from slife.plugins.mcp_tools.server import build_server as mcp_tools_server
    from slife.plugins.media.server import build_server as media_server
    from slife.plugins.restapi.server import build_server as restapi_server
    from slife.plugins.schedule.server import build_server as schedule_server
    from slife.plugins.skills.server import build_server as skills_server
    from slife.plugins.wechat.server import build_server as wechat_server

    config = default_config()
    servers = (
        a2ui_server(config),
        agent_server(config),
        agent_task_server(config),
        cabinet_server(config),
        cli_server(config),
        context_server(config),
        file_tunnel_server(config),
        jobs_server(config),
        mcp_tools_server(config),
        media_server(config),
        restapi_server(config),
        schedule_server(polling=False, source=lambda: config),
        skills_server(config),
        wechat_server(config),
        a2a_server(source=lambda: config, connecting=False),
        a2a_server(net=LOCAL, source=lambda: config, connecting=False),
    )
    found: dict[str, dict] = {}
    for mcp in servers:
        for tool in await mcp.list_tools():
            if for_the_model(tool.meta):
                found[tool.name] = {
                    "description": tool.description,
                    "parameters": tool.parameters,
                }

    from slife.libs.tool_load.kinds.autoload_unload.tools import TOOLS
    from slife.plugins.toolhub.server import (
        TOOL_LIST_DESCRIPTION,
        TOOL_LIST_PARAMETERS,
        TOOL_SEARCH_DESCRIPTION,
        TOOL_SEARCH_PARAMETERS,
    )

    found["tool_search"] = {
        "description": TOOL_SEARCH_DESCRIPTION,
        "parameters": TOOL_SEARCH_PARAMETERS,
    }
    found["tool_list"] = {
        "description": TOOL_LIST_DESCRIPTION,
        "parameters": TOOL_LIST_PARAMETERS,
    }
    for one in TOOLS:
        found[one.name] = {
            "description": one.description,
            "parameters": dict(one.parameters),
        }
    return found


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.asyncio
async def test_every_model_tool_is_described_and_bounded() -> None:
    """Descriptions and parameter descriptions exist, and prompt text is bounded."""
    tools = await _builtin_tools()
    assert len(tools) == 130, f"expected the 130 built-in model tools, got {len(tools)}"

    total = 0
    for name, tool in tools.items():
        description = tool["description"] or ""
        assert description.strip(), name
        assert len(description) <= MAX_TOOL_DESCRIPTION, (name, len(description))
        total += len(description)

        for argument, schema in (tool["parameters"].get("properties") or {}).items():
            assert schema.get("description"), f"{name}.{argument} has no description"

    assert total <= MAX_TOTAL_DESCRIPTIONS, total


@pytest.mark.asyncio
async def test_representative_returns_blocks_are_visible_to_the_model() -> None:
    """FastMCP strips `Returns:`; the model-facing description carries it back."""
    tools = await _builtin_tools()

    for name, fields in {
        "message_search": ("`results`", "`confidence`"),
        "message_read": ("`message_id`", "`what_model`"),
        "cabinet_search": ("`matched_in`", "`similarity`"),
        "note_list": ("`entries`",),
        "file_read": ("`text`", "`next`"),
        "wechat_check_status": ("`peer_wechat_id`", "`context_token`"),
    }.items():
        description = tools[name]["description"] or ""
        for field in fields:
            assert field in description, (name, field)


@pytest.mark.asyncio
async def test_every_time_bound_documents_the_shared_grammar() -> None:
    """Each model-facing `since`/`until` carries the one bound grammar."""
    tools = await _builtin_tools()
    seen = 0
    for name, tool in tools.items():
        for argument, schema in (tool["parameters"].get("properties") or {}).items():
            if argument not in ("since", "until"):
                continue
            seen += 1
            assert _flat(BOUND_GRAMMAR) in _flat(schema.get("description") or ""), (
                f"{name}.{argument}"
            )
    assert seen >= 14, seen


@pytest.mark.asyncio
async def test_relative_path_descriptions_name_their_base() -> None:
    """The two bases — data directory and conversation work directory — are named."""
    tools = await _builtin_tools()

    for name, field in (
        ("file_save", "paths"),
        ("attach_image", "sources"),
        ("expose_local_file", "path"),
    ):
        description = tools[name]["parameters"]["properties"][field]["description"]
        assert "data directory" in _flat(description), (name, field)

    for field in ("image", "file"):
        description = _flat(
            tools["wechat_send_message"]["parameters"]["properties"][field][
                "description"
            ]
        )
        assert "data directory" in description
        assert "work directory" in description

    for name, fields in {
        "generate_image": ("image", "output"),
        "generate_video": ("image", "output"),
        "text_to_speech": ("input", "output"),
        "transcribe_audio": ("input", "output"),
    }.items():
        for field in fields:
            description = _flat(
                tools[name]["parameters"]["properties"][field]["description"]
            )
            assert "work directory" in description, (name, field)
