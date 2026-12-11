"""pdf.render@3: the v2 render surface plus shrink_to, raw_clip and image@3 status."""

from __future__ import annotations

import asyncio
import json
import math
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz
import httpx
import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    PayloadTooLargeError,
    ToolboxError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations import pdf_render
from acessilia_toolbox.operations.pdf_render import (
    MAX_RENDER_INPUT_BYTES,
    RenderV3Request,
    parse_render_v3_request,
)
from acessilia_toolbox.providers.pymupdf_pdf import (
    RENDER_V3_COMPOSITION,
    PyMuPDFProvider,
)
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
IMAGE_V2_REQUIRED = {
    "artifact_id",
    "media_type",
    "size_bytes",
    "page_number",
    "page_count",
    "page_width",
    "page_height",
    "clip",
    "scale",
    "dpi",
    "width_px",
    "height_px",
    "source_media_type",
    "source_filename",
}


def _pdf(pages: int = 2, width: float = 200, height: float = 100) -> bytes:
    doc = fitz.open()
    try:
        for _ in range(pages):
            doc.new_page(width=width, height=height)
        return doc.tobytes()
    finally:
        doc.close()


def _image(filetype: str) -> bytes:
    doc = fitz.open()
    try:
        page = doc.new_page(width=200, height=100)
        # 72 dpi: one page unit per pixel, so the image page is 200 x 100.
        return page.get_pixmap(dpi=72).tobytes(filetype)
    finally:
        doc.close()


def _descriptor(version: str = "1.25") -> ProviderDescriptor:
    return ProviderDescriptor.model_validate(
        {
            "id": "pymupdf-pdf",
            "version": version,
            "capabilities": ["pdf.split", "pdf.render", "document.text.spans"],
        }
    )


def render(payload: bytes | BytesIO, media_type: str = "application/pdf", **params):
    """The image@3 document and its PNG (``None`` on the no-op branch)."""
    result = PyMuPDFProvider(_descriptor()).execute(
        "pdf.render",
        payload,
        filename="doc.pdf" if media_type == "application/pdf" else f"page.{media_type[-3:]}",
        media_type=media_type,
        parameters=params,
        capability_version=3,
    )
    return result.document, (result.outputs[0].payload if result.outputs else None)


def _executor(tmp_path: Path) -> tuple[CapabilityExecutor, FilesystemArtifactStore]:
    adapter = PyMuPDFProvider(_descriptor())
    store = FilesystemArtifactStore(tmp_path)
    executor = CapabilityExecutor(
        CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities"),
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
        store=store,
    )
    return executor, store


