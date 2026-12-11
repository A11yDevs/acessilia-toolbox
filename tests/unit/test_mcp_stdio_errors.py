"""Controlled MCP stdio, interactive, direct and adapter errors for #228 and #242."""

from __future__ import annotations

import errno
import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fitz
import httpx
import pytest
from scripts import mcp_server
from tests.fixtures.parameters import exchange_stdio, recording_mcp

from acessilia_toolbox.api.mcp import MCP_ERROR_META_KEY, ToolboxMCPServer
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    CapabilityNotFoundError,
    DatasetNotFoundError,
    InvalidInputError,
    ProviderExecutionError,
    ProviderNotFoundError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.math_speech import MathSpeechProvider
from acessilia_toolbox.providers.pymupdf_pdf import PyMuPDFProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

ROOT = Path(__file__).resolve().parents[2]


def _real_local_mcp_server(store_root: Path | None = None) -> ToolboxMCPServer:
    """Real CapabilityExecutor + real in-process adapters, with no network."""
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry(
        [
            ProviderDescriptor(
                id="pymupdf-pdf",
                # The deployment serves every published version: pdf.render@3
                # requires 1.25+, and the MCP tool runs the latest version.
                version="1.25",
                transport="in_process",
                capabilities=["pdf.split", "pdf.render", "document.text.spans"],
                media_types=["application/pdf", "image/png", "image/jpeg"],
            ),
            ProviderDescriptor(
                id="pure-text",
                version="1.0.0",
                transport="in_process",
                capabilities=["text.postprocess"],
                media_types=["application/json"],
            ),
            ProviderDescriptor(
                id="pure-accessibility",
                version="1.0.0",
                transport="in_process",
                capabilities=["accessibility.mark"],
                media_types=["application/json"],
            ),
        ]
    )
    store = FilesystemArtifactStore(store_root) if store_root is not None else None
    executor = CapabilityExecutor(capabilities, providers, create_adapter, store=store)
    return ToolboxMCPServer(capabilities, providers, executor)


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

    first, second = exchange_stdio(monkeypatch, [unknown, follow_up], server)

    assert first["jsonrpc"] == "2.0"
    assert first["id"] == req_id
    assert "error" not in first
    assert "structuredContent" not in first["result"]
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

    first, second = exchange_stdio(monkeypatch, [unknown, follow_up], server)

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


@pytest.mark.parametrize(
    ("tool_name", "filename", "media_type", "raw_bytes"),
    [
        ("pdf_split", "corrupt.pdf", "application/pdf", b"not a valid pdf"),
        ("pdf_split", "empty.pdf", "application/pdf", b""),
        ("pdf_render", "corrupt.pdf", "application/pdf", b"not a valid pdf"),
        ("text_postprocess", "broken.json", "application/json", b"{not valid json"),
        ("text_postprocess", "array.json", "application/json", b"[1, 2, 3]"),
        ("accessibility_mark", "broken.json", "application/json", b"{not valid json"),
        ("accessibility_mark", "array.json", "application/json", b"[1, 2, 3]"),
    ],
)
def test_real_adapters_normalize_invalid_inputs_and_keep_stdio_serving(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool_name: str,
    filename: str,
    media_type: str,
    raw_bytes: bytes,
) -> None:
    server = _real_local_mcp_server(tmp_path / "artifacts")
    bad_file = tmp_path / filename
    bad_file.write_bytes(raw_bytes)

    bad_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "bad-input-1",
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": {"file": str(bad_file), "media_type": media_type},
            },
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": "list-2", "method": "tools/list"})

    first, second = exchange_stdio(monkeypatch, [bad_req, follow_up], server)

    assert first["id"] == "bad-input-1"
    assert "error" not in first
    assert first["result"]["isError"] is True
    assert first["result"]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"
    assert first["result"]["content"][0]["text"].startswith("Error:")
    assert second["id"] == "list-2"
    assert any(tool["name"] == tool_name for tool in second["result"]["tools"])


@pytest.mark.parametrize("capability", ["pdf.split", "pdf.render"])
@pytest.mark.parametrize("as_stream", [False, True], ids=["bytes", "stream"])
def test_pymupdf_split_and_render_v1_normalize_corrupt_pdf_for_bytes_and_streams(
    capability: str, as_stream: bool
) -> None:
    provider = PyMuPDFProvider(
        ProviderDescriptor(
            id="pymupdf-pdf",
            version="1.24",
            transport="in_process",
            capabilities=["pdf.split", "pdf.render"],
        )
    )
    payload: bytes | io.BytesIO = io.BytesIO(b"not a pdf") if as_stream else b"not a pdf"
    with pytest.raises(InvalidInputError, match="cannot open the input as application/pdf"):
        provider.execute(
            capability,
            payload,
            filename="corrupt.pdf",
            media_type="application/pdf",
            capability_version=1,
        )


