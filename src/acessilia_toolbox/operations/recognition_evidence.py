"""F3 preparation: region/crop evidence binding for math and table recognition.

Prepares independent contract fixtures for [Core #804](
https://github.com/A11yDevs/acessilia/issues/804) slice F3, per the delivery
sequence in [Core #735](https://github.com/A11yDevs/acessilia/issues/735) and
the reconciliation in [Core #1068](https://github.com/A11yDevs/acessilia/issues/1068).
``math.recognize@1`` (invoked by the Core's ``formula-recognizer`` method) and
``document.adjudicate.region@1``/``table.recognize@1`` already exist as
published, synchronous Toolbox capabilities; nothing here selects a provider,
a version, a durable async qualification path (Toolbox PR #261, paused) or a
public route. ``ExecutionProvenance.provider``/``provider_version`` must carry
an explicit placeholder, never a real candidate name, so no durable logical
commitment is implied.

The boundary this module prepares is the one MG-03 of #804 asks for: split
*operation evidence* (recognized expression/table, legitimate absence, invalid
output, unavailability, cancellation — all bound to a region/crop target, a
revision and provenance) from *PL-02 commitment*, which stays a Core decision
under [Core #640](https://github.com/A11yDevs/acessilia/issues/640). It also
keeps the MG-03 separation between validating ``scale`` and interpreting
PNG/JPEG bytes. It does not touch ``payload.py``, ``formula_conversions.py``
or ``canonical_builder.py``; those need F4's agreed shared-adapter boundary.

A region's ``bbox`` must be finite, non-negative, and ordered (``left <
right``, ``top < bottom``); ``plan_region`` separately binds it to its declared
``scale``, byte format and ``input_digest``. ``ExecutionProvenance.capability``
follows the same convention the existing executor uses in
``core.result_builder``/``core.execution_cache``: the bare capability id
(``math.recognize``, not the ``@1``-suffixed key) plus ``capability_version``;
``provenance.provider``/``provider_version`` must carry this module's explicit
non-commitment placeholder, never a real provider name, enforced by
``_build_evidence``.
"""

from __future__ import annotations

import json
from math import isfinite
from typing import Any, Literal, cast

import jsonschema
from pydantic import Field, field_validator, model_validator

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    ProviderOutputInvalidError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled
from acessilia_toolbox.core.output_validation import _default_schemas_dir
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.core.schema_refs import schema_filename
from acessilia_toolbox.operations.text_batch import OperationalDTO

#: Explicit non-commitment: no real provider or version is selected by this
#: preparation. See the module docstring and docs/f3-recognition-evidence.md.
#: Enforced by ``_build_evidence``: a provenance naming a real provider is rejected.
CANDIDATE_PROVIDER = "candidate-pending-approval"
CANDIDATE_PROVIDER_VERSION = "pending-approval"

#: The evidence envelope's own ``capability`` field uses the key form
#: (``id@version``), matching ``CapabilityResult.capability`` in
#: ``core.result_builder``. ``ExecutionProvenance.capability`` uses the bare
#: id instead, matching that same producer's ``provenance=ExecutionProvenance(
#: capability=manifest.id, ...)`` call.
MATH_CAPABILITY: Literal["math.recognize@1"] = "math.recognize@1"
TABLE_CAPABILITY: Literal["table.recognize@1"] = "table.recognize@1"
MATH_CAPABILITY_ID: Literal["math.recognize"] = "math.recognize"
TABLE_CAPABILITY_ID: Literal["table.recognize"] = "table.recognize"
CAPABILITY_VERSION = 1
MATH_SCHEMA_REF = "artifact/latex@1"
TABLE_SCHEMA_REF = "artifact/table-candidates@1"

#: Declared ``input.media_types`` of the published ``@1`` capability manifests
#: (``capabilities/math.recognize.yaml`` and ``capabilities/table.recognize.yaml``).
#: ``RegionTarget`` / ``RegionPlan`` accept their union; ``_build_evidence`` and
#: ``RecognitionEvidence`` enforce the consuming capability's own set.
MATH_MEDIA_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/tiff")
TABLE_MEDIA_TYPES: tuple[str, ...] = ("image/png", "image/jpeg")
_CAPABILITY_MEDIA_TYPES: dict[
    Literal["math.recognize@1", "table.recognize@1"], tuple[str, ...]
] = {
    MATH_CAPABILITY: MATH_MEDIA_TYPES,
    TABLE_CAPABILITY: TABLE_MEDIA_TYPES,
}

_MEDIA_MAGIC: dict[str, tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/tiff": (b"II*\x00", b"MM\x00*"),
}
MIN_SCALE = 0.1
MAX_SCALE = 8.0
MAX_IMAGE_BYTES = 32 * 1024 * 1024

RecognitionOutcome = Literal["recognized", "legitimate_absence"]