class SpyCache:
    """The execution cache, recording every lookup and write it receives."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.writes: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.reads.append(key)
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.writes.append(key)
        self.entries[key] = value


def _validated_executor(
    tmp_path: Path,
) -> tuple[CapabilityExecutor, SpyCache, PyMuPDFProvider]:
    """The real executor over the real manifest, cache and adapter, spying on both."""
    adapter = PyMuPDFProvider(_descriptor())
    cache = SpyCache()
    executor = CapabilityExecutor(
        CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities"),
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
        store=FilesystemArtifactStore(tmp_path),
        cache=cache,
    )
    return executor, cache, adapter


# ── Compatibility with the published version 2 ──────────────────────────


def test_version_2_manifest_and_result_schema_are_unchanged():
    """The published @2 surface is not rewritten to make room for @3."""
    registry = CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities")
    published = registry.get("pdf.render", 2)

    assert published.output.schema_ref == "artifact/image@2"
    assert published.input.schema_ref == "artifact/binary@1"
    assert published.output.by_reference
    assert published.input.media_types == ["application/pdf", "image/png", "image/jpeg"]

    schema = json.loads((PROJECT_ROOT / "schemas/image@2.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == IMAGE_V2_REQUIRED
    # The execution status of @3 is not silently added to the strict @2 schema.
    assert not {"applied", "no_op_reason", "clip_used", "binding"} & set(schema["properties"])


def test_version_2_renders_without_the_version_3_fields():
    result = PyMuPDFProvider(_descriptor()).execute(
        "pdf.render",
        _pdf(),
        filename="doc.pdf",
        media_type="application/pdf",
        parameters={"page_number": 1, "dpi": 72},
        capability_version=2,
    )

    assert set(result.document) == IMAGE_V2_REQUIRED


# ── raw_clip geometry: bounds, origin conversion and tolerance (R3 Q2) ──

#: Coordinates are page units and are reported, not re-derived, but they travel
#: through PyMuPDF's single-precision rectangles: a round trip through the
#: canonical frame is exact to float32, not to float64. This is the pinned
#: tolerance, and it is why the contract never promises exact equality.
TOLERANCE = {"rel": 1e-6, "abs": 1e-5}


def assert_box(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    """Compare page-unit coordinates, and the origin name separately."""
    coordinates = {"left", "top", "right", "bottom"}
    assert set(actual) == set(expected)
    for key in coordinates & set(expected):
        assert actual[key] == pytest.approx(expected[key], **TOLERANCE), key
    if "coord_origin" in expected:
        assert actual["coord_origin"] == expected["coord_origin"]


def test_a_bottom_left_region_round_trips_through_the_canonical_frame():
    """BOTTOMLEFT to TOPLEFT and back is the box that was sent (Q2(d))."""
    sent = {"left": 10.0, "top": 80.0, "right": 60.0, "bottom": 40.0}

    document, _ = render(
        _pdf(), dpi=72, raw_clip={**sent, "coord_origin": "BOTTOMLEFT"}
    )

    # The rendered region is the canonical top-left frame: 100 - 80 to 100 - 40.
    assert_box(
        document["clip"], {"left": 10.0, "top": 20.0, "right": 60.0, "bottom": 60.0}
    )
    # clip_used inverts the same conversion, so it returns what was sent.
    assert_box(document["clip_used"], {**sent, "coord_origin": "BOTTOMLEFT"})
    # And the reported canvas follows the accepted box, not the whole page.
    assert (document["width_px"], document["height_px"]) == (50, 40)


def test_the_round_trip_is_stable_under_repetition():
    """Reflecting twice never drifts: the reported box is carried, not recomputed."""
    sent = {"left": 13.7, "top": 71.3, "right": 61.9, "bottom": 29.4}

    first, _ = render(_pdf(), dpi=72, raw_clip={**sent, "coord_origin": "BOTTOMLEFT"})
    second, _ = render(_pdf(), dpi=72, raw_clip=first["clip_used"])

    assert_box(second["clip"], first["clip"])
    assert_box(second["clip_used"], first["clip_used"])


def test_the_origin_conversion_is_exact_for_fractional_page_units():
    """No rounding is applied to page-unit coordinates, only to the pixel canvas."""
    sent = {"left": 10.1, "top": 70.35, "right": 60.3, "bottom": 30.05}

    document, _ = render(
        _pdf(pages=1, width=200, height=100.25),
        dpi=72,
        raw_clip={**sent, "coord_origin": "BOTTOMLEFT"},
    )

    assert document["page_height"] == pytest.approx(100.25, **TOLERANCE)
    assert_box(
        document["clip"],
        {
            "left": 10.1,
            "top": 100.25 - 70.35,
            "right": 60.3,
            "bottom": 100.25 - 30.05,
        },
    )
    assert_box(document["clip_used"], {**sent, "coord_origin": "BOTTOMLEFT"})
    # The canvas covers every pixel the accepted box touches: at scale 1 PyMuPDF
    # floors the start edge and ceils the end edge, so a fractional region never
    # loses a pixel row or column and never reports a fourth of one.
    clip = document["clip"]
    assert document["width_px"] == math.ceil(clip["right"]) - math.floor(clip["left"])
    assert document["height_px"] == math.ceil(clip["bottom"]) - math.floor(clip["top"])


def test_the_effective_page_is_the_crop_box_not_the_media_box():
    """A page whose CropBox is inset reports and clips in its own page space."""
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.set_cropbox(fitz.Rect(100, 100, 512, 692))
        source = doc.tobytes()
    finally:
        doc.close()

    document, _ = render(source, dpi=72, raw_clip={
        "left": 0, "top": 0, "right": 50, "bottom": 50, "coord_origin": "TOPLEFT",
    })

    # PyMuPDF normalizes the page to the CropBox: 412 x 592, origin at its corner.
    assert (document["page_width"], document["page_height"]) == (412, 592)
    assert_box(document["clip"], {"left": 0, "top": 0, "right": 50, "bottom": 50})
    assert (document["width_px"], document["height_px"]) == (50, 50)


def test_the_region_is_clamped_to_the_effective_page_bounds():
    """Coordinates outside the CropBox are clamped, never resolved on the MediaBox."""
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.set_cropbox(fitz.Rect(100, 100, 512, 692))
        source = doc.tobytes()
    finally:
        doc.close()

    document, _ = render(source, dpi=72, raw_clip={
        "left": 380, "top": 560, "right": 500, "bottom": 700,
        "coord_origin": "TOPLEFT",
    })

    assert_box(
        document["clip"], {"left": 380, "top": 560, "right": 412, "bottom": 592}
    )
    assert_box(
        document["clip_used"],
        {"left": 380, "top": 560, "right": 412, "bottom": 592,
         "coord_origin": "TOPLEFT"},
    )


@pytest.mark.parametrize(
    ("origin", "clip", "clip_used"),
    [
        # Corners name a region: (60, 80) and (10, 40) from the top left.
        ("TOPLEFT", {"left": 10, "top": 40, "right": 60, "bottom": 80},
         {"left": 10, "top": 40, "right": 60, "bottom": 80}),
        # The same pair counted from the bottom is the region 20..60 from the top.
        ("BOTTOMLEFT", {"left": 10, "top": 20, "right": 60, "bottom": 60},
         {"left": 10, "top": 80, "right": 60, "bottom": 40}),
    ],
)
def test_reversed_corners_are_normalized_in_either_origin(origin, clip, clip_used):
    """The order corners are given in is not a contract; the region is."""
    sent = {"left": 60, "top": 80, "right": 10, "bottom": 40}

    document, _ = render(
        _pdf(), dpi=72, raw_clip={**sent, "coord_origin": origin}
    )

    assert_box(document["clip"], clip)
    assert_box(document["clip_used"], {**clip_used, "coord_origin": origin})
    # Either way the region is 50 x 40, so the page is never substituted for it.
    assert (document["width_px"], document["height_px"]) == (50, 40)


def test_a_bottom_left_region_below_the_minimum_side_grows_around_its_centre():
    """The minimum side applies in page space, before the origin is reported back."""
    document, _ = render(
        _pdf(), dpi=72, clip_min_side=10,
        raw_clip={"left": 100, "top": 40, "right": 102, "bottom": 38,
                  "coord_origin": "BOTTOMLEFT"},
    )

    # 40..38 from the bottom is 60..62 from the top: a 2 x 2 box grown to 10 x 10.
    assert_box(
        document["clip"], {"left": 96, "top": 56, "right": 106, "bottom": 66}
    )
    assert_box(
        document["clip_used"],
        {"left": 96, "top": 44, "right": 106, "bottom": 34,
         "coord_origin": "BOTTOMLEFT"},
    )


@pytest.mark.parametrize(
    ("raw_clip", "reason"),
    [
        # Zero area inside the page: nothing to certify, and no no-op.
        ({"left": 50, "top": 50, "right": 50, "bottom": 90,
          "coord_origin": "TOPLEFT"}, "unusable_clip"),
        ({"left": 50, "top": 50, "right": 90, "bottom": 50,
          "coord_origin": "TOPLEFT"}, "unusable_clip"),
        # Zero area only once intersected with the page.
        ({"left": 300, "top": 0, "right": 300, "bottom": 50,
          "coord_origin": "TOPLEFT"}, "unusable_clip"),
        # Outside the bottom-left origin page.
        ({"left": 0, "top": -50, "right": 50, "bottom": 0,
          "coord_origin": "BOTTOMLEFT"}, "unusable_clip"),
    ],
)
def test_a_degenerate_region_is_one_400_and_never_the_whole_page(raw_clip, reason):
    with pytest.raises(InvalidInputError) as raised:
        render(_pdf(), dpi=72, raw_clip=raw_clip)

    assert raised.value.http_status == 400
    assert raised.value.details["reason"] == reason


def test_the_published_max_side_and_clip_combination_still_renders():
    document, _ = render(
        _pdf(), dpi=600, max_side=100, clip={"left": 0, "top": 0, "right": 200, "bottom": 100}
    )

    assert document["applied"] is True
    assert (document["width_px"], document["height_px"]) == (100, 50)


@pytest.mark.parametrize(
    ("filetype", "media_type"), [("png", "image/png"), ("jpeg", "image/jpeg")]
)
def test_raster_inputs_stay_renderable(filetype, media_type):
    document, png = render(_image(filetype), media_type, dpi=72)

    assert document["applied"] is True
    assert document["source_media_type"] == media_type
    assert document["page_count"] == 1
    assert png is not None and png.startswith(b"\x89PNG")


# ── shrink_to ───────────────────────────────────────────────────────────


def test_shrink_to_reduces_the_render_proportionally():
    document, png = render(_pdf(), dpi=150, shrink_to=0.5)

    # shrink_to is the scale in pixels per page unit, and it wins over the dpi
    # scale when it reduces; the output `scale` keeps its published meaning.
    assert document["applied"] is True
    assert document["scale"] == pytest.approx(0.5)
    assert document["dpi"] == pytest.approx(36)
    assert (document["width_px"], document["height_px"]) == (100, 50)
    assert document["clip"] == {"left": 0, "top": 0, "right": 200, "bottom": 100}
    assert png is not None


def test_shrink_to_already_within_the_scale_is_a_no_op_without_an_artifact():
    document, png = render(_pdf(), dpi=36, shrink_to=0.9)

    assert png is None
    assert document["applied"] is False
    assert document["no_op_reason"] == "already_within_scale"
    # No artifact_id and no image metadata: there was no render.
    assert set(document) == {"applied", "no_op_reason", "binding"}


def test_the_no_op_branch_publishes_no_image_artifact(tmp_path: Path):
    executor, _ = _executor(tmp_path)

    result = executor.execute(
        "pdf.render",
        _pdf(),
        filename="doc.pdf",
        media_type="application/pdf",
        parameters={"dpi": 36, "shrink_to": 0.9},
    )

    assert result.document["applied"] is False
    assert [ref.media_type for ref in result.artifacts] == ["application/json"]


def test_the_applied_branch_stores_the_png_by_reference(tmp_path: Path):
    executor, store = _executor(tmp_path)

    result = executor.execute(
        "pdf.render",
        _pdf(),
        filename="doc.pdf",
        media_type="application/pdf",
        parameters={"dpi": 150, "shrink_to": 0.5},
    )

    [png_ref] = [ref for ref in result.artifacts if ref.media_type == "image/png"]
    assert png_ref.artifact_id == result.document["artifact_id"]
    assert store.get(png_ref.artifact_id).startswith(b"\x89PNG")
    assert "image_bytes_base64" not in json.dumps(result.model_dump(mode="json"))


@pytest.mark.parametrize("shrink_to", [0, 1, -0.5, 1.5, "0.5", True, float("nan")])
def test_invalid_shrink_to_bounds_are_refused(shrink_to):
    with pytest.raises(InvalidInputError, match="shrink_to"):
        render(_pdf(), shrink_to=shrink_to)


# ── raw_clip and clip_policy=best_effort ────────────────────────────────


def test_raw_clip_renders_the_requested_region():
    document, _ = render(
        _pdf(), dpi=72,
        raw_clip={"left": 10, "top": 20, "right": 60, "bottom": 40,
                  "coord_origin": "TOPLEFT"},
    )

    assert document["applied"] is True
    assert document["clip"] == {"left": 10, "top": 20, "right": 60, "bottom": 40}
    # clip_used reports the accepted raw_clip in the coordinates it was sent in.
    assert document["clip_used"] == {"left": 10, "top": 20, "right": 60, "bottom": 40,
                                    "coord_origin": "TOPLEFT"}
    assert (document["width_px"], document["height_px"]) == (50, 20)


def test_a_bottom_left_raw_clip_keeps_its_frame_in_clip_used():
    document, _ = render(
        _pdf(), dpi=72, clip_min_side=8,
        raw_clip={"left": 10, "top": 80, "right": 60, "bottom": 40,
                  "coord_origin": "BOTTOMLEFT"},
    )

    # 20..60 from the top is the same region as 80..40 from the bottom.
    assert document["clip"] == {"left": 10, "top": 20, "right": 60, "bottom": 60}
    assert document["clip_used"] == {"left": 10, "top": 80, "right": 60, "bottom": 40,
                                    "coord_origin": "BOTTOMLEFT"}


def test_a_region_below_clip_min_side_is_grown_around_its_centre():
    document, _ = render(
        _pdf(), dpi=72, clip_min_side=10,
        raw_clip={"left": 100, "top": 40, "right": 102, "bottom": 42,
                  "coord_origin": "TOPLEFT"},
    )

    assert document["clip"] == {"left": 96, "top": 36, "right": 106, "bottom": 46}
    assert document["clip_used"] == {"left": 96, "top": 36, "right": 106, "bottom": 46,
                                    "coord_origin": "TOPLEFT"}


def test_the_best_effort_region_stays_inside_the_page():
    document, _ = render(
        _pdf(), dpi=72, clip_min_side=20,
        raw_clip={"left": 0, "top": 0, "right": 2, "bottom": 2, "coord_origin": "TOPLEFT"},
    )

    assert document["clip"] == {"left": 0, "top": 0, "right": 20, "bottom": 20}


def test_a_page_smaller_than_clip_min_side_is_its_own_best_effort_crop():
    document, _ = render(
        _pdf(pages=1, width=3, height=2), dpi=72, clip_min_side=10,
        raw_clip={"left": 0, "top": 0, "right": 1, "bottom": 1, "coord_origin": "TOPLEFT"},
    )

    assert document["clip"] == {"left": 0, "top": 0, "right": 3, "bottom": 2}
    assert (document["width_px"], document["height_px"]) == (3, 2)


@pytest.mark.parametrize(
    ("raw_clip", "field"),
    [
        # Outside the page: best effort never falls back to the whole page.
        ({"left": 300, "top": 0, "right": 400, "bottom": 50, "coord_origin": "TOPLEFT"},
         None),
        ({"left": 0, "top": 0, "right": float("inf"), "bottom": 50,
          "coord_origin": "TOPLEFT"}, None),
        ({"left": 0, "top": 0, "right": 50, "bottom": 50}, "raw_clip"),
        ({"left": 0, "top": 0, "right": 50, "coord_origin": "TOPLEFT"}, "raw_clip"),
        ({"left": 0, "top": 0, "right": 50, "bottom": 50, "coord_origin": "CENTER"},
         "coord_origin"),
        ({"left": 0, "top": 0, "right": 50, "bottom": 50, "coord_origin": "TOPLEFT",
          "unit": "px"}, "raw_clip"),
        ({"left": 0, "top": 0, "right": "50", "bottom": 50, "coord_origin": "TOPLEFT"},
         "coordinates"),
        # An integer too large for a float is not a coordinate either.
        ({"left": 10**400, "top": 0, "right": 50, "bottom": 50,
          "coord_origin": "TOPLEFT"}, "coordinates"),
    ],
)
def test_an_unusable_raw_clip_is_one_400_and_never_a_no_op(raw_clip, field):
    with pytest.raises(InvalidInputError) as raised:
        render(_pdf(), raw_clip=raw_clip)

    assert raised.value.http_status == 400
    assert raised.value.code == "invalid_input"
    assert raised.value.details["reason"] == "unusable_clip"
    if field is not None:
        assert raised.value.details["field"] == field


def test_an_unusable_raw_clip_produces_no_artifact(tmp_path: Path):
    executor, _ = _executor(tmp_path)

    with pytest.raises(InvalidInputError):
        executor.execute(
            "pdf.render",
            _pdf(),
            filename="doc.pdf",
            media_type="application/pdf",
            parameters={"raw_clip": {"left": 300, "top": 0, "right": 400, "bottom": 50,
                                     "coord_origin": "TOPLEFT"}},
        )

    assert list(tmp_path.rglob("*.png")) == []


def test_clip_policy_best_effort_is_the_only_published_policy():
    document, _ = render(
        _pdf(), dpi=72, clip_policy="best_effort",
        raw_clip={"left": 10, "top": 10, "right": 20, "bottom": 20,
                  "coord_origin": "TOPLEFT"},
    )
    assert document["applied"] is True

    with pytest.raises(InvalidInputError, match="clip_policy"):
        render(_pdf(), clip_policy="strict")


# ── Mutual exclusion of the transform groups ────────────────────────────


@pytest.mark.parametrize(
    "params",
    [
        {"shrink_to": 0.5, "raw_clip": {"left": 0, "top": 0, "right": 10, "bottom": 10,
                                        "coord_origin": "TOPLEFT"}},
        {"shrink_to": 0.5, "max_side": 100},
        {"shrink_to": 0.5, "clip": {"left": 0, "top": 0, "right": 10, "bottom": 10}},
        {"raw_clip": {"left": 0, "top": 0, "right": 10, "bottom": 10,
                      "coord_origin": "TOPLEFT"}, "max_side": 100},
        {"raw_clip": {"left": 0, "top": 0, "right": 10, "bottom": 10,
                      "coord_origin": "TOPLEFT"},
         "clip": {"left": 0, "top": 0, "right": 10, "bottom": 10}},
    ],
    ids=["shrink-to+raw-clip", "shrink-to+max-side", "shrink-to+clip",
         "raw-clip+max-side", "raw-clip+clip"],
)
def test_transform_groups_are_mutually_exclusive(params):
    with pytest.raises(InvalidInputError, match="refuses"):
        render(_pdf(), **params)


def test_unknown_parameters_are_refused():
    with pytest.raises(InvalidInputError, match=r"unknown pdf\.render@3 parameters"):
        render(_pdf(), scale=0.5)


@pytest.mark.parametrize(
    "missing", ["left", "top", "right", "bottom", "coord_origin"]
)
def test_raw_clip_requires_all_of_its_companions(missing):
    raw_clip = {"left": 0, "top": 0, "right": 10, "bottom": 10, "coord_origin": "TOPLEFT"}
    del raw_clip[missing]

    with pytest.raises(InvalidInputError) as raised:
        render(_pdf(), raw_clip=raw_clip)

    assert raised.value.details["reason"] == "unusable_clip"


# ── clip is part of the pre-cache contract (#311, RV-03) ───────────────


@pytest.mark.parametrize(
    ("clip", "message"),
    [
        ("0,0,50,50", "object"),
        ({"left": 0, "top": 0, "right": 50, "bottom": 50, "unit": "px"}, "unknown clip"),
        ({"left": 0, "top": 0, "right": 50, "bottom": 50, "origin": "CENTER"}, "origin"),
        ({"left": 0, "top": 0, "right": 50}, "numeric"),
        ({"left": 0, "top": 0, "right": "50", "bottom": 50}, "numeric"),
        ({"left": 0, "top": 0, "right": 50, "bottom": True}, "numeric"),
        ({"left": 0, "top": 0, "right": float("inf"), "bottom": 50}, "finite"),
    ],
    ids=["not-an-object", "unknown-field", "bad-origin", "missing", "string",
         "boolean", "non-finite"],
)
def test_clip_is_refused_by_the_request_contract(clip, message):
    """The published structure rules answer before the page is ever opened."""
    with pytest.raises(InvalidInputError, match=message) as raised:
        parse_render_v3_request(
            _pdf(), filename="doc.pdf", media_type="application/pdf",
            parameters={"clip": clip},
        )

    assert raised.value.http_status == 400
    assert raised.value.code == "invalid_input"


def test_the_request_contract_carries_the_accepted_clip():
    request = parse_render_v3_request(
        _pdf(), filename="doc.pdf", media_type="application/pdf",
        parameters={"clip": {"left": 0, "top": 0, "right": 50, "bottom": 40}},
    )

    assert request.clip == pdf_render.ClipBox(0.0, 0.0, 50.0, 40.0, "TOPLEFT")


def test_an_invalid_clip_never_reaches_the_cache(tmp_path: Path):
    """Covered with a cache spy, like every other v3 parameter."""
    executor, cache, _ = _validated_executor(tmp_path)

    with pytest.raises(InvalidInputError, match="numeric"):
        executor.execute(
            "pdf.render", _pdf(), filename="doc.pdf",
            media_type="application/pdf",
            parameters={"clip": {"left": 0, "top": 0, "right": "50", "bottom": 50}},
        )

    assert (cache.reads, cache.writes) == ([], [])


def test_a_clip_that_misses_the_page_is_still_refused_by_the_page():
    """The parser decides the structure; only the page can decide the region."""
    with pytest.raises(InvalidInputError, match="does not intersect"):
        render(_pdf(), dpi=72, clip={"left": 300, "top": 0, "right": 400, "bottom": 50})


# ── Result version ──────────────────────────────────────────────────────


def test_the_applied_branch_keeps_every_image_2_field():
    document, _ = render(_pdf(), dpi=72)

    assert IMAGE_V2_REQUIRED | {"applied", "binding"} == set(document)
    assert "clip_used" not in document
    assert document["binding"]["versions"]["composition"] == RENDER_V3_COMPOSITION


def test_clip_used_appears_only_for_raw_clip():
    document, _ = render(_pdf(), dpi=72, clip={"left": 0, "top": 0, "right": 50,
                                               "bottom": 50})
    assert "clip_used" not in document

    document, _ = render(
        _pdf(), dpi=72,
        raw_clip={"left": 0, "top": 0, "right": 50, "bottom": 50,
                  "coord_origin": "TOPLEFT"},
    )
    assert "clip_used" in document


# ── Binding, cache identity and input limits ────────────────────────────


def test_the_binding_is_deterministic_and_names_its_versions():
    source = _pdf()
    params = {"page_number": 1, "dpi": 150, "shrink_to": 0.5}

    first, _ = render(source, **params)
    second, _ = render(source, **params)

    binding = first["binding"]
    assert binding == second["binding"]
    assert binding["input_digest"] == fingerprint_bytes(source)
    assert binding["versions"]["composition"] == RENDER_V3_COMPOSITION
    assert binding["versions"]["provider"] == "1.25"
    assert set(binding["versions"]) == {"composition", "provider", "pymupdf"}


def test_the_request_fingerprint_covers_the_parameters_and_the_versions():
    source = _pdf()
    document, _ = render(source, dpi=72)
    versions = document["binding"]["versions"]

    assert document["binding"]["request_fingerprint"] == fingerprint_bytes(
        canonical_json({"request": {"dpi": 72}, "versions": versions}).encode("utf-8")
    )
    # A runtime version change rebinds the same request.
    other = PyMuPDFProvider(_descriptor(version="1.26"))
    changed = other.execute(
        "pdf.render", source, filename="doc.pdf", media_type="application/pdf",
        parameters={"dpi": 72}, capability_version=3,
    ).document
    assert changed["binding"]["request_fingerprint"] != (
        document["binding"]["request_fingerprint"]
    )
    assert changed["binding"]["input_digest"] == document["binding"]["input_digest"]


def test_the_input_digest_is_the_digest_of_the_bytes_rendered():
    source = _pdf()
    document, _ = render(BytesIO(source), dpi=72)

    assert document["binding"]["input_digest"] == fingerprint_bytes(source)


# ── The 32 MiB effective binary ceiling (R3 Q3) ─────────────────────────


def test_the_published_input_limit_is_32_mib():
    assert MAX_RENDER_INPUT_BYTES == 32 * 1024 * 1024


def _padded_pdf(size: int) -> bytes:
    """A one-page PDF padded to exactly ``size`` bytes, importable as a document."""
    source = _pdf(pages=1, width=200, height=100)
    assert len(source) < size
    # Trailing bytes after the last %%EOF are legal filler for a reader.
    filler = b"%" + b"0" * (size - len(source) - 2) + b"\n"
    return source + filler


def test_exactly_32_mib_is_accepted():
    """The ceiling is inclusive: 32 MiB is a valid payload, one more byte is not."""
    source = _padded_pdf(MAX_RENDER_INPUT_BYTES)

    document, png = render(source, dpi=36)

    assert document["applied"] is True
    assert document["binding"]["input_digest"] == fingerprint_bytes(source)
    assert png is not None


def test_one_byte_above_32_mib_is_a_413_payload_too_large():
    source = _padded_pdf(MAX_RENDER_INPUT_BYTES + 1)

    with pytest.raises(PayloadTooLargeError) as raised:
        render(source, dpi=36)

    assert raised.value.http_status == 413
    assert raised.value.code == "payload_too_large"
    assert raised.value.details["max_bytes"] == MAX_RENDER_INPUT_BYTES


def test_the_ceiling_is_the_capability_limit_not_the_deployment_upload_limit(monkeypatch):
    """A tighter published limit reports its own code, distinct from the outer cap."""
    from acessilia_toolbox.core.errors import UploadTooLargeError

    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 64)

    with pytest.raises(PayloadTooLargeError) as raised:
        render(_pdf(), dpi=72)

    assert raised.value.code == "payload_too_large"
    assert raised.value.http_status == UploadTooLargeError.http_status == 413
    assert raised.value.code != UploadTooLargeError.code


def test_an_oversized_stream_is_refused_without_reading_it_all(monkeypatch):
    """One byte past the ceiling decides, so the rest of the stream is untouched."""
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 8)
    source = BytesIO(b"0123456789")

    with pytest.raises(PayloadTooLargeError):
        parse_render_v3_request(
            source, filename="doc.pdf", media_type="application/pdf", parameters={}
        )

    assert source.read(0) == b""


# ── Malformed payloads ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("payload", "media_type"),
    [
        (b"%PDF-1.4 not really a pdf", "application/pdf"),
        (b"\x89PNG\r\n\x1a\n truncated", "image/png"),
        (b"\xff\xd8\xff\xe0 truncated", "image/jpeg"),
        (b"", "application/pdf"),
    ],
    ids=["pdf", "png", "jpeg", "empty"],
)
def test_a_malformed_payload_is_a_400_and_never_a_render(payload, media_type):
    with pytest.raises(InvalidInputError) as raised:
        render(payload, media_type, dpi=72)

    assert raised.value.http_status == 400
    assert raised.value.code == "invalid_input"


def test_a_media_type_the_adapter_cannot_open_is_refused_by_the_contract():
    """Defence in depth: the request contract, not only the manifest, refuses it."""
    with pytest.raises(InvalidInputError, match="cannot open"):
        parse_render_v3_request(
            _pdf(), filename="doc.pdf", media_type="image/tiff", parameters={}
        )


def test_an_unsupported_media_type_never_reaches_the_cache(tmp_path: Path):
    executor, cache, _ = _validated_executor(tmp_path)

    with pytest.raises(ToolboxError):
        executor.execute(
            "pdf.render", _pdf(), filename="doc.pdf",
            media_type="image/tiff", parameters={"dpi": 72},
        )

    assert (cache.reads, cache.writes) == ([], [])


# ── Validated before the execution cache (#302) ─────────────────────────


class ProviderSpy:
    """Records which executor path ran, without changing what it does."""

    def __init__(self) -> None:
        self.validated: list[str] = []
        self.executed: list[Any] = []
        self.reparsed: int = 0


def _patch_provider(monkeypatch) -> ProviderSpy:
    """Spy on the adapter's paths, keeping the real validator and runner.

    The validator declares ``filename`` because that is the rule the executor
    uses to decide whether a request needs it: a catch-all wrapper would not
    receive it.
    """
    spy = ProviderSpy()
    real_validate = PyMuPDFProvider.validate_request
    real_execute_validated = PyMuPDFProvider.execute_validated

    def validate_request(
        self: PyMuPDFProvider,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Any = None,
        filename: str = "",
    ) -> Any:
        spy.validated.append(filename)
        return real_validate(
            self,
            capability_id,
            capability_version,
            payload,
            media_type=media_type,
            parameters=parameters,
            filename=filename,
        )

    def execute_validated(self: PyMuPDFProvider, request: Any) -> Any:
        spy.executed.append(request)
        return real_execute_validated(self, request)

    def execute(self: PyMuPDFProvider, *args: Any, **kwargs: Any) -> Any:
        spy.reparsed += 1
        raise AssertionError("execute() would parse the request again")

    monkeypatch.setattr(PyMuPDFProvider, "validate_request", validate_request)
    monkeypatch.setattr(PyMuPDFProvider, "execute_validated", execute_validated)
    monkeypatch.setattr(PyMuPDFProvider, "execute", execute)
    return spy


@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
def test_an_oversized_input_never_reaches_the_cache(
    monkeypatch, tmp_path: Path, streamed: bool
):
    """The ceiling holds on the upload path and on a streamed body alike."""
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 1024)
    executor, cache, _ = _validated_executor(tmp_path)
    source = _padded_pdf(2048)

    with pytest.raises(PayloadTooLargeError) as raised:
        executor.execute(
            "pdf.render",
            BytesIO(source) if streamed else source,
            filename="doc.pdf",
            media_type="application/pdf",
            parameters={"dpi": 72},
        )

    assert raised.value.code == "payload_too_large"
    assert (cache.reads, cache.writes) == ([], [])


def test_a_rejected_request_never_reaches_the_cache_or_the_provider(
    monkeypatch, tmp_path: Path
):
    executor, cache, _ = _validated_executor(tmp_path)
    spy = _patch_provider(monkeypatch)

    with pytest.raises(InvalidInputError, match="unknown"):
        executor.execute(
            "pdf.render", _pdf(), filename="doc.pdf",
            media_type="application/pdf", parameters={"scale": 0.5},
        )

    assert (cache.reads, cache.writes) == ([], [])
    assert spy.executed == []


def test_an_accepted_request_is_validated_then_executed_from_the_parse(
    monkeypatch, tmp_path: Path
):
    """One parse on a miss, none on the hit: the contract survives a warm entry."""
    executor, cache, _ = _validated_executor(tmp_path)
    spy = _patch_provider(monkeypatch)
    source = _pdf()
    when = {"dpi": 150, "shrink_to": 0.5}

    miss = executor.execute(
        "pdf.render", source, filename="doc.pdf",
        media_type="application/pdf", parameters=when,
    )

    assert len(cache.reads) == 1 and len(cache.writes) == 1
    assert spy.validated == ["doc.pdf"]
    [validated] = spy.executed
    assert isinstance(validated.value, RenderV3Request)
    assert validated.value.filename == "doc.pdf"
    assert validated.value.parameters == when
    assert miss.document["applied"] is True
    assert miss.document["source_filename"] == "doc.pdf"

    hit = executor.execute(
        "pdf.render", source, filename="doc.pdf",
        media_type="application/pdf", parameters=when,
    )

    assert hit.provenance.cache_hit is True
    assert hit.document == miss.document
    # The cache stopped it, but the request was still judged before the lookup.
    assert spy.validated == ["doc.pdf", "doc.pdf"]
    assert len(spy.executed) == 1
    assert spy.reparsed == 0


def test_a_warm_entry_cannot_answer_a_request_the_contract_refuses(
    monkeypatch, tmp_path: Path
):
    """A cached result does not outlive the request contract (#302)."""
    executor, cache, _ = _validated_executor(tmp_path)
    source = _pdf()
    when: dict[str, Any] = {"dpi": 150}
    first = executor.execute(
        "pdf.render", source, filename="doc.pdf",
        media_type="application/pdf", parameters=when,
    )
    assert first.document["applied"] is True
    assert len(cache.writes) == 1

    # The very same bytes and parameters, now above a tightened ceiling.
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 16)

    with pytest.raises(PayloadTooLargeError):
        executor.execute(
            "pdf.render", source, filename="doc.pdf",
            media_type="application/pdf", parameters=when,
        )

    assert len(cache.reads) == 1
    assert cache.writes == cache.writes[:1]


