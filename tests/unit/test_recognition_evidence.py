"""Offline F3 fixtures: region/crop evidence binding; no runtime activation."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    OperationCancelledError,
    ProviderOutputInvalidError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.operations import recognition_evidence as re

FIXTURES = Path(__file__).parents[1] / "fixtures" / "recognition_evidence"
REGIONS = json.loads((FIXTURES / "regions.json").read_text())
MATH_CASES = json.loads((FIXTURES / "math.json").read_text())["cases"]
TABLE_CASES = json.loads((FIXTURES / "table.json").read_text())["cases"]


class _FakeOperation:
    def __init__(self, *, cancel_requested: bool) -> None:
        self.operation_id = "fixture-op-1"
        self._cancel_requested = cancel_requested

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested


def _region_bytes(case: dict) -> bytes:
    return base64.b64decode(REGIONS[case["region"]])


def _target(case: dict) -> re.RegionTarget:
    image_bytes = _region_bytes(case)
    return re.RegionTarget(
        document_id="fixture-document",
        revision="r1",
        page=case["page"],
        bbox=tuple(case["bbox"]),
        media_type=case["media_type"],
        scale=case["scale"],
        input_digest=fingerprint_bytes(image_bytes),
    )


def _provenance(capability: str, *, cache_hit: bool = False) -> ExecutionProvenance:
    now = datetime.now(UTC)
    return ExecutionProvenance(
        capability=capability,
        capability_version=1,
        provider=re.CANDIDATE_PROVIDER,
        provider_version=re.CANDIDATE_PROVIDER_VERSION,
        parameters_hash=fingerprint_bytes(b"fixture-parameters"),
        started_at=now,
        completed_at=now,
        duration_ms=0,
        cache_hit=cache_hit,
    )


@pytest.mark.parametrize("case", MATH_CASES, ids=lambda c: c["name"])
def test_math_recognition_evidence(case):
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _provenance(re.MATH_CAPABILITY)
    build = lambda: re.build_math_recognition_evidence(  # noqa: E731
        plan, found=case["found"], document=case["document"], provenance=provenance
    )
    if case["outcome"] == "error:provider_output_invalid":
        with pytest.raises(ProviderOutputInvalidError):
            build()
        return
    evidence = build()
    assert evidence.outcome == case["outcome"]
    assert evidence.capability == re.MATH_CAPABILITY
    assert evidence.target.input_digest == plan.target.input_digest
    assert evidence.result == case["document"]


@pytest.mark.parametrize("case", TABLE_CASES, ids=lambda c: c["name"])
def test_table_recognition_evidence(case):
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _provenance(re.TABLE_CAPABILITY)
    build = lambda: re.build_table_recognition_evidence(  # noqa: E731
        plan, found=case["found"], document=case["document"], provenance=provenance
    )
    if case["outcome"] == "error:provider_output_invalid":
        with pytest.raises(ProviderOutputInvalidError):
            build()
        return
    evidence = build()
    assert evidence.outcome == case["outcome"]
    assert evidence.capability == re.TABLE_CAPABILITY
    assert evidence.result == case["document"]


def test_cancellation_preempts_recognition_before_schema_validation():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    operation = _FakeOperation(cancel_requested=True)
    with pytest.raises(OperationCancelledError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document={"not": "validated"},
            provenance=_provenance(re.MATH_CAPABILITY),
            operation=operation,
        )


def test_cache_hit_is_distinguished_in_provenance():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    evidence = re.build_math_recognition_evidence(
        plan,
        found=True,
        document=case["document"],
        provenance=_provenance(re.MATH_CAPABILITY, cache_hit=True),
    )
    assert evidence.provenance.cache_hit is True


def test_mismatched_capability_provenance_is_rejected():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document=case["document"],
            provenance=_provenance(re.TABLE_CAPABILITY),
        )


def test_scale_is_validated_independently_of_image_bytes():
    case = MATH_CASES[0]
    target = _target(case)
    with pytest.raises(InvalidInputError):
        re.plan_region(target.model_copy(update={"scale": 100.0}), _region_bytes(case))


def test_image_bytes_are_validated_independently_of_scale():
    case = MATH_CASES[0]
    target = _target(case)
    jpeg_bytes = _region_bytes(TABLE_CASES[2])  # declared png target, actually jpeg bytes
    with pytest.raises(InvalidInputError):
        re.plan_region(target, jpeg_bytes)


def test_unsupported_media_type_is_rejected():
    with pytest.raises(ValidationError):
        re.RegionTarget(
            document_id="fixture-document",
            revision="r1",
            page=1,
            bbox=(0.0, 0.0, 1.0, 1.0),
            media_type="image/gif",
            scale=1.0,
            input_digest=fingerprint_bytes(b"x"),
        )


def test_region_digest_binding_is_enforced():
    case = MATH_CASES[0]
    target = _target(case)
    with pytest.raises(InvalidInputError):
        re.plan_region(target, b"\x89PNG\r\n\x1a\nsomething-else-entirely")


def test_unavailability_and_cancellation_keep_their_existing_typed_errors():
    """Document the full five-way taxonomy without calling a real provider.

    ``recognized``/``legitimate_absence`` are evidence outcomes this module
    builds; ``invalid_output`` is ``ProviderOutputInvalidError`` (asserted
    above). ``unavailable`` and ``cancelled`` are the Toolbox's existing
    typed errors, unchanged here, so a caller that already handles them for
    other capabilities handles them the same way for math/table recognition.
    """
    assert ProviderUnavailableError("provider unreachable").code == "provider_unavailable"
    assert OperationCancelledError("cancelled").code == "operation_cancelled"


def test_unsupported_media_type_error_code():
    with pytest.raises(UnsupportedMediaTypeError):
        re.validate_region_image_bytes(b"\x00\x00\x00\x00", "image/bmp")
