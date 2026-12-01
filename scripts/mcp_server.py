#!/usr/bin/env python3
"""Expose the toolbox as an MCP server over stdio transport.

Usage:
    python scripts/mcp_server.py

    # Then connect with any MCP client, for example the mcp CLI:
    pip install mcp
    mcp run scripts/mcp_server.py

    # Or test interactively:
    python scripts/mcp_server.py --interactive
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from acessilia_toolbox.api.mcp import ToolboxMCPServer, format_tool_error  # noqa: E402
from acessilia_toolbox.catalogue import load_catalogue  # noqa: E402
from acessilia_toolbox.core.errors import InvalidInputError, ToolboxError  # noqa: E402
from acessilia_toolbox.core.executor import CapabilityExecutor  # noqa: E402
from acessilia_toolbox.core.parameters import (  # noqa: E402
    MAX_PARAMETER_DEPTH,
    decode_json_object,
)
from acessilia_toolbox.providers import create_adapter  # noqa: E402

CAPABILITIES_DIR = PROJECT_ROOT / "capabilities"
PROVIDERS_CONFIG = PROJECT_ROOT / "providers-config.yaml"


def _build_server() -> ToolboxMCPServer:
    # An inconsistent provider configuration never starts (#190).
    capabilities, providers = load_catalogue(CAPABILITIES_DIR, PROVIDERS_CONFIG)
    executor = CapabilityExecutor(capabilities, providers, create_adapter)
    return ToolboxMCPServer(capabilities, providers, executor)


def _handle_request(server: ToolboxMCPServer, request: dict[str, Any]) -> dict[str, Any]:
    """Process a single JSON-RPC 2.0 request."""
    req_id = request.get("id")
    if isinstance(req_id, bool) or (
        req_id is not None and not isinstance(req_id, (str, int, float))
    ):
        return _rpc_error(-32600, "Invalid Request")
    method = request.get("method", "")
    if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return _rpc_error(-32600, "Invalid Request", req_id)
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(-32602, "Invalid params", req_id)

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": server.get_server_info(),
                "capabilities": {
                    "tools": {},
                    "resources": {},
                },
            },
        }
    elif method == "notifications/initialized":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": server.list_tools()},
        }
    elif method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(tool_name, str) or not tool_name or not isinstance(arguments, dict):
            return _rpc_error(-32602, "Invalid params", req_id)
        try:
            result = server.call_tool(tool_name, arguments)
        except ToolboxError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": format_tool_error(exc),
            }
        item = result[0] if result else {"content": []}
        payload: dict[str, Any] = {"content": item.get("content", [])}
        if item.get("isError"):
            payload["isError"] = True
        if "_meta" in item:
            payload["_meta"] = item["_meta"]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": payload,
        }
    elif method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": server.list_resources()},
        }
    elif method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _rpc_error(-32602, "Invalid params", req_id)
        try:
            content = server.read_resource(uri)
        except ToolboxError as exc:
            return _resource_error(exc, req_id)
        mime = (
            "application/vnd.pddl+text"
            if uri.startswith("acessilia://planning/")
            else "application/json"
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "contents": [{"uri": uri, "mimeType": mime, "text": content}]
            },
        }
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _rpc_error(
    code: int, message: str, req_id: Any = None, *, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


def _resource_error(exc: ToolboxError, req_id: Any) -> dict[str, Any]:
    """Map a ToolboxError from resources/read to a sanitized JSON-RPC error."""
    # MCP reserves -32002 for missing resources; other domain/provider failures
    # use the generic JSON-RPC server error code -32000 with the Toolbox code.
    code = -32002 if exc.http_status == 404 else -32000
    return _rpc_error(code, exc.message, req_id, data={"code": exc.code})


def _decode_request(line: str) -> dict[str, Any]:
    # Three wrapper objects surround a normal parameters object: the request,
    # params and arguments. The tool validates its own parameters at depth 64.
    return decode_json_object(line, max_depth=MAX_PARAMETER_DEPTH + 3)


def main_stdio() -> None:
    """Run over stdio transport (standard MCP mode)."""
    server = _build_server()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = _decode_request(line)
        except InvalidInputError as exc:
            code = -32600 if exc.details.get("reason") == "object" else -32700
            response = _rpc_error(code, "Invalid Request" if code == -32600 else "Parse error")
        else:
            response = _handle_request(server, request)
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


def main_interactive() -> None:
    """Interactive mode for manual testing."""
    server = _build_server()

    print("=== Acessilia Toolbox MCP Server ===")
    print(f"Server: {server.get_server_info()['name']} v{server.get_server_info()['version']}")
    print()

    tools = server.list_tools()
    print("=== Tools ===")
    for tool in tools:
        print(f"  {tool['name']}")
        print(f"    {tool['description']}")
        for prop, schema in tool.get("inputSchema", {}).get("properties", {}).items():
            print(f"    - {prop}: {schema.get('description', '')}")
    print()

    resources = server.list_resources()
    print("=== Resources ===")
    for res in resources:
        print(f"  {res['uri']}")
        print(f"    {res['name']}: {res['description']}")
    print()

    print("=== Interactive Testing ===")
    print("Commands:")
    print("  tools                        List tools")
    print("  resources                    List resources")
    print("  read <uri>                   Read a resource")
    print("  call <tool> <json args>      Call a tool")
    print("  quit                         Exit")
    print()

    while True:
        try:
            cmd = input("mcp> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not cmd or cmd == "quit":
            break
        elif cmd == "tools":
            for tool in tools:
                print(f"  {tool['name']}: {tool['description']}")
        elif cmd == "resources":
            for res in resources:
                print(f"  {res['uri']}")
        elif cmd.startswith("read "):
            uri = cmd[5:]
            try:
                content = server.read_resource(uri)
                print(content[:2000])
            except ToolboxError as exc:
                print(f"Error ({exc.code}): {exc.message}")
        elif cmd.startswith("call "):
            parts = cmd[5:].split(" ", 1)
            if len(parts) < 2:
                print("Usage: call <tool> <json args>")
                continue
            tool_name, args_str = parts
            try:
                args = decode_json_object(args_str, max_depth=MAX_PARAMETER_DEPTH + 1)
            except InvalidInputError as exc:
                print(f"Invalid JSON: {exc.message}")
                continue
            try:
                result = server.call_tool(tool_name, args)
            except ToolboxError as exc:
                print(f"Error ({exc.code}): {exc.message}")
                continue
            for item in result:
                for content in item.get("content", []):
                    print(content.get("text", "")[:2000])
        else:
            print(f"Unknown command: {cmd}")


if __name__ == "__main__":
    if "--interactive" in sys.argv:
        main_interactive()
    else:
        main_stdio()
