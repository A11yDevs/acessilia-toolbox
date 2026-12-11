"""The ``math.recognize@2`` contract (A11yDevs/acessilia#1131, C-08).

``math.recognize@2`` is a new version of the published ``math.recognize@1``, not
a change to it: version 1 keeps its three providers, its 300-second hint and its
``artifact/latex@1`` result. This version recognizes one image supplied by
artifact reference and returns ``artifact/math-recognition-result@2``.

Three rules live here, so one place owns them:

- the request parameters are a closed object: ``region_target``,
  ``text_layer_hint``, ``separate_equation_number`` and the executor's shared
  ``auto_rotate`` switch. Nothing else is accepted, and nothing is defaulted
  into a value the caller did not send.
- the outcome taxonomy. ``recognized`` carries at least one ranked candidate;
  ``legitimate_absence`` carries no candidate and an empty equation number, and
  is emitted only when the recognition provider states that absence
  explicitly. An empty or missing LaTeX without that explicit statement is
  ``ProviderOutputInvalidError`` (502, ADR-0040), never an inferred absence
  (A11yDevs/acessilia-toolbox#118, A11yDevs/acessilia#1131 §3.3).
- the provenance this capability can assert. The provider names itself, the
  version it reported and the shared algorithm version, and claims
  ``recognition_mode="remote_ocr"``. ``cache_hit`` and the ``cache_only`` mode
  belong to the cache layer, which rewrites both in the served copy on a hit
  (``acessilia_toolbox.core.cache_observed_fields``); the stored entry keeps the
  values of the execution that produced it. ``crop_only`` and ``vlm_fallback``
  are the caller's own execution evidence and never appear in a Toolbox result
  (§3.3, risk R10).

Candidate ranking, delimiter stripping, equation-number separation and
text-layer comparison are the shared algorithms of ``acessilia-docstruct``
(ADR-0032), not a copy of them: ``ranked_latex_candidates``, ``bare_latex``,
``split_equation_number`` and ``latex_text_agreement``. That library version is
part of the cache identity for this pair.

Errors reuse the published taxonomy: ``InvalidInputError`` (400),
``UnsupportedMediaTypeError`` (415), ``ProviderOutputInvalidError`` (502),
``ProviderUnavailableError`` (503) and the terminal
``OperationCancelledError`` (409, ``operation_cancelled``), never 499.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any

from docstruct.text.equations import split_equation_number
from docstruct.text.latex import (
    bare_latex,
    latex_text_agreement,
    ranked_latex_candidates,
)

from acessilia_toolbox.core.errors import InvalidInputError, ProviderOutputInvalidError

#: The version of ``acessilia-docstruct`` the shared algorithms and the cache
#: identity of this pair are bound to.
DOCSTRUCT_VERSION = version("acessilia-docstruct")

CAPABILITY_ID = "math.recognize"
CAPABILITY_VERSION = 2
#: The ``contract`` member every result carries.
CONTRACT = "math-recognition@2"
#: The media types ``math.recognize`` opens, as the manifest declares them.
MEDIA_TYPES = ("image/png", "image/jpeg", "image/tiff")
#: Every parameter this version accepts; the object is closed.
PARAMETERS = frozenset(
    {"region_target", "text_layer_hint", "separate_equation_number", "auto_rotate"}
)
REGION_TARGET_KEYS = frozenset(
    {"document_id", "revision", "page", "bbox", "scale", "input_digest"}
)
#: Upper bound of the ranked list this version publishes.
MAX_CANDIDATES = 16
#: The only two recognition modes a Toolbox result may carry (§3.3).
RECOGNITION_MODES = ("remote_ocr", "cache_only")
PROVIDER_MODE = "remote_ocr"

RECOGNIZED = "recognized"
LEGITIMATE_ABSENCE = "legitimate_absence"
#: The only values an explicit provider ``outcome`` may take.
OUTCOMES = (RECOGNIZED, LEGITIMATE_ABSENCE)


@dataclass(frozen=True)
class RegionTargetV2:
    """The optional region context, exactly as the caller declared it.

    The same rules the F3 region fixtures publish apply here: a positive page, a
    finite and ordered rectangle, a finite scale and an explicit digest. What
    the Toolbox deliberately does not do is decide whether the digest is still
    current for that document revision — that correlation is the caller's, per
    A11yDevs/acessilia#1131 §4.4 — so the value is echoed and never restated.
    """

    document_id: str
    revision: str
    page: int
    bbox: tuple[float, float, float, float]
    scale: float
    input_digest: str


@dataclass(frozen=True)
class MathRecognizeV2Request:
    """A ``math.recognize@2`` request that satisfies its contract."""

    media_type: str
    region_target: RegionTargetV2 | None
    text_layer_hint: str | None
    separate_equation_number: bool
    #: The parameters as received, for the binding and its fingerprint.
    parameters: dict[str, Any]


def parse_math_recognize_v2_request(
    *,
    media_type: str,
    parameters: Mapping[str, Any] | None,
) -> MathRecognizeV2Request:
    """Validate one ``math.recognize@2`` request, or refuse it with its 400.

    The image itself needs no parsing here: an unsupported media type is the
    executor's ``UnsupportedMediaTypeError`` (415) from the manifest, and an
    empty or unknown artifact reference is resolved before the provider runs.
    """
    params = dict(parameters or {})
    _reject_unknown_parameters(params)
    return MathRecognizeV2Request(
        media_type=media_type,
        region_target=_region_target(params.get("region_target")),
        text_layer_hint=_text_layer_hint(params.get("text_layer_hint")),
        separate_equation_number=_separate_equation_number(
            params.get("separate_equation_number")
        ),
        parameters=params,
    )


def _reject_unknown_parameters(params: Mapping[str, Any]) -> None:
    """The parameter object is closed: an unknown name is never ignored."""
    unknown = sorted(set(params) - PARAMETERS)
    if unknown:
        raise InvalidInputError(
            f"unknown math.recognize@2 parameters: {unknown}", unknown=unknown
        )


def _region_target(value: Any) -> RegionTargetV2 | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise InvalidInputError("region_target must be an object", field="region_target")
    unknown = sorted(set(value) - REGION_TARGET_KEYS)
    if unknown:
        raise InvalidInputError(
            "unknown region_target fields", field="region_target", unknown=unknown
        )
    missing = sorted(REGION_TARGET_KEYS - set(value))
    if missing:
        raise InvalidInputError(
            "region_target is missing required fields",
            field="region_target",
            missing=missing,
        )
    return RegionTargetV2(
        document_id=_text(value["document_id"], "region_target.document_id"),
        revision=_text(value["revision"], "region_target.revision"),
        page=_page(value["page"]),
        bbox=_bbox(value["bbox"]),
        scale=_finite(value["scale"], "region_target.scale"),
        input_digest=_digest(value["input_digest"]),
    )


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidInputError(f"{field} must be a non-empty string", field=field)
    return value


def _text_layer_hint(value: Any) -> str | None:
    """The text-layer reading the recognition can be compared against."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInputError("text_layer_hint must be a string", field="text_layer_hint")
    hint = value.strip()
    return hint or None


