"""Offline F3 fixtures: region/crop evidence binding; no runtime activation."""

from __future__ import annotations

import base64
import json
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from acessilia_toolbox.core.capability import load_manifest
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    ProviderOutputInvalidError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.operations import recognition_evidence as re

CAPABILITIES_DIR = Path(__file__).parents[2] / "capabilities"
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


def _provenance(capability_id: str, *, cache_hit: bool = False, **overrides) -> ExecutionProvenance:
    """Build a provenance the way ``_build_evidence`` expects: bare capability id
    plus ``capability_version``, matching ``core.result_builder``'s
    ``ExecutionProvenance(capability=manifest.id, capability_version=manifest.version, ...)``.
    """
    now = datetime.now(UTC)
    fields = {
        "capability": capability_id,
        "capability_version": re.CAPABILITY_VERSION,
        "provider": re.CANDIDATE_PROVIDER,
        "provider_version": re.CANDIDATE_PROVIDER_VERSION,
        "parameters_hash": fingerprint_bytes(b"fixture-parameters"),
        "started_at": now,
        "completed_at": now,
        "duration_ms": 0,
        "cache_hit": cache_hit,
    }
    fields.update(overrides)
    return ExecutionProvenance(**fields)


def _result_builder_style_provenance(capability_id: str) -> ExecutionProvenance:
    """A provenance shaped the way ``core.result_builder.build_capability_result``
    actually constructs one: every optional field populated, not just the
    minimal fixture shape. ``provider``/``provider_version`` still carry this
    module's required placeholder (RV-06): a real provider identity is a
    separate, rejected case (see ``test_real_provider_name_is_rejected``).
    """
    now = datetime.now(UTC)
    return ExecutionProvenance(
        capability=capability_id,
        capability_version=re.CAPABILITY_VERSION,
        provider=re.CANDIDATE_PROVIDER,
        provider_version=re.CANDIDATE_PROVIDER_VERSION,
        input_fingerprints=[fingerprint_bytes(b"fixture-input")],
        output_fingerprints=[fingerprint_bytes(b"fixture-output")],
        parameters_hash=fingerprint_bytes(b"fixture-parameters"),
        model_versions={"fixture-model": "1.0"},
        orientation=None,
        started_at=now,
        completed_at=now,
        duration_ms=42,
        cache_key="fixture-cache-key",
        cache_hit=False,
    )


@pytest.mark.parametrize("case", MATH_CASES, ids=lambda c: c["name"])
def test_math_recognition_evidence(case):
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _provenance(re.MATH_CAPABILITY_ID)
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
    assert evidence.provenance is provenance


@pytest.mark.parametrize("case", TABLE_CASES, ids=lambda c: c["name"])
def test_table_recognition_evidence(case):
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _provenance(re.TABLE_CAPABILITY_ID)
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
    assert evidence.provenance is provenance


def test_provenance_built_like_result_builder_is_accepted():
    """RV-01 regression: a provenance shaped like the real producer must be accepted."""
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _result_builder_style_provenance(re.MATH_CAPABILITY_ID)
    evidence = re.build_math_recognition_evidence(
        plan, found=True, document=case["document"], provenance=provenance
    )
    assert evidence.provenance is provenance
    assert evidence.provenance.capability == "math.recognize"


def test_key_form_capability_in_provenance_is_rejected():
    """RV-01: the old @1-suffixed key form must no longer be accepted."""
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document=case["document"],
            provenance=_provenance(re.MATH_CAPABILITY),
        )


def test_wrong_capability_version_is_rejected():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document=case["document"],
            provenance=_provenance(re.MATH_CAPABILITY_ID, capability_version=2),
        )


def test_real_provider_name_is_rejected():
    """RV-06: the builder must enforce the explicit non-commitment placeholder."""
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document=case["document"],
            provenance=_provenance(re.MATH_CAPABILITY_ID, provider="rapid-latex-ocr"),
        )


def test_cancellation_preempts_recognition_before_schema_validation():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    operation = _FakeOperation(cancel_requested=True)
    with pytest.raises(OperationCancelledError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document={"not": "validated"},
            provenance=_provenance(re.MATH_CAPABILITY_ID),
            operation=operation,
        )


def test_cache_hit_is_preserved_by_identity():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    provenance = _provenance(re.MATH_CAPABILITY_ID, cache_hit=True)
    evidence = re.build_math_recognition_evidence(
        plan, found=True, document=case["document"], provenance=provenance
    )
    assert evidence.provenance is provenance
    assert evidence.provenance.cache_hit is True


def test_mismatched_capability_provenance_is_rejected():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=True,
            document=case["document"],
            provenance=_provenance(re.TABLE_CAPABILITY_ID),
        )


def test_found_false_with_document_is_rejected():
    """RV-04: a legitimate-absence outcome must not silently drop a document."""
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(InvalidInputError):
        re.build_math_recognition_evidence(
            plan,
            found=False,
            document=case["document"],
            provenance=_provenance(re.MATH_CAPABILITY_ID),
        )


