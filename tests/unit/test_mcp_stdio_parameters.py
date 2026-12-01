"""The stdio JSON-RPC decoder refuses ambiguity and keeps serving later lines."""

import io
import json
from unittest.mock import Mock

import pytest
from scripts import mcp_server
from tests.unit.test_parameter_policy_interfaces import nested, recording_mcp


def exchange(monkeypatch, lines, server=None):
    server = server or Mock(list_tools=Mock(return_value=[]))
    monkeypatch.setattr(mcp_server, "_build_server", lambda: server)
    monkeypatch.setattr(mcp_server.sys, "stdin", io.StringIO("\n".join(lines) + "\n"))
    output = io.StringIO()
    monkeypatch.setattr(mcp_server.sys, "stdout", output)
    mcp_server.main_stdio()
    return [json.loads(line) for line in output.getvalue().splitlines()]


LIST = '{"jsonrpc":"2.0","id":42,"method":"tools/list"}'


@pytest.mark.parametrize("line,code", [
    ('{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"PRIVATE"}', -32700),
    ('{"jsonrpc":"2.0","method":"tools/call","params":{"arguments":'
     '{"parameters":{"PRIVATE":1,"PRIVATE":2}}}}', -32700),
    ('{"jsonrpc":"2.0","method":"tools/call","params":{"arguments":NaN}}', -32700),
    ('{"jsonrpc":"2.0","method":"tools/call","params":{"arguments":{"x":1e999}}}', -32700),
    ('{"jsonrpc":"2.0","method":"tools/list","PRIVATE":"\\ud800"}', -32700),
    ('{"PRIVATE":', -32700),
    ('[]', -32600), ('null', -32600), ('{"method":"tools/list"}', -32600),
    ('{"jsonrpc":"2.0","method":[]}', -32600),
    ('{"jsonrpc":"2.0","id":{},"method":"tools/list"}', -32600),
])
def test_invalid_envelope_is_private_and_does_not_stop_stdio(monkeypatch, line, code):
    server = Mock(list_tools=Mock(return_value=[]))
    bad, good = exchange(monkeypatch, [line, LIST], server)
    assert bad["error"]["code"] == code and bad["id"] is None
    assert "PRIVATE" not in json.dumps(bad)
    assert good == {"jsonrpc": "2.0", "id": 42, "result": {"tools": []}}
    server.call_tool.assert_not_called()


@pytest.mark.parametrize("params", [
    [], None, 1, {"name": []}, {"name": "tool", "arguments": []},
    {"name": "tool", "arguments": None},
])
def test_invalid_rpc_params_return_a_controlled_error(monkeypatch, params):
    line = json.dumps({"jsonrpc": "2.0", "id": "request", "method": "tools/call",
                       "params": params})
    bad, good = exchange(monkeypatch, [line, LIST])
    assert bad == {"jsonrpc": "2.0", "id": "request",
                   "error": {"code": -32602, "message": "Invalid params"}}
    assert good["id"] == 42


@pytest.mark.parametrize("identifier", ["request", 7, None])
def test_invalid_request_shape_preserves_a_valid_decoded_id(monkeypatch, identifier):
    [response] = exchange(monkeypatch, [json.dumps({"id": identifier, "method": "tools/list"})])
    assert response["error"]["code"] == -32600
    assert response["id"] == identifier


@pytest.mark.parametrize("depth", [64, 65])
@pytest.mark.parametrize("encoded", [False, True])
def test_rpc_wrappers_do_not_reduce_the_parameter_depth_budget(monkeypatch, depth, encoded):
    server, calls = recording_mcp("dataset.describe")
    value = nested(depth)
    parameters = json.dumps(value) if encoded else value
    line = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": "dataset_describe", "arguments": {"parameters": parameters},
    }})
    [response] = exchange(monkeypatch, [line], server)
    if depth == 64:
        assert "result" in response
        assert calls == [value]
    else:
        assert calls == []
        if encoded:
            assert response["result"]["content"][0]["text"].startswith("Error:")
        else:
            assert response["error"]["code"] == -32700


def test_legacy_string_duplicate_keys_are_refused_inside_the_tool(monkeypatch):
    server, calls = recording_mcp("dataset.describe")
    line = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": "dataset_describe", "arguments": {
            "parameters": '{"PRIVATE":1,"PRIVATE":2}',
        },
    }})
    [response] = exchange(monkeypatch, [line], server)
    message = response["result"]["content"][0]["text"]
    assert message.startswith("Error:") and "duplicate_keys" in message
    assert "PRIVATE" not in message and calls == []


def test_interactive_decoder_refuses_duplicates_and_continues(monkeypatch, capsys):
    server, calls = recording_mcp("dataset.describe")
    commands = iter([
        'call dataset_describe {"parameters":{"PRIVATE":1,"PRIVATE":2}}',
        'call dataset_describe {"parameters":{"dataset_id":"ok"}}', "quit",
    ])
    monkeypatch.setattr(mcp_server, "_build_server", lambda: server)
    monkeypatch.setattr("builtins.input", lambda prompt: next(commands))
    mcp_server.main_interactive()
    output = capsys.readouterr().out
    assert "Invalid JSON:" in output and "PRIVATE" not in output
    assert calls == [{"dataset_id": "ok"}]