def test_missing_file_uses_shared_envelope_and_continues_stdio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server, calls = recording_mcp("document.export.docx")
    missing_path = str(tmp_path / "absent.json")
    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "document_export_docx", "arguments": {"file": missing_path}},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})

    first, second = exchange_stdio(monkeypatch, [req, follow_up], server)

    assert first["id"] == 7
    assert first["result"]["isError"] is True
    assert first["result"]["content"] == [
        {"type": "text", "text": f"Error: file not found: {missing_path}"}
    ]
    assert first["result"]["_meta"] == {
        MCP_ERROR_META_KEY: {
            "code": "invalid_input",
            "message": f"file not found: {missing_path}",
        }
    }
    assert second["id"] == 8
    assert calls == []


@pytest.mark.parametrize(
    ("exc_factory", "expected_code"),
    [
        (
            lambda: DatasetNotFoundError("unknown dataset foo"),
            "dataset_not_found",
        ),
        (
            lambda: ProviderNotFoundError("no provider implements dataset.list"),
            "provider_not_found",
        ),
    ],
)
def test_resource_404_during_datasets_generation_maps_to_server_error_not_missing_uri(
    monkeypatch: pytest.MonkeyPatch, exc_factory: Any, expected_code: str
) -> None:
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.list"])]
    )

    def failing_execute(*args: Any, **kwargs: Any) -> Any:
        raise exc_factory()

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=failing_execute))  # type: ignore[arg-type]
    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "datasets-404",
            "method": "resources/read",
            "params": {"uri": "acessilia://datasets"},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})

    first, second = exchange_stdio(monkeypatch, [req, follow_up], server)

    # -32000 (operational error), NOT -32002 (missing MCP resource URI).
    assert first["id"] == "datasets-404"
    assert first["error"]["code"] == -32000
    assert first["error"]["data"] == {"code": expected_code}
    assert second["id"] == 10


def test_upstream_error_sanitizes_secrets_in_message_details_and_cause_for_tools_and_resources(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry(
        [
            ProviderDescriptor(
                id="dataset-github", capabilities=["dataset.list", "dataset.describe"]
            )
        ]
    )

    def failing_execute(*args: Any, **kwargs: Any) -> Any:
        try:
            raise ConnectionError("CAUSE_SECRET_CREDENTIAL")
        except ConnectionError as cause:
            raise ProviderUnavailableError(
                "unreachable at http://internal-secret:9000 token=MESSAGE_SECRET",
                endpoint="http://internal-secret:9000",
                api_key="DETAILS_SECRET",
            ) from cause

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=failing_execute))  # type: ignore[arg-type]
    tool_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "dataset_describe", "arguments": {"dataset_id": "x"}},
        }
    )
    resource_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "resources/read",
            "params": {"uri": "acessilia://datasets"},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/list"})

    with caplog.at_level(logging.WARNING):
        tool_resp, resource_resp, list_resp = exchange_stdio(
            monkeypatch, [tool_req, resource_req, follow_up], server
        )

    assert tool_resp["id"] == 11
    assert tool_resp["result"] == {
        "isError": True,
        "content": [{"type": "text", "text": "Error: provider temporarily unavailable"}],
        "_meta": {
            MCP_ERROR_META_KEY: {
                "code": "provider_unavailable",
                "message": "provider temporarily unavailable",
            }
        },
    }
    assert resource_resp == {
        "jsonrpc": "2.0",
        "id": 12,
        "error": {
            "code": -32000,
            "message": "provider temporarily unavailable",
            "data": {"code": "provider_unavailable"},
        },
    }
    assert list_resp["id"] == 13

    wire = json.dumps([tool_resp, resource_resp])
    for secret in (
        "MESSAGE_SECRET",
        "DETAILS_SECRET",
        "CAUSE_SECRET_CREDENTIAL",
        "internal-secret",
    ):
        assert secret not in wire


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

    first, second = exchange_stdio(monkeypatch, [bad, good], server)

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

    [response] = exchange_stdio(monkeypatch, [req], server)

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