def test_recognition_evidence_rejects_recognized_without_result():
    """RV-04: direct construction must also enforce the outcome/result invariant."""
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(ValidationError):
        re.RecognitionEvidence(
            capability=re.MATH_CAPABILITY,
            target=plan.target,
            outcome="recognized",
            result=None,
            provenance=_provenance(re.MATH_CAPABILITY_ID),
        )


def test_recognition_evidence_rejects_legitimate_absence_with_result():
    case = MATH_CASES[0]
    plan = re.plan_region(_target(case), _region_bytes(case))
    with pytest.raises(ValidationError):
        re.RecognitionEvidence(
            capability=re.MATH_CAPABILITY,
            target=plan.target,
            outcome="legitimate_absence",
            result={"latex": "x"},
            provenance=_provenance(re.MATH_CAPABILITY_ID),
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


@pytest.mark.parametrize(
    "bbox",
    [
        (0.0, 0.0, math.nan, 10.0),
        (0.0, 0.0, math.inf, 10.0),
        (10.0, 0.0, 5.0, 10.0),
        (0.0, 10.0, 10.0, 5.0),
        (-1.0, 0.0, 10.0, 10.0),
        (0.0, -1.0, 10.0, 10.0),
        (5.0, 0.0, 5.0, 10.0),
    ],
    ids=["nan", "inf", "inverted-x", "inverted-y", "negative-x", "negative-y", "zero-width"],
)
def test_bbox_rejects_non_finite_and_inverted_regions(bbox):
    """RV-02: a region's bbox must be finite, non-negative and correctly ordered."""
    with pytest.raises(ValidationError):
        re.RegionTarget(
            document_id="fixture-document",
            revision="r1",
            page=1,
            bbox=bbox,
            media_type="image/png",
            scale=1.0,
            input_digest=fingerprint_bytes(b"x"),
        )


def test_region_digest_binding_is_enforced():
    case = MATH_CASES[0]
    target = _target(case)
    with pytest.raises(InvalidInputError):
        re.plan_region(target, b"\x89PNG\r\n\x1a\nsomething-else-entirely")


def test_unsupported_media_type_error_code():
    with pytest.raises(UnsupportedMediaTypeError):
        re.validate_region_image_bytes(b"\x00\x00\x00\x00", "image/bmp")


def test_schema_refs_match_published_capability_contracts():
    """RV-03: the schema refs must match what the capability manifests publish."""
    assert re.MATH_SCHEMA_REF == "artifact/latex@1"
    assert re.TABLE_SCHEMA_REF == "artifact/table-candidates@1"
    assert re._load_schema(re.MATH_SCHEMA_REF)["title"] == "LaTeX Expression"
    assert re._load_schema(re.TABLE_SCHEMA_REF)["title"] == "Table Candidates"


def test_schema_load_failure_is_a_configuration_error(monkeypatch, tmp_path):
    """RV-03: a missing/unreadable schema must not leak a raw OSError."""
    monkeypatch.setenv("TOOLBOX_SCHEMAS_DIR", str(tmp_path))
    with pytest.raises(ConfigurationError):
        re._load_schema(re.MATH_SCHEMA_REF)


@pytest.mark.parametrize(
    ("found", "document"),
    [
        (True, TABLE_CASES[0]["document"]),
        (False, None),
    ],
    ids=["recognized", "legitimate_absence"],
)
def test_table_recognition_evidence_rejects_tiff(found, document):
    """AR-01: table.recognize@1 declares only PNG and JPEG and must refuse image/tiff."""
    tiff_case = next(case for case in MATH_CASES if case["media_type"] == "image/tiff")
    plan = re.plan_region(_target(tiff_case), _region_bytes(tiff_case))
    assert plan.validated_media_type == "image/tiff"
    with pytest.raises(UnsupportedMediaTypeError) as exc_info:
        re.build_table_recognition_evidence(
            plan,
            found=found,
            document=document,
            provenance=_provenance(re.TABLE_CAPABILITY_ID),
        )
    assert exc_info.value.code == "unsupported_media_type"
    assert exc_info.value.details == {
        "capability": re.TABLE_CAPABILITY_ID,
        "media_type": "image/tiff",
        "accepted": ["image/png", "image/jpeg"],
    }


@pytest.mark.parametrize(
    ("found", "document", "expected_outcome"),
    [
        (True, {"latex": "a^2 + b^2 = c^2"}, "recognized"),
        (False, None, "legitimate_absence"),
    ],
    ids=["recognized", "legitimate_absence"],
)
def test_math_recognition_evidence_accepts_tiff(found, document, expected_outcome):
    """AR-01: math.recognize@1 declares image/tiff and must continue to accept it."""
    tiff_case = next(case for case in MATH_CASES if case["media_type"] == "image/tiff")
    plan = re.plan_region(_target(tiff_case), _region_bytes(tiff_case))
    provenance = _provenance(re.MATH_CAPABILITY_ID)
    evidence = re.build_math_recognition_evidence(
        plan,
        found=found,
        document=document,
        provenance=provenance,
    )
    assert evidence.capability == re.MATH_CAPABILITY
    assert evidence.target.media_type == "image/tiff"
    assert evidence.outcome == expected_outcome
    assert evidence.result == document
    assert evidence.provenance is provenance


@pytest.mark.parametrize(
    ("media_type", "region_key"),
    [
        ("image/png", "valid_png"),
        ("image/jpeg", "valid_jpeg"),
    ],
    ids=["png", "jpeg"],
)
def test_table_recognition_evidence_accepts_png_and_jpeg(media_type, region_key):
    """AR-01: table.recognize@1 accepts both media types declared in its manifest."""
    image_bytes = base64.b64decode(REGIONS[region_key])
    target = re.RegionTarget(
        document_id="fixture-document",
        revision="r1",
        page=1,
        bbox=(0.0, 0.0, 100.0, 50.0),
        media_type=media_type,
        scale=1.0,
        input_digest=fingerprint_bytes(image_bytes),
    )
    plan = re.plan_region(target, image_bytes)
    evidence = re.build_table_recognition_evidence(
        plan,
        found=True,
        document=TABLE_CASES[0]["document"],
        provenance=_provenance(re.TABLE_CAPABILITY_ID),
    )
    assert evidence.capability == re.TABLE_CAPABILITY
    assert evidence.target.media_type == media_type
    assert evidence.outcome == "recognized"


@pytest.mark.parametrize(
    ("outcome", "result"),
    [
        ("recognized", TABLE_CASES[0]["document"]),
        ("legitimate_absence", None),
    ],
    ids=["recognized", "legitimate_absence"],
)
def test_recognition_evidence_rejects_table_with_tiff(outcome, result):
    """AR-01: direct RecognitionEvidence construction must also refuse TIFF for table."""
    tiff_case = next(case for case in MATH_CASES if case["media_type"] == "image/tiff")
    plan = re.plan_region(_target(tiff_case), _region_bytes(tiff_case))
    with pytest.raises(ValidationError):
        re.RecognitionEvidence(
            capability=re.TABLE_CAPABILITY,
            target=plan.target,
            outcome=outcome,
            result=result,
            provenance=_provenance(re.TABLE_CAPABILITY_ID),
        )


def test_recognition_evidence_accepts_math_with_tiff():
    """AR-01: direct RecognitionEvidence construction accepts TIFF for math."""
    tiff_case = next(case for case in MATH_CASES if case["media_type"] == "image/tiff")
    plan = re.plan_region(_target(tiff_case), _region_bytes(tiff_case))
    evidence = re.RecognitionEvidence(
        capability=re.MATH_CAPABILITY,
        target=plan.target,
        outcome="recognized",
        result=tiff_case["document"],
        provenance=_provenance(re.MATH_CAPABILITY_ID),
    )
    assert evidence.capability == re.MATH_CAPABILITY
    assert evidence.target.media_type == "image/tiff"


def test_region_plan_rejects_mismatched_validated_media_type():
    """A RegionPlan cannot claim a validated media type different from target.media_type."""
    tiff_case = next(case for case in MATH_CASES if case["media_type"] == "image/tiff")
    tiff_target = _target(tiff_case)
    with pytest.raises(ValidationError):
        re.RegionPlan(
            target=tiff_target,
            validated_scale=1.0,
            validated_media_type="image/png",
        )
    forged_plan = re.RegionPlan.model_construct(
        target=tiff_target,
        validated_scale=1.0,
        validated_media_type="image/png",
    )
    with pytest.raises(InvalidInputError):
        re.build_table_recognition_evidence(
            forged_plan,
            found=True,
            document=TABLE_CASES[0]["document"],
            provenance=_provenance(re.TABLE_CAPABILITY_ID),
        )


def test_capability_contracts_match_published_manifests():
    """AR-01: capability media types and output schemas must match the published YAML manifests."""
    math_manifest = load_manifest(CAPABILITIES_DIR / "math.recognize.yaml")
    table_manifest = load_manifest(CAPABILITIES_DIR / "table.recognize.yaml")

    assert math_manifest.key == re.MATH_CAPABILITY
    assert table_manifest.key == re.TABLE_CAPABILITY
    assert tuple(math_manifest.input.media_types) == re.MATH_MEDIA_TYPES
    assert tuple(table_manifest.input.media_types) == re.TABLE_MEDIA_TYPES
    assert "image/tiff" in re.MATH_MEDIA_TYPES
    assert "image/tiff" not in re.TABLE_MEDIA_TYPES
    assert math_manifest.output.schema_ref == re.MATH_SCHEMA_REF
    assert table_manifest.output.schema_ref == re.TABLE_SCHEMA_REF
    assert set(re._MEDIA_MAGIC) == set(re.MATH_MEDIA_TYPES) | set(re.TABLE_MEDIA_TYPES)
