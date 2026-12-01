"""Reusable parameter-policy doubles shared by the interface tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from acessilia_toolbox.api.mcp import ToolboxMCPServer
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.provider import ProviderRegistry
from tests.fixtures.execution import MANIFEST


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
