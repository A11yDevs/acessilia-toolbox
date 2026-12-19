"""The stdio JSON-RPC decoder refuses ambiguity and keeps serving later lines."""

import json
from unittest.mock import Mock

import pytest
from scripts import mcp_server
from tests.fixtures.parameters import exchange_stdio as exchange
from tests.fixtures.parameters import nested, recording_mcp

LIST = '{"jsonrpc":"2.0","id":42,"method":"tools/list"}'


@pytest.mark.parametrize("line,code,reason,expected_id", [
    ('{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"PRIVATE"}',
     -32001, "duplicate_keys", 1),
    ('{"jsonrpc":"2.0","method":"tools/call","params":{"arguments":'
     '{"parameters":{"PRIVATE":1,"PRIVATE":2}}}}', -32001, "duplicate_keys", None),
    ('{"jsonrpc":"2.0","id":"abc","method":"tools/call","params":{"arguments":NaN}}',
     -32001, "non_finite", "abc"),
    ('{"jsonrpc":"2.0","method":"tools/call","params":{"arguments":{"x":1e999}}}',
     -32001, "non_finite", None),
    ('{"jsonrpc":"2.0","method":"tools/list","PRIVATE":"\\ud800"}',
     -32001, "unicode", None),
    ('{"PRIVATE":', -32700, None, None),
    ('[]', -32600, None, None), ('null', -32600, None, None),
    ('{"method":"tools/list"}', -32600, None, None),
    ('{"jsonrpc":"2.0","method":[]}', -32600, None, None),
    ('{"jsonrpc":"2.0","id":{},"method":"tools/list"}', -32600, None, None),
])
def test_invalid_envelope_is_private_and_does_not_stop_stdio(
    monkeypatch, line, code, reason, expected_id
):
    server = Mock(list_tools=Mock(return_value=[]))
    bad, good = exchange(monkeypatch, [line, LIST], server)
    assert bad["error"]["code"] == code and bad["id"] == expected_id
    if reason is None:
        assert "data" not in bad["error"]
    else:
        assert bad["error"]["data"] == {"reason": reason}
    assert "PRIVATE" not in json.dumps(bad)
    assert good == {"jsonrpc": "2.0", "id": 42, "result": {"tools": []}}
    server.call_tool.assert_not_called()


@pytest.mark.parametrize("line,reason", [
    ('{"jsonrpc":"2.0","id":NaN,"method":"tools/list"}', "non_finite"),
    ('{"jsonrpc":"2.0","id":"\\ud800","method":"tools/list"}', "unicode"),
])
def test_policy_invalid_envelope_with_invalid_id_itself_becomes_null(monkeypatch, line, reason):
    """The recovered id must pass the same finite/UTF-8 leaf checks as any
    other value: echoing back the very id that made the envelope invalid
    would be a sanitized-looking response carrying the unsanitized value."""
    [response] = exchange(monkeypatch, [line])
    assert response["error"]["code"] == -32001
    assert response["error"]["data"] == {"reason": reason}
    assert response["id"] is None


def test_unexpected_error_building_the_decode_error_response_is_contained(monkeypatch):
    """An unexpected failure while classifying/serializing an InvalidInputError
    response (for example a bug in id recovery raising something other than
    ValueError/RecursionError) must not crash main_stdio: it is contained to
    the offending line, exactly like an unexpected failure from
    _handle_request already is."""
    def boom(exc, line):
        raise RuntimeError("unexpected failure building the error response")

    monkeypatch.setattr(mcp_server, "_decode_error_response", boom)
    bad_line = '{"PRIVATE":'  # malformed JSON: reaches the InvalidInputError branch

    first, second = exchange(monkeypatch, [bad_line, LIST])

    assert first == {"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32603, "message": "Internal error"}}
    assert second == {"jsonrpc": "2.0", "id": 42, "result": {"tools": []}}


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
            assert response["error"]["code"] == -32001
            assert response["error"]["data"] == {"reason": "depth"}
            assert response["id"] == 7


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