def test_programming_errors_propagate_on_direct_api_and_are_contained_on_stdio(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    capabilities = CapabilityRegistry(
        [CapabilityRegistry.from_directory(ROOT / "capabilities").get("dataset.describe")]
    )
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.describe"])]
    )

    def buggy_execute(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("INTERNAL_BUG_MARKER")

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=buggy_execute))  # type: ignore[arg-type]

    # Direct Python API never swallows unexpected programming bugs.
    with pytest.raises(RuntimeError, match="INTERNAL_BUG_MARKER"):
        server.call_tool("dataset_describe", {"dataset_id": "x"})

    # Stdio transport logs the traceback and returns sanitized -32603 while continuing.
    buggy_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "bug-1",
            "method": "tools/call",
            "params": {"name": "dataset_describe", "arguments": {"dataset_id": "x"}},
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": "ok-2", "method": "tools/list"})

    with caplog.at_level(logging.ERROR):
        first, second = exchange_stdio(monkeypatch, [buggy_req, follow_up], server)

    assert first == {
        "jsonrpc": "2.0",
        "id": "bug-1",
        "error": {"code": -32603, "message": "Internal error"},
    }
    assert "INTERNAL_BUG_MARKER" not in json.dumps(first)
    assert "INTERNAL_BUG_MARKER" in caplog.text
    assert second["id"] == "ok-2"


def test_interactive_mode_handles_unknown_provider_and_corrupt_input_errors_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"not a pdf")
    real_server = _real_local_mcp_server()
    commands = iter(
        [
            "call missing_tool {}",
            "read acessilia://planning/capabilities/missing",
            f'call pdf_split {{"file": {json.dumps(str(corrupt_pdf))}}}',
            "tools",
            "quit",
        ]
    )
    monkeypatch.setattr(mcp_server, "_build_server", lambda: real_server)
    monkeypatch.setattr("builtins.input", lambda _prompt: next(commands))

    mcp_server.main_interactive()

    out = capsys.readouterr().out
    assert "Error (capability_not_found): unknown MCP tool missing_tool" in out
    assert "Error (capability_not_found): unknown capability missing" in out
    assert "Error: cannot open the input as application/pdf" in out
    assert "pdf_split:" in out


def test_interactive_mode_sanitizes_provider_failure_on_datasets_resource_and_continues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry(
        [ProviderDescriptor(id="dataset-github", capabilities=["dataset.list"])]
    )

    def failing_execute(*args: Any, **kwargs: Any) -> Any:
        raise ProviderExecutionError("raw upstream body SECRET_INTERACTIVE")

    server = ToolboxMCPServer(capabilities, providers, SimpleNamespace(execute=failing_execute))  # type: ignore[arg-type]
    commands = iter(["read acessilia://datasets", "resources", "quit"])
    monkeypatch.setattr(mcp_server, "_build_server", lambda: server)
    monkeypatch.setattr("builtins.input", lambda _prompt: next(commands))

    mcp_server.main_interactive()

    out = capsys.readouterr().out
    assert "Error (provider_execution_failed): provider execution failed" in out
    assert "SECRET_INTERACTIVE" not in out
    assert "acessilia://datasets" in out


def _minimal_valid_pdf() -> bytes:
    doc = fitz.open()
    try:
        doc.new_page()
        return bytes(doc.tobytes())
    finally:
        doc.close()


@pytest.mark.parametrize("capability", ["pdf.split", "pdf.render"])
@pytest.mark.parametrize("fail_target", ["tempdir", "copy"])
def test_pymupdf_staging_enospc_raises_operational_error_not_invalid_input(
    monkeypatch: pytest.MonkeyPatch, capability: str, fail_target: str
) -> None:
    provider = PyMuPDFProvider(
        ProviderDescriptor(
            id="pymupdf-pdf",
            version="1.24",
            transport="in_process",
            capabilities=["pdf.split", "pdf.render"],
        )
    )
    valid_pdf = _minimal_valid_pdf()

    def raise_enospc(*args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    if fail_target == "tempdir":
        monkeypatch.setattr(
            "acessilia_toolbox.providers.pymupdf_pdf.tempfile.TemporaryDirectory",
            raise_enospc,
        )
    else:
        monkeypatch.setattr(
            "acessilia_toolbox.providers.pymupdf_pdf.shutil.copyfileobj",
            raise_enospc,
        )

    with pytest.raises(ProviderExecutionError) as excinfo:
        provider.execute(
            capability,
            io.BytesIO(valid_pdf),
            filename="valid.pdf",
            media_type="application/pdf",
            capability_version=1,
        )
    assert not isinstance(excinfo.value, InvalidInputError)
    assert isinstance(excinfo.value.__cause__, OSError)
    assert excinfo.value.__cause__.errno == errno.ENOSPC


@pytest.mark.parametrize("capability", ["pdf.split", "pdf.render"])
def test_pymupdf_password_protected_pdf_is_invalid_input(capability: str) -> None:
    provider = PyMuPDFProvider(
        ProviderDescriptor(
            id="pymupdf-pdf",
            version="1.24",
            transport="in_process",
            capabilities=["pdf.split", "pdf.render"],
        )
    )
    encrypted = fitz.open(stream=_minimal_valid_pdf(), filetype="pdf").tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner"
    )
    with pytest.raises(InvalidInputError, match="cannot open"):
        provider.execute(
            capability,
            encrypted,
            filename="encrypted.pdf",
            media_type="application/pdf",
            capability_version=1,
        )


