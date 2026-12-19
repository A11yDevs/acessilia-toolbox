"""The same logical parameters get one policy at each invocation boundary."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from scripts import mcp_server
from tests.fixtures.cli import run
from tests.fixtures.cli import workspace as workspace
from tests.fixtures.operation_requests import ENDPOINT, HEADERS, PAYLOAD, PDF
from tests.fixtures.operation_requests import client as client
from tests.fixtures.parameters import exchange_stdio, nested, recording_mcp

from acessilia_toolbox import cli
from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.core.parameters import (
    MAX_PARAMETER_BYTES,
    MAX_PARAMETER_NODES,
    decode_json_object,
    validate_parameters,
)

INVALID_TEXT = [
    '{"PRIVATE":1,"PRIVATE":2}',
    '{"x":{"PRIVATE":1,"\\u0050RIVATE":2}}',
    '{"PRIVATE":NaN}', '{"PRIVATE":Infinity}', '{"PRIVATE":-Infinity}',
    '{"PRIVATE":1e999}', '{"PRIVATE":"\\ud800"}', '{"\\udfff":"PRIVATE"}',
    json.dumps(nested(65)), '{"x":' + '[' * 10000 + '0' + ']' * 10000 + '}',
    '\ufeff{"PRIVATE":1}', '{"PRIVATE":', '[]', 'true', 'null', '1',
]


@pytest.mark.parametrize("raw", INVALID_TEXT)
@pytest.mark.parametrize("interface", ["rest", "cli", "mcp-file", "mcp-dataset"])
def test_text_parameter_policy_is_shared(client, workspace, monkeypatch, capsys, raw, interface):
    if interface == "rest":
        response = client.post(ENDPOINT, headers=HEADERS, data={"parameters": raw},
                               files={"file": ("doc.pdf", PAYLOAD, PDF)})
        assert response.status_code == 400
        assert client.app.state.test_calls == []
        message = response.text
    elif interface == "cli":
        def forbidden(*args, **kwargs):
            pytest.fail("invalid parameters must be refused before reading the document")

        monkeypatch.setattr("pathlib.Path.read_bytes", forbidden)
        code = run(workspace, "execute", "document.structure.extract",
                   str(workspace / "sample.pdf"), "--parameters", raw)
        assert code == cli.EXIT_ERROR
        message = capsys.readouterr().err
        assert not (workspace / "sample.structured-document.json").exists()
    else:
        capability = "dataset.describe" if interface == "mcp-dataset" else "document.export.docx"
        server, calls = recording_mcp(capability)
        result = server.call_tool(capability.replace(".", "_"), {
            "file": str(workspace / "sample.pdf"), "parameters": raw,
        })
        message = result[0]["content"][0]["text"]
        assert message.startswith("Error:")
        assert calls == []
    assert "PRIVATE" not in message


@pytest.mark.parametrize("parameters", [
    {"x": float("nan")}, {"x": float("inf")}, {"x": float("-inf")},
    {"x": "\ud800"}, {"\udfff": 1}, nested(65),
    {1: "non-string key"}, {"x": b"not JSON"}, {"x": (1, 2)}, {"x": {1, 2}},
])
@pytest.mark.parametrize("location", ["file", "dataset-nested", "dataset-flat"])
def test_decoded_mcp_parameters_are_validated_before_execution(tmp_path, parameters, location):
    capability = "document.export.docx" if location == "file" else "dataset.describe"
    server, calls = recording_mcp(capability)
    path = tmp_path / "input.json"
    path.write_text("{}")
    arguments = dict(parameters) if location == "dataset-flat" else {"parameters": parameters}
    if location == "file":
        arguments["file"] = str(path)
    message = server.call_tool(capability.replace(".", "_"), arguments)[0]["content"][0]["text"]
    assert message.startswith("Error:")
    assert calls == []


@pytest.mark.parametrize("value", [
    {"ação": [True, False, None, 0, 1.5, "café 😀", "\x00"]}, nested(64), {},
])
@pytest.mark.parametrize("encoded", [False, True])
def test_valid_mcp_parameters_preserve_values_and_types(tmp_path, value, encoded):
    for capability in ("document.export.docx", "dataset.describe"):
        server, calls = recording_mcp(capability)
        path = tmp_path / "input.json"
        path.write_text("{}")
        parameters = json.dumps(value) if encoded else value
        server.call_tool(capability.replace(".", "_"), {
            "file": str(path), "parameters": parameters,
        } if not capability.startswith("dataset.") else {"parameters": parameters})
        assert calls == [value]


def test_valid_cli_parameters_preserve_logical_types(workspace, monkeypatch):
    expected = {"ação": [True, False, None, 0, 1.5, "😀", "\x00"]}
    execute = cli.CapabilityExecutor.execute
    seen = []

    def observe(self, *args, **kwargs):
        seen.append(kwargs["parameters"])
        return execute(self, *args, **kwargs)

    monkeypatch.setattr(cli.CapabilityExecutor, "execute", observe)
    assert run(workspace, "execute", "document.structure.extract",
               str(workspace / "sample.pdf"), "--parameters", json.dumps(expected)) == cli.EXIT_OK
    assert seen == [expected]


def test_decoded_validator_handles_cycles_and_rejects_non_json_values():
    cycle = {}
    cycle["self"] = cycle
    with pytest.raises(InvalidInputError) as caught:
        validate_parameters(cycle)
    assert caught.value.details["reason"] == "depth"
    with pytest.raises(InvalidInputError) as caught:
        validate_parameters({"x": object()})
    assert caught.value.details["reason"] == "type"


def test_encoded_size_and_decoded_node_budgets_are_enforced():
    with pytest.raises(InvalidInputError) as caught:
        decode_json_object('{"x":1}', max_bytes=3)
    assert caught.value.details["reason"] == "bytes"

    oversized = '{"x":"' + "a" * MAX_PARAMETER_BYTES + '"}'
    with pytest.raises(InvalidInputError) as caught:
        decode_json_object(oversized)
    assert caught.value.details["reason"] == "bytes"

    with pytest.raises(InvalidInputError) as caught:
        validate_parameters({"x": [1, 2, 3]}, max_nodes=2)
    assert caught.value.details["reason"] == "nodes"

    shared = [0]
    with pytest.raises(InvalidInputError) as caught:
        validate_parameters({"a": shared, "b": shared}, max_nodes=3)
    assert caught.value.details["reason"] == "nodes"


@pytest.mark.parametrize("identifier,accepted", [("ação", True), ("PRIVATE\ud800", False)])
def test_cli_constructed_dataset_parameters_use_the_same_policy(
    workspace, monkeypatch, capsys, identifier, accepted,
):
    calls = []

    def execute(*args, **kwargs):
        calls.append(kwargs["parameters"])
        return SimpleNamespace(document={"id": "ok"})

    monkeypatch.setattr(cli.CapabilityExecutor, "execute", execute)
    code = run(workspace, "dataset", "describe", identifier, "--json")
    if accepted:
        assert code == cli.EXIT_OK
        assert calls == [{"dataset_id": identifier, "revision": None}]
    else:
        assert code == cli.EXIT_ERROR and calls == []
        error = capsys.readouterr().err
        assert "invalid_input" in error and "PRIVATE" not in error


def test_validate_parameters_message_reports_effective_byte_limit():
    with pytest.raises(InvalidInputError) as caught:
        decode_json_object('{"x":1}', max_bytes=3)
    assert "3 encoded bytes" in str(caught.value)
    assert str(MAX_PARAMETER_BYTES) not in str(caught.value)
    with pytest.raises(InvalidInputError) as caught:
        decode_json_object('{"x":[1,2,3]}', max_bytes=100, max_nodes=2)
    assert "100 encoded bytes" in str(caught.value)


def test_default_node_budget_is_enforced_without_explicit_max_nodes():
    at_limit = {"x": [0] * (MAX_PARAMETER_NODES - 2)}
    assert validate_parameters(at_limit) is at_limit
    with pytest.raises(InvalidInputError) as caught:
        validate_parameters({"x": [0] * (MAX_PARAMETER_NODES - 1)})
    assert caught.value.details["reason"] == "nodes"
    with pytest.raises(InvalidInputError) as caught:
        decode_json_object(json.dumps({"x": [0] * MAX_PARAMETER_NODES}))
    assert caught.value.details["reason"] == "nodes"


def test_rest_nodes_limit_returns_400_with_reason(client):
    raw = json.dumps({"x": [0] * MAX_PARAMETER_NODES})
    response = client.post(ENDPOINT, headers=HEADERS, data={"parameters": raw},
                           files={"file": ("doc.pdf", PAYLOAD, PDF)})
    assert response.status_code == 400
    assert response.json()["details"]["reason"] == "nodes"
    assert client.app.state.test_calls == []


def test_rest_bytes_limit_returns_400_with_reason(client, monkeypatch):
    # Starlette's own 1 MiB multipart part limit refuses a default-sized
    # oversized field first (400 without details), so lower the policy limit.
    monkeypatch.setattr(
        "acessilia_toolbox.api.rest._parse_parameters",
        lambda raw: decode_json_object(raw, max_bytes=8),
    )
    response = client.post(ENDPOINT, headers=HEADERS, data={"parameters": '{"x":"abcdef"}'},
                           files={"file": ("doc.pdf", PAYLOAD, PDF)})
    assert response.status_code == 400
    assert response.json()["details"]["reason"] == "bytes"
    assert client.app.state.test_calls == []


@pytest.mark.parametrize("line,reason,expected_id", [
    ('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":"'
     + "a" * MAX_PARAMETER_BYTES + '"}}', "bytes", None),
    (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                 "params": {"x": [0] * MAX_PARAMETER_NODES}}), "nodes", 1),
])
def test_stdio_limits_return_32001_with_reason_and_preserve_id(
    monkeypatch, line, reason, expected_id
):
    """A bytes refusal never gets a recovered id: the line was too large to
    parse even once, and must stay that way. A bounded refusal like nodes
    still had the whole envelope parsed once already, so its id is
    recoverable."""
    (response,) = exchange_stdio(monkeypatch, [line])
    assert response["error"]["code"] == -32001
    assert response["error"]["data"] == {"reason": reason}
    assert response["id"] == expected_id


def test_oversized_bytes_envelope_is_never_reparsed_and_stdio_continues(monkeypatch):
    """The bytes guard exists so an oversized line is never handed to a JSON
    parser; _decode_error_response must not call _recover_request_id (and so
    must not call json.loads) for that reason, no matter how expensive or
    adversarial the line's content is."""
    recover = Mock(side_effect=AssertionError("must not re-parse a bytes-refused line"))
    monkeypatch.setattr(mcp_server, "_recover_request_id", recover)
    oversized = ('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":"'
                 + "a" * MAX_PARAMETER_BYTES + '"}}')
    follow_up = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    bad, good = exchange_stdio(monkeypatch, [oversized, follow_up])

    recover.assert_not_called()
    assert bad == {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32001, "message": "Envelope rejected by parameter policy",
                             "data": {"reason": "bytes"}}}
    assert good["id"] == 2
