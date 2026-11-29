"""The shared text-batch contract, independent of either capability (#189)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from acessilia_toolbox.core.fingerprint import fingerprint_parameters
from acessilia_toolbox.operations.text_batch import (
    MAX_TARGETS,
    TextBatchRequest,
    TextTarget,
    bounded_array,
)


def test_bounded_array_freezes_lists_and_rejects_oversize():
    frozen = bounded_array([1, 2])
    assert frozen == (1, 2)
    assert isinstance(frozen, tuple)
    assert bounded_array("not-a-list") == "not-a-list"
    with pytest.raises(ValueError, match="too many targets/results"):
        bounded_array([0] * (MAX_TARGETS + 1))


def test_request_preserves_order_and_rejects_duplicate_ids():
    request = TextBatchRequest.model_validate(
        {"targets": [{"id": "b", "text": None}, {"id": "a", "text": ""}]}
    )

    assert isinstance(request.targets, tuple)
    assert [target.id for target in request.targets] == ["b", "a"]
    with pytest.raises(ValidationError, match="target ids must be unique"):
        TextBatchRequest.model_validate(
            {"targets": [{"id": "a", "text": "x"}, {"id": "a", "text": "y"}]}
        )


def test_request_rejects_extra_fields_and_unpaired_surrogates():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        TextBatchRequest.model_validate({"targets": [{"id": "a", "text": "x", "extra": 1}]})
    with pytest.raises(ValidationError, match="unable to parse raw data as a unicode string"):
        TextBatchRequest.model_validate({"targets": [{"id": "a", "text": "\ud800"}]})


def test_target_fingerprint_binds_id_and_text():
    target = TextTarget(id="a", text="x")

    assert target.fingerprint() == fingerprint_parameters({"id": "a", "text": "x"})
    assert target.fingerprint() != TextTarget(id="b", text="x").fingerprint()