@pytest.mark.parametrize(
    ("status", "response_kwargs", "expected_substring", "forbidden_marker"),
    [
        (
            400,
            {"json": {"detail": "SYNTHETIC_PRIVATE_MARKER"}},
            "math-speech rejected",
            "SYNTHETIC_PRIVATE_MARKER",
        ),
        (
            400,
            {"json": {"detail": "invalid_latex: SyntheticSecretToken123"}},
            "invalid_latex",
            "SyntheticSecretToken123",
        ),
        (
            400,
            {"json": {"detail": "invalid_latex: SYNTHETIC_PRIVATE_MARKER"}},
            "invalid_latex",
            "SYNTHETIC_PRIVATE_MARKER",
        ),
        (
            400,
            {"json": {"detail": "invalid_latex: leaked internal host"}},
            "invalid_latex",
            "leaked internal host",
        ),
        (
            413,
            {"text": "<html>proxy SYNTHETIC_PRIVATE_MARKER</html>"},
            "math-speech rejected",
            "SYNTHETIC_PRIVATE_MARKER",
        ),
    ],
)
def test_math_speech_4xx_sanitizes_untrusted_upstream_detail_on_mcp_wire(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    status: int,
    response_kwargs: dict[str, Any],
    expected_substring: str,
    forbidden_marker: str,
) -> None:
    descriptor = ProviderDescriptor(
        id="math-speech",
        version="1.0",
        transport="http",
        endpoint="http://math-speech:5009",
        capabilities=["math.convert"],
        media_types=["text/plain", "application/json"],
    )
    adapter = MathSpeechProvider(descriptor)
    transport = httpx.MockTransport(lambda _req: httpx.Response(status, **response_kwargs))
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry([descriptor])
    executor = CapabilityExecutor(capabilities, providers, lambda _d: adapter)
    server = ToolboxMCPServer(capabilities, providers, executor)

    expr = tmp_path / "formula.txt"
    expr.write_text(r"\frac{a}{", encoding="utf-8")

    bad_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": "math-4xx",
            "method": "tools/call",
            "params": {
                "name": "math_convert",
                "arguments": {"file": str(expr), "media_type": "text/plain"},
            },
        }
    )
    follow_up = json.dumps({"jsonrpc": "2.0", "id": "list-after", "method": "tools/list"})

    with caplog.at_level(logging.WARNING):
        first, second = exchange_stdio(monkeypatch, [bad_req, follow_up], server)

    assert first["id"] == "math-4xx"
    assert first["result"]["isError"] is True
    assert first["result"]["_meta"][MCP_ERROR_META_KEY]["code"] == "invalid_input"
    assert expected_substring in first["result"]["content"][0]["text"]
    assert forbidden_marker not in json.dumps(first)
    assert forbidden_marker in caplog.text
    assert second["id"] == "list-after"


def test_non_serializable_response_is_contained_with_internal_error_on_stdio(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = 0

    class FlakyServer:
        def list_tools(self) -> list[Any]:
            nonlocal calls
            calls += 1
            return [object()] if calls == 1 else []

    req1 = json.dumps({"jsonrpc": "2.0", "id": "bad-json", "method": "tools/list"})
    req2 = json.dumps({"jsonrpc": "2.0", "id": "good-json", "method": "tools/list"})

    with caplog.at_level(logging.ERROR):
        first, second = exchange_stdio(monkeypatch, [req1, req2], FlakyServer())

    assert first == {
        "jsonrpc": "2.0",
        "id": "bad-json",
        "error": {"code": -32603, "message": "Internal error"},
    }
    assert second == {"jsonrpc": "2.0", "id": "good-json", "result": {"tools": []}}
    assert "unexpected error handling MCP stdio request" in caplog.text
