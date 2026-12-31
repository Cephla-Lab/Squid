"""The MCP bridge (mcp_microscope_server.py) that Launch Claude Code starts.

The bridge is a separate script, so nothing else in the application imports it. These tests make sure it still loads
with the installed ``mcp`` package, which once broke unnoticed when ``mcp`` 2.0 dropped the decorator API.

The bridge forwards each tool call to the core service's REST API and lists a fixed set of tools.
tests/control/test_mcp_bridge.py runs the tools against a real service; here the REST call is replaced, and the
tools are listed and called the way an MCP client does.
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import mcp.types

import mcp_microscope_server


def test_the_listed_tools_are_the_bridge_s_own():
    tools = asyncio.run(mcp_microscope_server.list_tools())

    assert [tool.name for tool in tools] == list(mcp_microscope_server._TOOLS)
    move_to = next(tool for tool in tools if tool.name == "microscope_move_to")
    assert move_to.inputSchema["properties"]["x_mm"] == {"type": "number"}


def test_a_tool_call_is_forwarded_to_the_core_service():
    reply = {"position": {"x_mm": 1.0, "y_mm": 0.0, "z_mm": 0.0}}
    with patch.object(mcp_microscope_server, "_call", AsyncMock(return_value=reply)) as call:
        content = asyncio.run(mcp_microscope_server.call_tool("microscope_move_to", {"x_mm": 1.0}))

    assert call.await_args.args[1:] == (
        "POST",
        "/v1/motion/move",
        {"mode": "absolute", "block_until_complete": True, "x": 1.0},
    )
    assert json.loads(content[0].text) == reply


def test_every_list_parameter_says_what_it_holds():
    # Some agent clients refuse a tool whose list parameter does not say what the list holds.
    lists = {
        (tool.name, name): parameter
        for tool in mcp_microscope_server.tool_definitions()
        for name, parameter in tool.inputSchema["properties"].items()
        if parameter.get("type") == "array"
    }

    assert lists[("microscope_run_acquisition", "channels")] == {"type": "array", "items": {"type": "string"}}
    assert all("items" in parameter for parameter in lists.values()), lists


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
    sent = []

    async def rest_call(client, method, path, body=None, timeout=None):
        sent.append((method, path, body))
        return {"job_id": "0123456789ab"}

    with patch.object(mcp_microscope_server, "_call", side_effect=rest_call):
        accepted = _call_as_a_client_does("microscope_run_acquisition", {"wells": "A1", "channels": ["BF"]})
        refused = _call_as_a_client_does("microscope_run_acquisition", {"wells": "A1", "channels": [488]})

    assert not accepted.isError
    assert refused.isError and "488" in refused.content[0].text
    assert sent == [("POST", "/v1/acquisitions", {"grid": {"wells": "A1", "channels": ["BF"]}})]
