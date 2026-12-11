"""The ``pdf.render@3`` request contract (A11yDevs/acessilia#1131, C-08).

``pdf.render@3`` is an additive revision of the published ``pdf.render@2``. Its
body stays an ``artifact/binary@1`` upload or artifact reference, so the request
contract is the closed parameter object plus the effective binary size, not a
JSON document; the result contract is ``artifact/image@3``.

Both halves are enforced here so one place owns them:

- the 32 MiB effective binary ceiling (R3 Q3), checked before the execution
  cache and the provider, because a warm entry never reaches the adapter and the
  limit has to hold on a cache hit too (#302);
- the parameter rules, including the transform groups that exclude each other,
  the published ``clip`` structure (shared with ``pdf.render@2``) and the
  ``raw_clip`` geometry the provider then adjusts against the real page. Every
  parameter is decidable from the request alone, so none of them waits for the
  cache lookup (A11yDevs/acessilia-toolbox#311, RV-03).

Errors reuse the published taxonomy. Over the ceiling is ``payload_too_large``
(413), the capability's own limit, which stays distinct from
``upload_too_large`` (413), the deployment upload barrier that no capability
replaces. An unusable ``raw_clip`` is one ``invalid_input`` (400) with
``reason="unusable_clip"`` and nothing else (DQ-2): never the whole page and
never a no-op. Every other rule is ``invalid_input`` (400).

``pdf.render@2`` and its ``artifact/image@2`` result are untouched by any of
this; they keep their own published limits and behavior.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, BinaryIO

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.core.input_memory import read_within

#: R3 Q3: the effective binary payload ``pdf.render@3`` accepts, in bytes.
MAX_RENDER_INPUT_BYTES = 32 * 1024 * 1024
#: Bounds of ``max_side``, in pixels, shared with ``pdf.render@1`` and ``@2``.
MAX_SIDE_RANGE = (16, 10_000)
#: Bounds of ``page_number``, shared with ``pdf.render@1`` and ``@2``.
PAGE_NUMBER_MAX = 1_000_000
#: The media types ``pdf.render`` opens, as the manifest declares them.
MEDIA_TYPES = ("application/pdf", "image/png", "image/jpeg")
#: Bounds of ``dpi``, shared with ``pdf.render@1`` and ``@2``.
DPI_RANGE = (1, 600)
#: The coordinate origins ``raw_clip`` accepts, explicitly, never inferred.
CLIP_ORIGINS = ("TOPLEFT", "BOTTOMLEFT")
#: The only ``clip_policy`` this version publishes.
CLIP_POLICIES = frozenset({"best_effort"})
#: Default and floor of ``clip_min_side``, in page units (R3 Q2(a)).
CLIP_MIN_SIDE_DEFAULT = 4.0
CLIP_MIN_SIDE_FLOOR = 1.0
RAW_CLIP_KEYS = frozenset({"left", "top", "right", "bottom", "coord_origin"})
#: Every parameter ``pdf.render@3`` accepts; the object is closed.
PARAMETERS = frozenset({
    "page_number", "dpi", "max_side", "clip",
    "shrink_to", "raw_clip", "clip_min_side", "clip_policy",
})
#: Transform groups that cannot be combined: each describes the same render size
#: or region in a different currency. The published ``max_side`` + ``clip`` pair
#: of version 2 is not one of them.
EXCLUSIVE_GROUPS = (
    ("shrink_to", "raw_clip"),
    ("shrink_to", "max_side"),
    ("shrink_to", "clip"),
    ("raw_clip", "max_side"),
    ("raw_clip", "clip"),
)


@dataclass(frozen=True)
class ClipBox:
    """The published ``clip`` region: four finite page-space coordinates and an origin."""

    left: float
    top: float
    right: float
    bottom: float
    origin: str


@dataclass(frozen=True)
class RawClipBox:
    """A ``raw_clip`` region: finite, in the origin the caller asked in."""

    left: float
    top: float
    right: float
    bottom: float
    coord_origin: str


@dataclass(frozen=True)
class RenderV3Request:
    """A ``pdf.render@3`` request that satisfies its whole contract.

    ``payload`` is the effective binary input, already within the ceiling: the
    request is complete without the executor's context, which is what lets the
    validator run before the cache.
    """

    payload: bytes
    filename: str
    media_type: str
    page_number: int
    dpi: int
    max_side: int | None
    clip: ClipBox | None
    shrink_to: float | None
    raw_clip: RawClipBox | None
    clip_min_side: float
    clip_policy: str
    #: The parameters as received, for the binding and its fingerprint.
    parameters: dict[str, Any]


def read_binary_input(payload: bytes | BinaryIO) -> bytes:
    """Materialize the effective binary input, within the published ceiling."""
    return read_within(payload, MAX_RENDER_INPUT_BYTES)


def parse_render_v3_request(
    payload: bytes | BinaryIO,
    *,
    filename: str,
    media_type: str,
    parameters: Mapping[str, Any] | None,
) -> RenderV3Request:
    """Validate one ``pdf.render@3`` request, or refuse it with its typed error."""
    data = read_binary_input(payload)
    params = dict(parameters or {})
    _reject_unknown_parameters(params)
    _reject_exclusive_groups(params)
    if media_type not in MEDIA_TYPES:
        raise InvalidInputError(f"pdf.render@3 cannot open {media_type}")
    return RenderV3Request(
        payload=data,
        filename=filename,
        media_type=media_type,
        page_number=_bounded_integer(params, "page_number", 1, 1, PAGE_NUMBER_MAX),
        dpi=_bounded_integer(params, "dpi", 150, *DPI_RANGE),
        max_side=_max_side(params),
        clip=parse_clip(params.get("clip")),
        shrink_to=_shrink_to(params),
        raw_clip=_raw_clip(params),
        clip_min_side=_clip_min_side(params),
        clip_policy=_clip_policy(params),
        parameters=params,
    )


def _reject_unknown_parameters(params: Mapping[str, Any]) -> None:
    """The parameter object is closed: an unknown name is never ignored."""
    unknown = sorted(set(params) - PARAMETERS)
    if unknown:
        raise InvalidInputError(
            f"unknown pdf.render@3 parameters: {unknown}", unknown=unknown
        )


def _reject_exclusive_groups(params: Mapping[str, Any]) -> None:
    """Each transform group describes the same thing, so at most one is sent."""
    for first, second in EXCLUSIVE_GROUPS:
        if first in params and second in params:
            raise InvalidInputError(
                f"pdf.render@3 refuses to combine {first} with {second}",
                first=first,
                second=second,
            )


def parse_clip(
    clip: Mapping[str, Any] | None, *, provider: str | None = None
) -> ClipBox | None:
    """Validate the published ``clip`` parameter, shared with ``pdf.render@2``.

    The structural rules are the version-2 ones, unchanged: the object is
    closed to ``left``, ``top``, ``right``, ``bottom`` and ``origin``; the
    origin is explicit when given; and the four coordinates are finite numbers,
    never numeric strings and never booleans. Whether the region reaches the
    page is a question for the page, so it stays in the renderer.
    """
    if clip is None:
        return None
    details = {"provider": provider} if provider is not None else {}
    if not isinstance(clip, Mapping):
        raise InvalidInputError("clip must be an object", **details)
    unknown = set(clip) - {"left", "top", "right", "bottom", "origin"}
    if unknown:
        raise InvalidInputError(f"unknown clip fields: {sorted(unknown)}", **details)
    origin = clip.get("origin", "TOPLEFT")
    if origin not in CLIP_ORIGINS:
        raise InvalidInputError(
            f"clip.origin must be one of {sorted(CLIP_ORIGINS)}", **details
        )
    coordinates: list[float] = []
    for key in ("left", "top", "right", "bottom"):
        value = clip.get(key)
        # Strict like the other parameters: no numeric strings, and bool is not a number.
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise InvalidInputError(
                "clip needs numeric left, top, right and bottom", **details
            )
        if not math.isfinite(value):
            raise InvalidInputError("clip coordinates must be finite", **details)
        coordinates.append(float(value))
    left, top, right, bottom = coordinates
    return ClipBox(left, top, right, bottom, str(origin))


def _number(value: Any, name: str, *, unusable: bool = False) -> float:
    """A finite number: ``bool`` is not one, and neither is a numeric string.

    ``unusable`` reports the refusal as ``unusable_clip``, so a coordinate the
    contract cannot interpret is one 400 and never the whole page.
    """
    number: float | None = None
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            # An integer too large for a float is not a page coordinate either.
            number = None
    if number is None or not math.isfinite(number):
        if unusable:
            raise _unusable_clip(field="coordinates")
        raise InvalidInputError(f"{name} must be a finite number")
    return number


def _bounded_integer(
    params: Mapping[str, Any],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    value = params.get(name, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise InvalidInputError(
            f"{name} must be an integer between {minimum} and {maximum}"
        )
    return int(value)


def _max_side(params: Mapping[str, Any]) -> int | None:
    value = params.get("max_side")
    if value is None:
        return None
    low, high = MAX_SIDE_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise InvalidInputError(f"max_side must be an integer between {low} and {high}")
    return int(value)


def _shrink_to(params: Mapping[str, Any]) -> float | None:
    """The proportional reduction bound, in pixels per page unit, exclusive."""
    if "shrink_to" not in params:
        return None
    value = _number(params["shrink_to"], "shrink_to")
    if not 0 < value < 1:
        raise InvalidInputError(
            "shrink_to must be a finite number greater than 0 and less than 1"
        )
    return value


def _clip_min_side(params: Mapping[str, Any]) -> float:
    """The smallest side, in page units, the best-effort crop keeps."""
    if "clip_min_side" not in params:
        return CLIP_MIN_SIDE_DEFAULT
    value = _number(params["clip_min_side"], "clip_min_side")
    if value < CLIP_MIN_SIDE_FLOOR:
        raise InvalidInputError(
            f"clip_min_side must be a finite number of at least {CLIP_MIN_SIDE_FLOOR:g}"
        )
    return value


def _clip_policy(params: Mapping[str, Any]) -> str:
    value = params.get("clip_policy", "best_effort")
    if value not in CLIP_POLICIES:
        raise InvalidInputError(f"clip_policy must be one of {sorted(CLIP_POLICIES)}")
    return str(value)


def _unusable_clip(**details: Any) -> InvalidInputError:
    """DQ-2: an unusable raw_clip is one 400, never a no-op and never the whole page."""
    return InvalidInputError(
        "raw_clip cannot be used as a render region", reason="unusable_clip", **details
    )


def _raw_clip(params: Mapping[str, Any]) -> RawClipBox | None:
    """Validate the shape of ``raw_clip``; the page decides whether it is usable.

    Reversed corners are a region, not an error: the render normalizes them. A
    shape, origin or value the contract cannot interpret is ``unusable_clip``,
    so the caller never learns which of the two equal refusals it got.
    """
    if "raw_clip" not in params:
        return None
    raw_clip = params["raw_clip"]
    if not isinstance(raw_clip, Mapping):
        raise _unusable_clip(field="raw_clip")
    unknown = sorted(set(raw_clip) - RAW_CLIP_KEYS)
    if unknown:
        raise _unusable_clip(field="raw_clip", unknown=unknown)
    missing = sorted(RAW_CLIP_KEYS - set(raw_clip))
    if missing:
        raise _unusable_clip(field="raw_clip", missing=missing)
    origin = raw_clip["coord_origin"]
    if origin not in CLIP_ORIGINS:
        raise _unusable_clip(field="coord_origin")
    left = _number(raw_clip["left"], "left", unusable=True)
    top = _number(raw_clip["top"], "top", unusable=True)
    right = _number(raw_clip["right"], "right", unusable=True)
    bottom = _number(raw_clip["bottom"], "bottom", unusable=True)
    return RawClipBox(left, top, right, bottom, str(origin))


__all__ = [
    "CLIP_MIN_SIDE_DEFAULT",
    "CLIP_ORIGINS",
    "CLIP_POLICIES",
    "DPI_RANGE",
    "EXCLUSIVE_GROUPS",
    "MAX_RENDER_INPUT_BYTES",
    "MAX_SIDE_RANGE",
    "MEDIA_TYPES",
    "PAGE_NUMBER_MAX",
    "PARAMETERS",
    "RAW_CLIP_KEYS",
    "ClipBox",
    "RawClipBox",
    "RenderV3Request",
    "parse_clip",
    "parse_render_v3_request",
    "read_binary_input",
]
