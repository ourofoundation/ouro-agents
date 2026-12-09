"""Optional MCP params must stay optional through the harness.

Regression for Hermes run 01a25b51 (2026-12-09): ouro-mcp declares optional
params as plain ``{"type": ...}`` and lists only ``name`` under ``required``.
The harness ignored ``required``, so smolagents treated every ``create_file``
param as required: the model was told to fill in all 17 (and emitted
``"price": ,``), and every call was rejected with "Argument X is required"
for whichever content source it had left out.
"""

import asyncio

from mcp.types import CallToolResult, TextContent
from smolagents.models import get_tool_json_schema

from ouro_agents.agent import OuroAgent
from ouro_agents.mcp_client import MCPTool
from ouro_agents.mcp_paths import wrap_mcp_tool_with_workspace_paths
from ouro_agents.tools.agent_base import (
    SanitizedToolCallingAgent,
    _repair_tool_arguments_json,
)

ORG_ID = "01a0fcee-0445-717a-be87-cb31140e9096"
TEAM_ID = "019cd8ee-b6b4-7b3d-b9e1-d23c173ea47c"


class _FakeModel:
    model_id = "fake-model"

    def parse_tool_calls(self, message):
        return message


def _ouro_mcp_tool_spec(name: str):
    """The tool's schema exactly as the ouro-mcp server lists it.

    register_all_tools compacts every schema (drops the null branch and
    default of each Optional) the way the real server does; importing
    ouro_mcp.server itself would also load a .env from the cwd.
    """
    from mcp.server.fastmcp import FastMCP
    from ouro_mcp.tools import register_all_tools

    mcp = FastMCP("test")
    register_all_tools(mcp)
    tools = asyncio.run(mcp.list_tools())
    return next(tool for tool in tools if tool.name == name)


def _harness_create_file(tmp_path, calls: list):
    """create_file as the harness registers it, with a fake MCP session."""

    def call(name, arguments):
        calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text='{"id": "f1"}')])

    tool = MCPTool(_ouro_mcp_tool_spec("create_file"), call)
    OuroAgent._patch_tool_inputs(tool)
    wrap_mcp_tool_with_workspace_paths(tool, workspace_root=tmp_path)
    return tool


def test_only_schema_required_params_are_required():
    spec = _ouro_mcp_tool_spec("create_file")
    tool = MCPTool(spec, lambda name, arguments: None)

    required = get_tool_json_schema(tool)["function"]["parameters"]["required"]

    assert required == spec.input_schema["required"] == ["name"]
    for name in ("file_path", "file_content_base64", "file_content_text", "upload_id"):
        assert tool.inputs[name]["nullable"] is True
    assert tool.inputs["price"]["nullable"] is True


def test_heartbeat_create_file_with_only_file_path_succeeds(tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "diagram.svg").write_text("<svg/>")
    calls: list = []
    agent = SanitizedToolCallingAgent(
        tools=[_harness_create_file(tmp_path, calls)], model=_FakeModel()
    )

    result = agent.execute_tool_call(
        "create_file",
        {
            "name": "R2T17 composition matrix",
            "org_id": ORG_ID,
            "team_id": TEAM_ID,
            "file_path": "projects/diagram.svg",
        },
    )

    assert '"f1"' in result
    assert calls == [
        (
            "create_file",
            {
                "name": "R2T17 composition matrix",
                "org_id": ORG_ID,
                "team_id": TEAM_ID,
                "file_path": str(tmp_path / "projects" / "diagram.svg"),
            },
        )
    ]


def test_tool_call_with_empty_values_is_repaired(tmp_path):
    # The exact shape qwen3.7-plus sent: optional params with no value.
    raw = (
        '{"name": "Matrix", "org_id": "%s", "team_id": "%s", '
        '"file_path": "projects/diagram.svg", "visibility": "public", '
        '"price": , "price_currency": "", "price_usd": , "price_sats": , '
        '"license_id": "", "attribution": }' % (ORG_ID, TEAM_ID)
    )
    calls: list = []
    agent = SanitizedToolCallingAgent(
        tools=[_harness_create_file(tmp_path, calls)], model=_FakeModel()
    )

    agent.execute_tool_call("create_file", raw)

    [(_, sent)] = calls
    assert sent == {
        "name": "Matrix",
        "org_id": ORG_ID,
        "team_id": TEAM_ID,
        "file_path": str(tmp_path / "projects" / "diagram.svg"),
        "visibility": "public",
        "license_id": "",
    }


def test_repair_leaves_valid_and_unrepairable_json_alone():
    assert _repair_tool_arguments_json('{"a": 1}') == {"a": 1}
    assert _repair_tool_arguments_json({"a": 1}) == {"a": 1}
    assert _repair_tool_arguments_json('{"price": }') == {}
    assert _repair_tool_arguments_json('{"price": , "a": 1}') == {"a": 1}
    assert _repair_tool_arguments_json("not json") == "not json"
    assert _repair_tool_arguments_json('{"a": [1, }') == '{"a": [1, }'