def _load_schema(ref: str) -> dict[str, Any]:
    path = _default_schemas_dir() / schema_filename(ref)
    try:
        text = path.read_text(encoding="utf-8")
        return cast(dict[str, Any], json.loads(text))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ConfigurationError(
            "recognition evidence schema could not be loaded", schema=ref
        ) from exc


class RegionTarget(OperationalDTO):
    """A page region/crop, bound to the document revision it was taken from."""

    document_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    page: int = Field(ge=1)
    bbox: tuple[float, float, float, float]
    media_type: Literal["image/png", "image/jpeg", "image/tiff"]
    scale: float
    input_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @field_validator("bbox")
    @classmethod
    def _valid_bbox(
        cls, value: tuple[float, float, float, float]
    ) -> tuple[float, float, float, float]:
        left, top, right, bottom = value
        if not all(isfinite(coordinate) for coordinate in value):
            raise ValueError("bbox must contain finite numbers")
        if left < 0 or top < 0:
            raise ValueError("bbox must not have negative coordinates")
        if left >= right or top >= bottom:
            raise ValueError("bbox must have left < right and top < bottom")
        return value


class RegionPlan(OperationalDTO):
    """A ``RegionTarget`` whose scale and byte format were validated independently."""

    target: RegionTarget
    validated_scale: float
    validated_media_type: Literal["image/png", "image/jpeg", "image/tiff"]

    @model_validator(mode="after")
    def _check_media_type_matches_target(self) -> RegionPlan:
        if self.validated_media_type != self.target.media_type:
            raise ValueError("validated_media_type must match target.media_type")
        return self


def validate_scale(scale: float) -> float:
    """Validate the requested transform scale, independent of the image bytes."""
    if not isinstance(scale, int | float) or isinstance(scale, bool):
        raise InvalidInputError("scale must be a number", field="scale")
    if not (MIN_SCALE <= scale <= MAX_SCALE):
        raise InvalidInputError(
            f"scale must be between {MIN_SCALE} and {MAX_SCALE}",
            field="scale",
            scale=scale,
        )
    return float(scale)


def validate_region_image_bytes(image_bytes: bytes, media_type: str) -> None:
    """Validate the declared byte format, independent of the transform scale.

    Checks only the format's magic header, not a full decode: deciding whether
    the bytes are usable PNG/JPEG/TIFF content is the provider's job once a
    recognition call is actually authorized and wired.
    """
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise InvalidInputError("region image exceeds the byte limit", field="image_bytes")
    magics = _MEDIA_MAGIC.get(media_type)
    if magics is None:
        raise UnsupportedMediaTypeError(f"unsupported region media type: {media_type}")
    if not any(image_bytes.startswith(magic) for magic in magics):
        raise InvalidInputError(
            "region image bytes do not match the declared media type",
            field="image_bytes",
            media_type=media_type,
        )


def plan_region(target: RegionTarget, image_bytes: bytes) -> RegionPlan:
    """Bind a region/crop target to its bytes, validating scale and format separately."""
    validated_scale = validate_scale(target.scale)
    validate_region_image_bytes(image_bytes, target.media_type)
    if fingerprint_bytes(image_bytes) != target.input_digest:
        raise InvalidInputError(
            "region image bytes do not match the target's input_digest", field="input_digest"
        )
    return RegionPlan(
        target=target, validated_scale=validated_scale, validated_media_type=target.media_type
    )


class RecognitionEvidence(OperationalDTO):
    """Operation evidence bound to a target, revision and provenance.

    Carries one of two non-error outcomes. Invalid output, unavailability and
    cancellation are not represented here: they are raised as the existing
    typed errors (``ProviderOutputInvalidError``, ``ProviderUnavailableError``,
    ``OperationCancelledError``) so a caller handles them the same way it
    already handles those errors elsewhere in the Toolbox.
    """

    capability: Literal["math.recognize@1", "table.recognize@1"]
    target: RegionTarget
    outcome: RecognitionOutcome
    result: dict[str, Any] | None
    provenance: ExecutionProvenance

    @model_validator(mode="after")
    def _check_outcome_result(self) -> RecognitionEvidence:
        if self.outcome == "recognized" and self.result is None:
            raise ValueError("recognized evidence requires a non-null result")
        if self.outcome == "legitimate_absence" and self.result is not None:
            raise ValueError("legitimate_absence evidence must not carry a result")
        return self

    @model_validator(mode="after")
    def _check_capability_media_type(self) -> RecognitionEvidence:
        accepted = _CAPABILITY_MEDIA_TYPES[self.capability]
        if self.target.media_type not in accepted:
            raise ValueError(
                f"{self.capability} does not accept media type {self.target.media_type}"
            )
        return self


