"""Reusable parameter-policy doubles shared by the interface tests."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from scripts import mcp_server

from acessilia_toolbox.api.mcp import ToolboxMCPServer
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.provider import ProviderRegistry
from tests.fixtures.execution import MANIFEST


def exchange_stdio(
    monkeypatch: Any, lines: list[str], server: Any = None
) -> list[dict[str, Any]]:
    """Run ``scripts.mcp_server.main_stdio`` over synthetic stdin lines."""
    target = server or Mock(list_tools=Mock(return_value=[]))
    monkeypatch.setattr(mcp_server, "_build_server", lambda: target)
    monkeypatch.setattr(mcp_server.sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    output = io.StringIO()
    monkeypatch.setattr(mcp_server.sys, "stdout", output)
    mcp_server.main_stdio()
    return [json.loads(line) for line in output.getvalue().splitlines()]


def nested(depth: int) -> dict[str, Any]:
    """A parameter object whose deepest container is ``depth`` levels down."""
    value: Any = 0
    for index in range(depth - 1):
        value = [value] if index % 2 else {"child": value}
    return {"x": value}


def recording_mcp(capability: str) -> tuple[ToolboxMCPServer, list[Any]]:
    """An MCP server that records the parameters the executor receives."""
    calls: list[Any] = []

    def execute(*args: Any, **kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs["parameters"])
        return SimpleNamespace(document={"ok": True})

    manifest = CapabilityManifest.model_validate({**MANIFEST, "id": capability})
    server = ToolboxMCPServer(
        CapabilityRegistry([manifest]),
        ProviderRegistry(),
        SimpleNamespace(execute=execute),
    )
    return server, calls
