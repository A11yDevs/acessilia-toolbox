"""Controlled MCP stdio, interactive and direct errors for #228 and #242."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import mcp_server
from tests.fixtures.parameters import recording_mcp

from acessilia_toolbox.api.mcp import MCP_ERROR_META_KEY, ToolboxMCPServer
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    CapabilityNotFoundError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry

ROOT = Path(__file__).resolve().parents[2]


def _exchange(
    monkeypatch: pytest.MonkeyPatch, lines: list[str], server: ToolboxMCPServer
) -> list[dict[str, Any]]:
    monkeypatch.setattr(mcp_server, "_build_server", lambda: server)
    monkeypatch.setattr(mcp_server.sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    output = io.StringIO()
    monkeypatch.setattr(mcp_server.sys, "stdout", output)
    mcp_server.main_stdio()
    return [json.loads(line) for line in output.getvalue().splitlines()]


@pytest.mark.parametrize("req_id", [1, "req-unknown-tool", None])
def test_unknown_tool_returns_controlled_tool_error_and_continues_stdio(
    monkeypatch: pytest.MonkeyPatch, req_id: Any
) -> None:
    server, calls = recording_mcp("dataset.describe")
    unknown = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": "missing_tool", "arguments": {}},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    first, second = _exchange(monkeypatch, [unknown, follow_up], server)

    assert first["jsonrpc"] == "2.0"
    assert first["id"] == req_id
    assert "error" not in first
    assert first["result"]["isError"] is True
    assert first["result"]["content"] == [
        {"type": "text", "text": "Error: unknown MCP tool missing_tool"}
    ]
    assert first["result"]["_meta"] == {
        MCP_ERROR_META_KEY: {
            "code": "capability_not_found",
            "message": "unknown MCP tool missing_tool",
        }
    }
    assert second == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"tools": server.list_tools()},
    }
    assert calls == []


@pytest.mark.parametrize("req_id", [1, "req-unknown-resource", None])
def test_unknown_capability_resource_returns_jsonrpc_error_and_continues_stdio(
    monkeypatch: pytest.MonkeyPatch, req_id: Any
) -> None:
    server, _ = recording_mcp("dataset.describe")
    unknown = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "resources/read",
            "params": {"uri": "acessilia://planning/capabilities/missing"},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    first, second = _exchange(monkeypatch, [unknown, follow_up], server)

    assert first == {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": -32002,
            "message": "unknown capability missing",
            "data": {"code": "capability_not_found"},
        },
    }
    assert second["id"] == 2
    assert "tools" in second["result"]


def test_resource_provider_error_is_sanitized_and_continues_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.list"])]
    )

    def failing_execute(*args: Any, **kwargs: Any) -> Any:
        raise ProviderUnavailableError(
            "dataset backend unavailable",
            endpoint="http://internal-secret:9000",
            token="PRIVATE_TOKEN",
        )

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=failing_execute))  # type: ignore[arg-type]
    read_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "datasets-1",
            "method": "resources/read",
            "params": {"uri": "acessilia://datasets"},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "resources/list"})

    first, second = _exchange(monkeypatch, [read_req, follow_up], server)

    assert first == {
        "jsonrpc": "2.0",
        "id": "datasets-1",
        "error": {
            "code": -32000,
            "message": "dataset backend unavailable",
            "data": {"code": "provider_unavailable"},
        },
    }
    serialized = json.dumps(first)
    assert "PRIVATE_TOKEN" not in serialized
    assert "internal-secret" not in serialized
    assert second["id"] == 9
    assert "resources" in second["result"]


def test_tool_provider_error_omits_sensitive_details_and_sets_is_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capabilities = CapabilityRegistry(
        [CapabilityRegistry.from_directory(ROOT / "capabilities").get("dataset.describe")]
    )
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.describe"])]
    )

    def failing_execute(*args: Any, **kwargs: Any) -> Any:
        raise ProviderUnavailableError(
            "upstream unavailable",
            endpoint="http://internal-secret:9000",
            api_key="SECRET_KEY",
        )

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=failing_execute))  # type: ignore[arg-type]
    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "dataset_describe", "arguments": {"dataset_id": "x"}},
        }
    )

    [response] = _exchange(monkeypatch, [req], server)

    assert response["id"] == 11
    assert response["result"]["isError"] is True
    assert response["result"]["content"] == [
        {"type": "text", "text": "Error: upstream unavailable"}
    ]
    assert response["result"]["_meta"] == {
        MCP_ERROR_META_KEY: {
            "code": "provider_unavailable",
            "message": "upstream unavailable",
        }
    }
    serialized = json.dumps(response)
    assert "SECRET_KEY" not in serialized
    assert "internal-secret" not in serialized


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("tools/call", {}),
        ("tools/call", {"name": ""}),
        ("tools/call", {"name": 123, "arguments": {}}),
        ("resources/read", {}),
        ("resources/read", {"uri": ""}),
        ("resources/read", {"uri": 42}),
    ],
)
def test_missing_or_empty_rpc_params_stay_distinct_from_domain_errors(
    monkeypatch: pytest.MonkeyPatch, method: str, params: dict[str, Any]
) -> None:
    server, _ = recording_mcp("dataset.describe")
    bad = json.dumps({"jsonrpc": "2.0", "id": "shape-1", "method": method, "params": params})
    good = json.dumps({"jsonrpc": "2.0", "id": "ok-2", "method": "tools/list"})

    first, second = _exchange(monkeypatch, [bad, good], server)

    assert first == {
        "jsonrpc": "2.0",
        "id": "shape-1",
        "error": {"code": -32602, "message": "Invalid params"},
    }
    assert second["id"] == "ok-2"


def test_unknown_non_capability_resource_preserves_existing_text_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _ = recording_mcp("dataset.describe")
    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "acessilia://unknown"},
        }
    )

    [response] = _exchange(monkeypatch, [req], server)

    assert response["id"] == 5
    assert response["result"]["contents"][0]["text"] == "Unknown resource: acessilia://unknown"


def test_direct_boundaries_still_raise_capability_not_found() -> None:
    server, _ = recording_mcp("dataset.describe")

    with pytest.raises(CapabilityNotFoundError, match="unknown MCP tool missing_tool"):
        server.call_tool("missing_tool", {})

    with pytest.raises(CapabilityNotFoundError, match="unknown capability missing"):
        server.read_resource("acessilia://planning/capabilities/missing")


def test_file_tool_invalid_controls_and_unreadable_path_return_controlled_error(
    tmp_path: Path,
) -> None:
    server, calls = recording_mcp("document.export.docx")

    bad_file = server.call_tool("document_export_docx", {"file": ["not-a-str"]})
    assert bad_file[0]["isError"] is True
    assert bad_file[0]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"

    nul_file = server.call_tool("document_export_docx", {"file": "bad\x00path.pdf"})
    assert nul_file[0]["isError"] is True
    assert nul_file[0]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"

    bad_flag = server.call_tool(
        "document_export_docx", {"file": str(tmp_path), "no_cache": "yes"}
    )
    assert bad_flag[0]["isError"] is True
    assert bad_flag[0]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"

    # Passing a directory triggers OSError on Path.read_bytes().
    unreadable = server.call_tool("document_export_docx", {"file": str(tmp_path)})
    assert unreadable[0]["isError"] is True
    assert unreadable[0]["content"] == [{"type": "text", "text": "Error: file could not be read"}]
    assert unreadable[0]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"
    assert str(tmp_path) not in unreadable[0]["content"][0]["text"]
    assert calls == []


def test_programming_errors_are_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    capabilities = CapabilityRegistry(
        [CapabilityRegistry.from_directory(ROOT / "capabilities").get("dataset.describe")]
    )
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.describe"])]
    )

    def buggy_execute(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("unexpected programming bug")

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=buggy_execute))  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="unexpected programming bug"):
        server.call_tool("dataset_describe", {"dataset_id": "x"})

    line = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "dataset_describe", "arguments": {"dataset_id": "x"}},
        }
    )
    with pytest.raises(RuntimeError, match="unexpected programming bug"):
        _exchange(monkeypatch, [line], server)


def test_interactive_mode_handles_unknown_tool_and_resource_and_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server, calls = recording_mcp("dataset.describe")
    commands = iter(
        [
            "call missing_tool {}",
            "read acessilia://planning/capabilities/missing",
            'call dataset_describe {"parameters":{"dataset_id":"ok"}}',
            "quit",
        ]
    )
    monkeypatch.setattr(mcp_server, "_build_server", lambda: server)
    monkeypatch.setattr("builtins.input", lambda _prompt: next(commands))

    mcp_server.main_interactive()

    out = capsys.readouterr().out
    assert "Error (capability_not_found): unknown MCP tool missing_tool" in out
    assert "Error (capability_not_found): unknown capability missing" in out
    assert calls == [{"dataset_id": "ok"}]
