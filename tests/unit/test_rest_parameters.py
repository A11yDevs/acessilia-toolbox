"""REST parameters have one strict JSON policy for named and unnamed requests."""

import pytest

from acessilia_toolbox.api.rest import _parse_parameters
from acessilia_toolbox.core.errors import InvalidInputError


@pytest.mark.parametrize("raw", [
    "{", "[]", "null", "0", '\ufeff{}',
    '{"x":1,"x":2}', '{"x":{"a":1,"a":2}}', '{"a":1,"\\u0061":2}',
    '{"x":NaN}', '{"x":Infinity}', '{"x":-Infinity}', '{"x":[1e999]}',
    '{"x":"\\ud800"}', '{"\\udc00":1}', '{"x":"\ud800"}',
    '{"x":' + '[' * 64 + '0' + ']' * 64 + '}',
    '{"x":' + '[' * 10000 + '0' + ']' * 10000 + '}',
], ids=[
    "syntax", "array-root", "null-root", "number-root", "bom", "duplicate",
    "nested-duplicate", "escaped-duplicate", "nan", "infinity", "negative-infinity",
    "float-overflow", "unpaired-value", "unpaired-key", "literal-surrogate",
    "depth-65", "depth-10001",
])
def test_invalid_parameters_are_controlled(raw):
    with pytest.raises(InvalidInputError):
        _parse_parameters(raw)


@pytest.mark.parametrize("raw, expected", [
    (None, {}), ("", {}), ("{}", {}),
    ('{"x":[true,null,1,1.25],"y":{"x":false}}',
     {"x": [True, None, 1, 1.25], "y": {"x": False}}),
    ('{"x":"\\ud83d\\udcc4"}', {"x": "📄"}),
    ('{"x":"e\\u0301"}', {"x": "e\u0301"}),
    ('{"x":"brackets [ { ] } and escaped quote \\\""}',
     {"x": 'brackets [ { ] } and escaped quote "'}),
])
def test_valid_parameter_meaning_is_preserved(raw, expected):
    assert _parse_parameters(raw) == expected


def test_depth_limit_includes_the_root_object():
    raw = '{"x":' + '[' * 63 + '0' + ']' * 63 + '}'
    value = _parse_parameters(raw)["x"]
    for _ in range(63):
        assert isinstance(value, list) and len(value) == 1
        value = value[0]
    assert value == 0


@pytest.mark.parametrize("raw, reason", [
    ('{"x":1,"x":2}', "duplicate_keys"), ('{"x":NaN}', "non_finite"),
    ('{"x":1e999}', "non_finite"), ('{"x":"\\ud800"}', "unicode"),
    ('[]', "object"), ('{"private":', "syntax"),
    ('{"x":' + '[' * 64 + '0' + ']' * 64 + '}', "depth"),
])
def test_parameter_error_reasons_are_specific_and_input_free(raw, reason):
    with pytest.raises(InvalidInputError) as caught:
        _parse_parameters(raw)
    assert caught.value.details["reason"] == reason
    assert "private" not in str(caught.value.to_payload())


def test_escaped_control_characters_remain_valid_json():
    assert _parse_parameters('{"x":"\\u0000"}') == {"x": "\x00"}