# ── Materialization is scoped to pdf.render@3 (#311, RV-01/RV-02) ──────


def test_only_pdf_render_at_3_needs_bytes_and_the_adapter_still_streams():
    """The transport decision is per capability version, never per adapter."""
    assert PyMuPDFProvider.supports_streaming_input is True
    assert PyMuPDFProvider.pre_cache_validated == frozenset({("pdf.render", 3)})
    assert PyMuPDFProvider.pre_cache_input_ceiling == {
        ("pdf.render", 3): MAX_RENDER_INPUT_BYTES
    }


@pytest.mark.parametrize(
    ("capability", "version", "parameters"),
    [
        ("pdf.split", 1, {"max_pages": 1}),
        ("pdf.render", 1, {"dpi": 72}),
        ("pdf.render", 2, {"dpi": 72}),
        ("document.text.spans", 1, {}),
    ],
    ids=["pdf.split", "pdf.render@1", "pdf.render@2", "document.text.spans"],
)
def test_the_other_pymupdf_operations_still_stream_above_the_memory_budget(
    monkeypatch, tmp_path: Path, capability, version, parameters
):
    """Acceptance for RV-01: the published operations keep their transport.

    The deployment memory budget is far below the payload, which is exactly the
    band that used to be refused with ``upload_too_large`` when the shared
    adapter was byte-only.
    """
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    executor, _, _ = _validated_executor(tmp_path)
    source = _pdf(pages=1)
    assert len(source) > 8

    stream = BytesIO(source)
    result = executor.execute(
        capability,
        stream,
        filename="doc.pdf",
        media_type="application/pdf",
        capability_version=version,
        parameters=parameters,
    )

    assert result.document
    # A streamed input stays caller-owned, the way the upload path hands it over.
    assert stream.closed is False