def _separate_equation_number(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, bool):
        raise InvalidInputError(
            "separate_equation_number must be a boolean",
            field="separate_equation_number",
        )
    return value


def _page(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidInputError(
            "region_target.page must be an integer of at least 1", field="region_target.page"
        )
    return int(value)


def _finite(value: Any, field: str) -> float:
    """A finite number: ``bool`` is not one, and neither is a numeric string."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidInputError(f"{field} must be a finite number", field=field)
    number = float(value)
    if not math.isfinite(number):
        raise InvalidInputError(f"{field} must be a finite number", field=field)
    return number


def _bbox(value: Any) -> tuple[float, float, float, float]:
    if not isinstance(value, list | tuple) or len(value) != 4:
        raise InvalidInputError(
            "region_target.bbox must be four numbers", field="region_target.bbox"
        )
    left, top, right, bottom = (
        _finite(coordinate, "region_target.bbox") for coordinate in value
    )
    if left < 0 or top < 0:
        raise InvalidInputError(
            "region_target.bbox must not have negative coordinates",
            field="region_target.bbox",
        )
    if left >= right or top >= bottom:
        raise InvalidInputError(
            "region_target.bbox must have left < right and top < bottom",
            field="region_target.bbox",
        )
    return (left, top, right, bottom)


def _digest(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 71
        or not value.startswith("sha256:")
        or any(character not in "0123456789abcdef" for character in value[7:])
    ):
        raise InvalidInputError(
            "region_target.input_digest must be a sha256 digest of 64 lowercase hex digits",
            field="region_target.input_digest",
        )
    return value


def build_math_recognition_document(
    response: Mapping[str, Any],
    request: MathRecognizeV2Request,
    *,
    provider: str,
    provider_version: str,
) -> dict[str, Any]:
    """Map one recognition provider response onto ``math-recognition@2``.

    Only an explicit provider statement can produce ``legitimate_absence``: the
    response must carry ``outcome`` with that value. A response without the
    statement still recognizes a present ``latex``, because the LaTeX is the
    positive evidence; a response whose LaTeX is empty or missing without the
    statement is invalid output (502), never absence.
    """
    statement = _explicit_outcome(response, provider=provider)
    latex = response.get("latex")
    if latex is not None and not isinstance(latex, str):
        raise _invalid_output(provider, "latex must be a string")
    expression = bare_latex(latex) if isinstance(latex, str) else ""

    if statement == LEGITIMATE_ABSENCE:
        if expression:
            raise _invalid_output(
                provider,
                "a legitimate_absence response must not carry a recognized expression",
            )
        return _document(
            LEGITIMATE_ABSENCE, [], {"label": "", "stripped_latex": ""},
            request, provider, provider_version,
        )
    if not expression:
        raise _invalid_output(
            provider,
            "the recognition response carries no LaTeX and no explicit "
            "legitimate_absence outcome",
        )

    stripped, label = _split_equation_number(expression, request.separate_equation_number)
    confidence = _confidence(response.get("confidence"), provider=provider)
    candidates = ranked_latex_candidates(
        [{"latex": stripped, "confidence": confidence}]
    )[:MAX_CANDIDATES]
    return _document(
        RECOGNIZED,
        [
            {**candidate, "text_layer_agreement": _agreement(candidate, request)}
            for candidate in candidates
        ],
        {"label": label or "", "stripped_latex": stripped},
        request,
        provider,
        provider_version,
    )


def _document(
    outcome: str,
    candidates: list[dict[str, Any]],
    equation_number: dict[str, str],
    request: MathRecognizeV2Request,
    provider: str,
    provider_version: str,
) -> dict[str, Any]:
    """One result document; the target is added only when it was requested."""
    document: dict[str, Any] = {
        "contract": CONTRACT,
        "outcome": outcome,
        "candidates": candidates,
        "equation_number": equation_number,
        "provenance": _provenance(provider, provider_version),
    }
    target = _target(request)
    if target is not None:
        document["target"] = target
    return document


def _explicit_outcome(response: Mapping[str, Any], *, provider: str) -> str | None:
    """The provider's own statement, or ``None`` when it makes none.

    No statement is not an outcome: without one the LaTeX decides, which is why
    an empty reading ends in 502 rather than in an absence this capability
    would have inferred.
    """
    if response.get("outcome") is None:
        return None
    outcome = response["outcome"]
    if outcome not in OUTCOMES:
        raise _invalid_output(provider, f"outcome must be one of {list(OUTCOMES)}")
    return str(outcome)


def _split_equation_number(expression: str, separate: bool) -> tuple[str, str | None]:
    """Separate a trailing equation number, when the caller asked for it."""
    if not separate:
        return expression, None
    stripped, label = split_equation_number(expression)
    return stripped, label


def _confidence(value: Any, *, provider: str) -> float | None:
    """The provider's own score, when it reports one; never a substitute."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _invalid_output(provider, "confidence must be a number between 0 and 1")
    score = float(value)
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise _invalid_output(provider, "confidence must be a number between 0 and 1")
    return score


def _agreement(candidate: Mapping[str, Any], request: MathRecognizeV2Request) -> float | None:
    """How far this reading agrees with the supplied text layer.

    Without a hint there is nothing to compare, so the member is null: an
    observation the capability did not make is not published as a disagreement.
    """
    if request.text_layer_hint is None:
        return None
    return latex_text_agreement(str(candidate["latex"]), request.text_layer_hint)


def _target(request: MathRecognizeV2Request) -> dict[str, Any] | None:
    """The requested region, echoed; absent when the request carried none."""
    target = request.region_target
    if target is None:
        return None
    return {
        "document_id": target.document_id,
        "revision": target.revision,
        "page": target.page,
        "bbox": list(target.bbox),
        "media_type": request.media_type,
        "scale": target.scale,
        "input_digest": target.input_digest,
    }


def _provenance(provider: str, provider_version: str) -> dict[str, Any]:
    """What the provider path can assert; the cache layer owns the hit."""
    return {
        "capability": CAPABILITY_ID,
        "capability_version": CAPABILITY_VERSION,
        "provider": provider,
        "provider_version": provider_version,
        "docstruct_version": DOCSTRUCT_VERSION,
        "cache_hit": False,
        "recognition_mode": PROVIDER_MODE,
    }


def _invalid_output(provider: str, reason: str) -> ProviderOutputInvalidError:
    """ADR-0040: output this contract cannot interpret is 502, never absence."""
    return ProviderOutputInvalidError(
        f"{provider} returned output that math.recognize@2 cannot interpret: {reason}",
        provider=provider,
        capability=CAPABILITY_ID,
        capability_version=CAPABILITY_VERSION,
    )


__all__ = [
    "CAPABILITY_ID",
    "CAPABILITY_VERSION",
    "CONTRACT",
    "DOCSTRUCT_VERSION",
    "LEGITIMATE_ABSENCE",
    "MAX_CANDIDATES",
    "MEDIA_TYPES",
    "OUTCOMES",
    "PARAMETERS",
    "PROVIDER_MODE",
    "RECOGNITION_MODES",
    "RECOGNIZED",
    "REGION_TARGET_KEYS",
    "MathRecognizeV2Request",
    "RegionTargetV2",
    "build_math_recognition_document",
    "parse_math_recognize_v2_request",
]