def _build_evidence(
    *,
    capability: Literal["math.recognize@1", "table.recognize@1"],
    capability_id: Literal["math.recognize", "table.recognize"],
    schema_ref: str,
    plan: RegionPlan,
    found: bool,
    document: dict[str, Any] | None,
    provenance: ExecutionProvenance,
    operation: CancellableOperation | None,
) -> RecognitionEvidence:
    ensure_not_cancelled(operation)
    if plan.validated_media_type != plan.target.media_type:
        raise InvalidInputError(
            "plan.validated_media_type does not match plan.target.media_type",
            field="plan.validated_media_type",
        )
    accepted_media_types = _CAPABILITY_MEDIA_TYPES[capability]
    if plan.target.media_type not in accepted_media_types:
        raise UnsupportedMediaTypeError(
            f"{capability} does not accept {plan.target.media_type}",
            capability=capability_id,
            media_type=plan.target.media_type,
            accepted=list(accepted_media_types),
        )
    if (
        provenance.capability != capability_id
        or provenance.capability_version != CAPABILITY_VERSION
    ):
        raise InvalidInputError(
            "provenance.capability/capability_version does not match the evidence capability",
            field="provenance.capability",
        )
    if (
        provenance.provider != CANDIDATE_PROVIDER
        or provenance.provider_version != CANDIDATE_PROVIDER_VERSION
    ):
        raise InvalidInputError(
            "provenance.provider/provider_version must use the explicit non-commitment placeholder",
            field="provenance.provider",
        )
    if not found:
        if document is not None:
            raise InvalidInputError(
                "a legitimate-absence outcome (found=False) must not carry a document",
                field="document",
            )
        return RecognitionEvidence(
            capability=capability,
            target=plan.target,
            outcome="legitimate_absence",
            result=None,
            provenance=provenance,
        )
    if document is None:
        raise InvalidInputError("a found result requires a document", field="document")
    try:
        jsonschema.validate(document, _load_schema(schema_ref))
    except jsonschema.ValidationError as error:
        raise ProviderOutputInvalidError(
            f"{capability} output does not conform to {schema_ref}",
            keyword=error.validator,
        ) from None
    ensure_not_cancelled(operation)
    return RecognitionEvidence(
        capability=capability,
        target=plan.target,
        outcome="recognized",
        result=document,
        provenance=provenance,
    )


def build_math_recognition_evidence(
    plan: RegionPlan,
    *,
    found: bool,
    document: dict[str, Any] | None,
    provenance: ExecutionProvenance,
    operation: CancellableOperation | None = None,
) -> RecognitionEvidence:
    """Bind a ``math.recognize@1`` outcome to its region/crop target and provenance.

    ``found=False`` models the legitimate "no formula in this image" answer
    from [Toolbox #118](https://github.com/A11yDevs/acessilia-toolbox/issues/118):
    distinct from a provider failure, and not validated against the LaTeX
    schema. Unavailability and cancellation are the caller's existing
    ``ProviderUnavailableError``/``OperationCancelledError`` paths; this
    function does not call a provider, so it cannot raise them itself except
    through ``ensure_not_cancelled``.
    """
    return _build_evidence(
        capability=MATH_CAPABILITY,
        capability_id=MATH_CAPABILITY_ID,
        schema_ref=MATH_SCHEMA_REF,
        plan=plan,
        found=found,
        document=document,
        provenance=provenance,
        operation=operation,
    )


def build_table_recognition_evidence(
    plan: RegionPlan,
    *,
    found: bool,
    document: dict[str, Any] | None,
    provenance: ExecutionProvenance,
    operation: CancellableOperation | None = None,
) -> RecognitionEvidence:
    """Bind a ``table.recognize@1`` outcome to its region/crop target and provenance.

    ``table.recognize@2`` ([Toolbox #170](
    https://github.com/A11yDevs/acessilia-toolbox/issues/170)) is a proposal,
    not implemented here; this binds only the existing ``@1`` VLM-candidates
    contract.
    """
    return _build_evidence(
        capability=TABLE_CAPABILITY,
        capability_id=TABLE_CAPABILITY_ID,
        schema_ref=TABLE_SCHEMA_REF,
        plan=plan,
        found=found,
        document=document,
        provenance=provenance,
        operation=operation,
    )


__all__ = [
    "CANDIDATE_PROVIDER",
    "CANDIDATE_PROVIDER_VERSION",
    "CAPABILITY_VERSION",
    "MATH_CAPABILITY",
    "MATH_CAPABILITY_ID",
    "TABLE_CAPABILITY",
    "TABLE_CAPABILITY_ID",
    "RecognitionEvidence",
    "RecognitionOutcome",
    "RegionPlan",
    "RegionTarget",
    "build_math_recognition_evidence",
    "build_table_recognition_evidence",
    "plan_region",
    "validate_region_image_bytes",
    "validate_scale",
]