def test_a_render_3_payload_above_the_memory_budget_is_governed_by_its_ceiling(
    monkeypatch, tmp_path: Path
):
    """Acceptance for RV-02: between the budget and the ceiling is not an error."""
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    executor, cache, _ = _validated_executor(tmp_path)
    source = _pdf(pages=1)
    assert len(source) > 8

    result = executor.execute(
        "pdf.render",
        BytesIO(source),
        filename="doc.pdf",
        media_type="application/pdf",
        parameters={"dpi": 72},
    )

    assert result.document["applied"] is True
    assert len(cache.writes) == 1


def test_one_byte_above_the_memory_budget_is_accepted_for_render_3(
    monkeypatch, tmp_path: Path
):
    """The boundary the review asked for: budget plus one, under the ceiling."""
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "1024")
    executor, _, _ = _validated_executor(tmp_path)
    source = _padded_pdf(1025)

    result = executor.execute(
        "pdf.render",
        BytesIO(source),
        filename="doc.pdf",
        media_type="application/pdf",
        parameters={"dpi": 36},
    )

    assert result.document["applied"] is True


def test_a_render_3_payload_above_its_ceiling_is_payload_too_large_whatever_the_budget(
    monkeypatch, tmp_path: Path
):
    """The capability code answers in the whole band, not the deployment one."""
    from acessilia_toolbox.core.errors import UploadTooLargeError

    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    monkeypatch.setattr(PyMuPDFProvider, "pre_cache_input_ceiling", {("pdf.render", 3): 1024})
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 1024)
    executor, cache, _ = _validated_executor(tmp_path)
    source = _padded_pdf(1025)

    with pytest.raises(PayloadTooLargeError) as raised:
        executor.execute(
            "pdf.render",
            BytesIO(source),
            filename="doc.pdf",
            media_type="application/pdf",
            parameters={"dpi": 72},
        )

    assert raised.value.code == "payload_too_large"
    assert raised.value.code != UploadTooLargeError.code
    assert (cache.reads, cache.writes) == ([], [])


