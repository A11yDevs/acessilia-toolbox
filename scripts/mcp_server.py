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
import logging
import math
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from acessilia_toolbox.api.mcp import (  # noqa: E402
    TOOLBOX_PREFIX,
    ToolboxMCPServer,
    format_tool_error,
    public_error_message,
)
from acessilia_toolbox.catalogue import load_catalogue  # noqa: E402
from acessilia_toolbox.core.errors import (  # noqa: E402
    CapabilityNotFoundError,
    InvalidInputError,
    ToolboxError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor  # noqa: E402
from acessilia_toolbox.core.parameters import (  # noqa: E402
    MAX_PARAMETER_DEPTH,
    decode_json_object,
)
from acessilia_toolbox.providers import create_adapter  # noqa: E402

LOG = logging.getLogger(__name__)

CAPABILITIES_DIR = PROJECT_ROOT / "capabilities"
PROVIDERS_CONFIG = PROJECT_ROOT / "providers-config.yaml"
CAPABILITY_RESOURCE_PREFIX = f"{TOOLBOX_PREFIX}planning/capabilities/"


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
        # Forward the documented MCP 2024-11-05 tool-result fields emitted by
        # ToolboxMCPServer (content, optional isError and _meta). Error results
        # intentionally omit structuredContent per proposed ADR-0027.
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
            return _resource_error(exc, req_id, uri=uri)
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


def _resource_error(exc: ToolboxError, req_id: Any, *, uri: str) -> dict[str, Any]:
    """Map a ToolboxError from resources/read to a sanitized JSON-RPC error.

    Only an unknown capability planning URI maps to MCP ``-32002`` (resource
    not found under protocol revision ``2024-11-05``). Operational failures
    while generating content for an existing resource (including 404 errors
    from a downstream provider while building ``acessilia://datasets``) map to
    ``-32000`` so clients do not mistake a transient/domain error for an
    absent MCP resource.
    """
    is_missing_capability_resource = isinstance(exc, CapabilityNotFoundError) and uri.startswith(
        CAPABILITY_RESOURCE_PREFIX
    )
    code = -32002 if is_missing_capability_resource else -32000
    return _rpc_error(code, public_error_message(exc), req_id, data={"code": exc.code})


def _valid_request_id(request: dict[str, Any]) -> Any:
    req_id = request.get("id")
    if isinstance(req_id, bool) or (
        req_id is not None and not isinstance(req_id, (str, int, float))
    ):
        return None
    return req_id


def _recover_request_id(line: str) -> Any:
    """Best-effort id recovery for an envelope the strict policy alone refused.

    The strict decoder discards its partially built object on any policy
    rejection, so a shallow, valid id sitting next to a deeply nested or
    duplicated field would otherwise be lost. A lenient standard-library parse
    of the same text recovers it when the JSON itself was never ambiguous.
    The id itself still has to be a value this server could legitimately echo
    back: a non-finite number or unencodable string id is exactly the kind of
    value this policy refuses elsewhere, so it becomes null here too, even if
    recoverable from the lenient parse.
    """
    try:
        parsed = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    req_id = _valid_request_id(parsed)
    if isinstance(req_id, float) and not math.isfinite(req_id):
        return None
    if isinstance(req_id, str):
        try:
            req_id.encode("utf-8")
        except UnicodeEncodeError:
            return None
    return req_id


def _decode_error_response(exc: InvalidInputError, line: str) -> dict[str, Any]:
    """Classify a stdio envelope decode failure into a stable JSON-RPC error.

    Three disjoint categories: a JSON syntax failure (-32700, never parsed,
    id always null), an invalid request shape (-32600, decoded to something
    other than an object, id always null) and a policy refusal of an envelope
    that otherwise decodes as plain JSON (-32001, this server's own reserved
    range) -- duplicate keys, non-finite numbers, invalid Unicode, excessive
    nesting/traversal, an oversized encoded payload or a decoder limit. The
    last category is distinct from -32602 "Invalid params", which stays
    reserved for a successfully decoded envelope dispatched to a known method
    with badly shaped RPC parameters.

    Only reasons other than "bytes" attempt id recovery, since the envelope
    text itself was never ambiguous JSON for them. "bytes" means the line
    already failed ``decode_json_object``'s own encoded-length check, which
    exists precisely so an oversized line is never handed to a JSON parser;
    re-parsing it here to recover an id would defeat that guard for the one
    input this server cannot afford to parse twice.
    """
    reason = exc.details.get("reason")
    if reason == "syntax":
        return _rpc_error(-32700, "Parse error")
    if reason == "object":
        return _rpc_error(-32600, "Invalid Request")
    if reason == "bytes":
        return _rpc_error(-32001, "Envelope rejected by parameter policy", data={"reason": reason})
    return _rpc_error(
        -32001, "Envelope rejected by parameter policy",
        _recover_request_id(line), data={"reason": reason},
    )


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
        request: dict[str, Any] | None = None
        try:
            try:
                request = _decode_request(line)
            except InvalidInputError as exc:
                response = _decode_error_response(exc, line)
            else:
                response = _handle_request(server, request)
            serialized = json.dumps(response)
        except Exception:
            # Per-request containment at the stdio transport boundary: log
            # the unexpected traceback (stderr) and return sanitized -32603
            # instead of killing the server process. Covers non-JSON response
            # serialization failures, unexpected errors from _handle_request,
            # and an unexpected failure while classifying an InvalidInputError
            # (for example id recovery raising something other than the
            # ValueError/RecursionError it already handles). Direct Python
            # callers of ToolboxMCPServer still receive the raw exception.
            LOG.exception("unexpected error handling MCP stdio request")
            req_id = _valid_request_id(request) if request is not None else None
            serialized = json.dumps(_rpc_error(-32603, "Internal error", req_id))
        sys.stdout.write(serialized + "\n")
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
                print(f"Error ({exc.code}): {public_error_message(exc)}")
            except Exception:
                LOG.exception("unexpected error reading MCP resource interactively")
                print("Internal error (see stderr logs)")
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
                print(f"Error ({exc.code}): {public_error_message(exc)}")
                continue
            except Exception:
                LOG.exception("unexpected error calling MCP tool interactively")
                print("Internal error (see stderr logs)")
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
