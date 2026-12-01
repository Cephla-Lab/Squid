"""The MCP bridge (mcp_microscope_server.py) that Launch Claude Code starts.

The bridge is a separate script, so nothing else in the suite imports it. These tests make sure it still loads
with the installed ``mcp`` package, which once broke unnoticed when ``mcp`` 2.0 dropped the decorator API.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import mcp.types

import mcp_microscope_server
from control.microscope_control_server import MicroscopeControlServer

_SCHEMAS = {
    "get_schemas": {"description": "Not a tool", "parameters": {}, "required": []},
    "move_to": {
        "description": "Move stage to absolute XYZ position in millimeters.",
        "parameters": {"x_mm": {"type": "number", "description": "Target X"}},
        "required": [],
    },
}


def test_tools_are_the_control_server_commands():
    with patch.object(
        mcp_microscope_server, "send_command", return_value={"success": True, "result": {"schemas": _SCHEMAS}}
    ):
        tools = asyncio.run(mcp_microscope_server.list_tools())

    assert [tool.name for tool in tools] == ["microscope_move_to"]
    assert tools[0].inputSchema["properties"]["x_mm"] == {"type": "number", "description": "Target X"}


def test_a_tool_call_is_forwarded_as_its_command():
    reply = {"success": True, "result": {"moved_to": {"x_mm": 1.0}}}
    with patch.object(mcp_microscope_server, "send_command", return_value=reply) as send:
        content = asyncio.run(mcp_microscope_server.call_tool("microscope_move_to", {"x_mm": 1.0}))

    assert send.call_args.args[:2] == ("move_to", {"x_mm": 1.0})
    assert json.loads(content[0].text) == {"moved_to": {"x_mm": 1.0}}


def test_a_list_parameter_keeps_the_type_of_its_items():
    # Some agent clients refuse a tool whose list parameter does not say what the list holds.
    schema = {
        "description": "Run an acquisition.",
        "parameters": {
            "channels": {"type": "array", "items": {"type": "string"}, "description": "Channel names"},
            "wells": {"type": "string"},
        },
        "required": ["wells", "channels"],
    }

    tool = mcp_microscope_server.schema_to_mcp_tool("run_acquisition", schema)

    assert tool.inputSchema["properties"] == {
        "channels": {"type": "array", "items": {"type": "string"}, "description": "Channel names"},
        "wells": {"type": "string"},
    }


def _control_server_schemas() -> dict:
    """What a real control server answers to ``get_schemas``, after the trip through JSON that the TCP link makes."""
    answer = MicroscopeControlServer(microscope=MagicMock())._cmd_get_schemas()
    return json.loads(json.dumps(answer))["schemas"]


def test_a_tool_says_all_that_the_control_server_says_about_each_parameter():
    # The bridge copies a parameter key by key. A key that the control server starts to send and the bridge
    # does not copy fails here, instead of being dropped unnoticed as ``items`` was.
    for command, schema in _control_server_schemas().items():
        tool = mcp_microscope_server.schema_to_mcp_tool(command, schema)

        assert tool.inputSchema["properties"] == schema["parameters"], command
        assert tool.inputSchema["required"] == schema["required"], command


def _call_as_a_client_does(name: str, arguments: dict) -> mcp.types.CallToolResult:
    """List the tools, then call one, through the handlers that the bridge registers with the ``mcp`` package.

    That package checks the arguments against the listed tool before the bridge's own ``call_tool`` runs.
    """
    handlers = mcp_microscope_server.app.request_handlers

    async def client():
        await handlers[mcp.types.ListToolsRequest](mcp.types.ListToolsRequest(method="tools/list"))
        call = mcp.types.CallToolRequest(
            method="tools/call", params=mcp.types.CallToolRequestParams(name=name, arguments=arguments)
        )
        return (await handlers[mcp.types.CallToolRequest](call)).root

    return asyncio.run(client())


def test_a_list_of_the_wrong_kind_is_refused_before_it_reaches_the_microscope():
    schemas = _control_server_schemas()
    sent = []

    def send_command(command, params=None, **_):
        if command == "get_schemas":
            return {"success": True, "result": {"schemas": schemas}}
        sent.append((command, params))
        return {"success": True, "result": {}}

    with patch.object(mcp_microscope_server, "send_command", side_effect=send_command):
        accepted = _call_as_a_client_does("microscope_run_acquisition", {"wells": "A1", "channels": ["BF"]})
        refused = _call_as_a_client_does("microscope_run_acquisition", {"wells": "A1", "channels": [488]})

    assert not accepted.isError
    assert refused.isError and "488" in refused.content[0].text
    assert sent == [("run_acquisition", {"wells": "A1", "channels": ["BF"]})]