def test_a_render_3_stream_without_a_declared_length_cannot_bypass_the_ceiling(
    monkeypatch, tmp_path: Path
):
    """No content-length means an unmeasured stream, never an unmetered one."""
    monkeypatch.setattr(PyMuPDFProvider, "pre_cache_input_ceiling", {("pdf.render", 3): 1024})
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 1024)
    executor, cache, _ = _validated_executor(tmp_path)

    class Unmeasured(BytesIO):
        """A spool with no usable length, which is what a chunked upload becomes."""

        def __len__(self) -> int:
            raise TypeError("the length of a chunked body is unknown")

    with pytest.raises(PayloadTooLargeError) as raised:
        executor.execute(
            "pdf.render",
            Unmeasured(_padded_pdf(2048)),
            filename="doc.pdf",
            media_type="application/pdf",
            parameters={"dpi": 72},
        )

    assert raised.value.code == "payload_too_large"
    assert (cache.reads, cache.writes) == ([], [])


def test_the_multipart_upload_path_reports_the_capability_code(
    monkeypatch, tmp_path: Path
) -> None:
    """Through REST the payload is the spooled stream, not a byte string."""
    monkeypatch.setattr(PyMuPDFProvider, "pre_cache_input_ceiling", {("pdf.render", 3): 1024})
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 1024)
    app = _rest_app(tmp_path, monkeypatch)

    response = asyncio.run(_post_streamed(app, _padded_pdf(2048)))

    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"
    assert response.json()["details"]["max_bytes"] == 1024


def test_the_multipart_upload_path_still_renders_within_the_ceiling(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(PyMuPDFProvider, "pre_cache_input_ceiling", {("pdf.render", 3): 1024})
    monkeypatch.setattr(pdf_render, "MAX_RENDER_INPUT_BYTES", 1024)
    app = _rest_app(tmp_path, monkeypatch)

    response = asyncio.run(_post_streamed(app, _padded_pdf(900), parameters='{"dpi": 36}'))

    assert response.status_code == 200
    assert response.json()["document"]["applied"] is True


#: A multipart body assembled by hand, so the upload can be sent without a
#: declared length and arrive as a spooled stream, the way REST hands it over.
_BOUNDARY = "acessilia-311"
_CHUNK = 64


def _multipart(pdf: bytes, parameters: str) -> bytes:
    head = (
        f"--{_BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="file"; filename="doc.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode()
    tail = (
        f"\r\n--{_BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="parameters"\r\n\r\n'
        f"{parameters}\r\n--{_BOUNDARY}--\r\n"
    ).encode()
    return head + pdf + tail


def _rest_app(tmp_path: Path, monkeypatch):
    """The real catalogue and the real PyMuPDF adapter behind the REST facade."""
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    capabilities = CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities")
    adapter = PyMuPDFProvider(_descriptor())
    providers = ProviderRegistry([adapter.descriptor])
    return create_app(
        capabilities,
        providers,
        store=FilesystemArtifactStore(tmp_path),
    )


async def _post_streamed(app, pdf: bytes, *, parameters: str = '{"dpi": 72}'):
    """POST the execute endpoint with a chunked body: no content-length, no length."""
    body = _multipart(pdf, parameters)
    pieces = [body[offset : offset + _CHUNK] for offset in range(0, len(body), _CHUNK)]

    async def chunks():
        for piece in pieces:
            yield piece

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://toolbox"
    ) as client:
        return await client.post(
            "/v1/capabilities/pdf.render:execute",
            content=chunks(),
            headers={"content-type": f"multipart/form-data; boundary={_BOUNDARY}"},
        )


# ── The published schema ────────────────────────────────────────────────


def _image_v3_schema() -> dict[str, Any]:
    return json.loads((PROJECT_ROOT / "schemas/image@3.json").read_text(encoding="utf-8"))


def test_the_result_schema_is_a_complete_draft_2020_12_document():
    """R3 publishes a schema, not prose: it compiles as Draft 2020-12."""
    schema = _image_v3_schema()

    Draft202012Validator.check_schema(schema)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:a11y-devs:schema:image:3.0.0"
    assert schema["type"] == "object"
    # Both branches are explicit and closed, each with its own required list.
    branches = [schema["$defs"][ref["$ref"].rsplit("/", 1)[-1]] for ref in schema["oneOf"]]
    assert [set(branch["properties"]) >= {"applied", "binding"} for branch in branches]
    assert all(branch["additionalProperties"] is False for branch in branches)
    assert "artifact_id" in schema["$defs"]["applied"]["required"]
    assert "artifact_id" not in schema["$defs"]["no_op"]["required"]


def test_the_result_schema_accepts_both_branches_of_a_real_result():
    validator = Draft202012Validator(_image_v3_schema())

    applied, _ = render(_pdf(), dpi=150, shrink_to=0.5)
    no_op, _ = render(_pdf(), dpi=36, shrink_to=0.9)
    cropped, _ = render(
        _pdf(), dpi=72,
        raw_clip={"left": 10, "top": 20, "right": 60, "bottom": 40,
                  "coord_origin": "BOTTOMLEFT"},
    )

    for document in (applied, no_op, cropped):
        validator.validate(document)
    assert applied["applied"] is True
    assert no_op["applied"] is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda document: document.pop("binding"),
        lambda document: document.pop("artifact_id"),
        lambda document: document.update(unexpected=True),
        lambda document: document.update(no_op_reason="already_within_scale"),
        lambda document: document.update(applied=False),
    ],
    ids=["no-binding", "no-artifact-id", "extra-field", "no-op-reason", "not-applied"],
)
def test_the_result_schema_refuses_a_document_outside_the_contract(mutate):
    validator = Draft202012Validator(_image_v3_schema())
    document, _ = render(_pdf(), dpi=150, shrink_to=0.5)
    mutate(document)

    with pytest.raises(ValidationError):
        validator.validate(document)


def test_the_no_op_branch_is_closed_to_image_metadata():
    validator = Draft202012Validator(_image_v3_schema())
    no_op, _ = render(_pdf(), dpi=36, shrink_to=0.9)

    with pytest.raises(ValidationError):
        validator.validate(dict(no_op, width_px=1))


# ── Generated contract ──────────────────────────────────────────────────


def test_the_generated_contract_publishes_version_3():
    contract = json.loads(
        (PROJECT_ROOT / "contract/toolbox-contract.json").read_text(encoding="utf-8")
    )
    entry = next(
        item for item in contract["capabilities"]
        if (item["id"], item["version"]) == ("pdf.render", 3)
    )

    assert entry["output"] == {
        "schema": "artifact/image@3",
        "media_types": ["image/png"],
        "by_reference": True,
    }
    assert entry["input"]["media_types"] == ["application/pdf", "image/png", "image/jpeg"]
    refs = {item["ref"]: item for item in contract["schema_refs"]}
    assert refs["artifact/image@3"]["file"] == "schemas/image@3.json"


@pytest.mark.parametrize(
    "name", ["default", "music", "nougat"]
)
def test_the_derived_provider_configs_carry_the_version_3_provider(name):
    text = (PROJECT_ROOT / f"deploy/providers-config.{name}.yaml").read_text(encoding="utf-8")

    assert "id: pymupdf-pdf" in text
    assert "version: '1.25'" in text
