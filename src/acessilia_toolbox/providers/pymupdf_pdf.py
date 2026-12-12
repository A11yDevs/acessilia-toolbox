"""PyMuPDF provider adapter for PDF operations (split and render).

Thin adapter that uses PyMuPDF (fitz) directly for deterministic PDF
operations: splitting multi-page PDFs into single pages and rendering
pages to PNG images.

``pdf.render`` has three contracts. Version 1 renders a PDF page at a DPI and
returns it inline as base64. Version 2 also takes PNG and JPEG inputs, an
optional ``clip`` region and a ``max_side`` bound, and returns the PNG as a
binary output that the executor stores as an artifact, together with the
transformation actually applied. Version 3 keeps that request surface and
adds the ``shrink_to`` proportional reduction, the best-effort ``raw_clip``
crop and the execution status of ``artifact/image@3``, including a no-op
branch when the requested scale is already within the shrink bound; the
published version 2 and ``artifact/image@2`` are unchanged (see
docs/pdf-render.md).

Version 3 is also the one contract that must hold on a cache hit, so this
adapter validates it before the executor reads the execution cache (#302):
``operations.pdf_render`` owns that contract and this class only runs it. That
scoping is per capability version, not per adapter: ``pdf.split``,
``pdf.render@1/@2`` and ``document.text.spans`` keep streaming up to the
deployment upload cap and only ``pdf.render@3`` is materialized, within its own
published ceiling (A11yDevs/acessilia-toolbox#311).

``document.text.spans`` reads the text layer as lines of spans with their
font, size, style flags and geometry (see docs/text-spans.md).
"""

from __future__ import annotations

import base64
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, BinaryIO, ClassVar, cast

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ValidatedRequest,
)
from acessilia_toolbox.operations.pdf_render import (
    MAX_RENDER_INPUT_BYTES,
    MAX_SIDE_RANGE,
    ClipBox,
    RawClipBox,
    RenderV3Request,
    parse_clip,
    parse_render_v3_request,
)

fitz: Any
try:
    import pymupdf as fitz
except ImportError:
    fitz = None


#: pdf.render@2 refuses renders above this many pixels (width times height).
MAX_RENDER_PIXELS = 20_000_000
#: Input media types pdf.render opens, mapped to the PyMuPDF file type.
RENDER_FILETYPES = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpeg"}
#: document.text.spans reads at most this many pages per call.
MAX_SPAN_PAGES = 200
#: Composition reported in the ``artifact/image@3`` binding.
RENDER_V3_COMPOSITION = "pdf-render/3.0.0"


def _invalid_doc_errors() -> tuple[type[Exception], ...]:
    """Return concrete PyMuPDF document-format exception classes when available."""
    if fitz is None:
        return ()
    return tuple(
        cls
        for cls in (
            getattr(fitz, "FileDataError", None),
            getattr(fitz, "EmptyFileError", None),
        )
        if isinstance(cls, type) and issubclass(cls, Exception)
    )


def _media_label(filetype: str) -> str:
    return "application/pdf" if filetype == "pdf" else filetype


@contextmanager
def _open_document(
    payload: bytes | BinaryIO, filetype: str, *, provider_id: str = "pymupdf-pdf"
) -> Iterator[Any]:
    """Open bytes directly, or stage a stream to disk for PyMuPDF.

    Staging I/O failures (for example ENOSPC or EACCES on the temporary
    directory) raise ``ProviderExecutionError`` rather than ``InvalidInputError``
    so infrastructure faults are not misclassified as caller input errors.
    Corrupt or encrypted documents raise ``InvalidInputError``.
    """
    invalid_errors = _invalid_doc_errors()
    label = _media_label(filetype)

    if isinstance(payload, bytes):
        try:
            document = fitz.open(stream=payload, filetype=filetype)
        except invalid_errors as error:
            raise InvalidInputError(
                f"cannot open the input as {label}",
                provider=provider_id,
            ) from error
        try:
            if getattr(document, "needs_pass", False):
                raise InvalidInputError(
                    f"cannot open the input as {label}: document is password-protected",
                    provider=provider_id,
                )
            yield document
        finally:
            document.close()
        return

    try:
        staging_dir = tempfile.TemporaryDirectory(prefix="toolbox-pymupdf-")
    except OSError as error:
        raise ProviderExecutionError(
            "PyMuPDF failed to stage the input document",
            provider=provider_id,
        ) from error

    try:
        path = Path(staging_dir.name) / f"input.{filetype}"
        try:
            payload.seek(0)
            with path.open("wb") as destination:
                shutil.copyfileobj(payload, destination, length=1024 * 1024)
            payload.seek(0)
        except OSError as error:
            raise ProviderExecutionError(
                "PyMuPDF failed to stage the input document",
                provider=provider_id,
            ) from error
        try:
            document = fitz.open(filename=str(path), filetype=filetype)
        except invalid_errors as error:
            raise InvalidInputError(
                f"cannot open the input as {label}",
                provider=provider_id,
            ) from error
        try:
            if getattr(document, "needs_pass", False):
                raise InvalidInputError(
                    f"cannot open the input as {label}: document is password-protected",
                    provider=provider_id,
                )
            yield document
        finally:
            document.close()
    finally:
        staging_dir.cleanup()


def _positive_integer(params: dict[str, Any], name: str, default: int, maximum: int) -> int:
    value = params.get(name, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise InvalidInputError(f"{name} must be an integer between 1 and {maximum}")
    return value


class PyMuPDFProvider:
    """Calls PyMuPDF directly for deterministic PDF operations."""

    #: Every other registration on this adapter keeps streaming up to the
    #: deployment upload cap; only ``pdf.render@3`` needs materialized bytes
    #: before the execution cache (#302, A11yDevs/acessilia-toolbox#311).
    supports_streaming_input = True
    version_policy = "declared"
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset({("pdf.render", 3)})
    #: The ceiling ``pdf.render@3`` publishes, enforced before the cache so a
    #: warm entry cannot answer an oversized request (R3 Q3).
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {
        ("pdf.render", 3): MAX_RENDER_INPUT_BYTES
    }

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        if fitz is None:
            raise ProviderUnavailableError(
                "PyMuPDF (fitz) is not installed. "
                "Install it with: pip install pymupdf",
                provider=descriptor.id,
            )

    def validate_request(
        self,
        capability_id: str,
        capability_version: int,
        payload: bytes,
        *,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        filename: str = "",
    ) -> ValidatedRequest:
        """Parse and accept one ``pdf.render@3`` request before the cache (#302).

        It reads no document: the media type, the 32 MiB ceiling and the whole
        parameter contract are decidable from the request alone. ``filename``
        travels with the request because the result reports it.
        """
        if capability_id != "pdf.render" or capability_version != 3:
            raise ProviderExecutionError(
                f"unsupported render capability/version: {capability_id}@{capability_version}",
                provider=self.descriptor.id,
            )
        started = perf_counter()
        request = parse_render_v3_request(
            payload, filename=filename, media_type=media_type, parameters=parameters
        )
        return ValidatedRequest(
            capability_id, capability_version, request, perf_counter() - started
        )

    def execute_validated(self, request: ValidatedRequest) -> ExtractionResult:
        """Run a request the validator already accepted, without re-parsing it."""
        parsed = cast(RenderV3Request, request.value)
        started_at = datetime.now(UTC)
        started_clock = perf_counter() - request.validation_seconds
        document, png = self._render_v3(parsed)
        outputs: tuple[BinaryOutput, ...] = ()
        if png is not None:
            stem = parsed.filename.rsplit(".", 1)[0] or "document"
            outputs = (
                BinaryOutput(png, "image/png", f"{stem}.page-{document['page_number']}.png"),
            )
        return self._extraction(
            "pdf.render",
            parsed.parameters,
            document,
            outputs,
            started_at=started_at,
            started_clock=started_clock,
        )

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> ExtractionResult:
        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        params = dict(parameters or {})
        outputs: tuple[BinaryOutput, ...] = ()

        if capability_id == "pdf.split":
            document = self._split(payload, filename, params)
        elif capability_id == "document.text.spans" and capability_version == 1:
            document = self._text_spans(payload, params)
        elif capability_id == "document.text.spans":
            raise ProviderExecutionError(
                f"document.text.spans@{capability_version} is not implemented "
                "by the PyMuPDF provider",
                provider=self.descriptor.id,
            )
        elif capability_id == "pdf.render" and capability_version == 1:
            document = self._render(payload, filename, params)
        elif capability_id == "pdf.render" and capability_version == 2:
            document, png = self._render_v2(payload, filename, media_type, params)
            stem = filename.rsplit(".", 1)[0] or "document"
            outputs = (
                BinaryOutput(png, "image/png", f"{stem}.page-{document['page_number']}.png"),
            )
        elif capability_id == "pdf.render" and capability_version == 3:
            # A no-op render () has no PNG to store: nothing travels by
            # reference on that branch, so no binary output is produced.
            document, png = self._render_v3(
                parse_render_v3_request(
                    payload, filename=filename, media_type=media_type, parameters=params
                )
            )
            if png is not None:
                stem = filename.rsplit(".", 1)[0] or "document"
                outputs = (
                    BinaryOutput(png, "image/png", f"{stem}.page-{document['page_number']}.png"),
                )
        elif capability_id == "pdf.render":
            # Fail loudly rather than answer a newer contract with an older one.
            raise ProviderExecutionError(
                f"pdf.render@{capability_version} is not implemented by the PyMuPDF provider",
                provider=self.descriptor.id,
            )
        else:
            raise ProviderExecutionError(
                f"unknown capability {capability_id} for PyMuPDF provider",
                provider=self.descriptor.id,
            )

        return self._extraction(
            capability_id,
            params,
            document,
            outputs,
            started_at=started_at,
            started_clock=started_clock,
        )

    def _extraction(
        self,
        capability_id: str,
        params: Mapping[str, Any],
        document: dict[str, Any],
        outputs: tuple[BinaryOutput, ...],
        *,
        started_at: datetime,
        started_clock: float,
    ) -> ExtractionResult:
        """The normalized result both the plain and the validated path return."""
        return ExtractionResult(
            document=document,
            backend="pymupdf",
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=self.descriptor.version,
            configuration={
                "provider": "pymupdf",
                "capability": capability_id,
                **params,
            },
            outputs=outputs,
        )

    def versions(self) -> dict[str, str]:
        release = pymupdf_version()
        if release is None:
            return {"provider": self.descriptor.version}
        return {
            "provider": self.descriptor.version,
            "pymupdf": release,
        }

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        if fitz is None:
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=False,
                detail="PyMuPDF not installed",
                checked_at=checked_at,
            )
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=True,
            version=pymupdf_version(),
            checked_at=checked_at,
        )

    def _split(
        self, payload: bytes | BinaryIO, filename: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Split a multi-page PDF into individual pages."""
        max_pages = _positive_integer(params, "max_pages", 50, 1000)
        dpi = _positive_integer(params, "dpi", 150, 600)

        pages: list[dict[str, Any]] = []
        total = 0
        invalid_errors = _invalid_doc_errors()
        with _open_document(payload, "pdf", provider_id=self.descriptor.id) as doc:
            total = min(len(doc), max_pages)
            for i in range(total):
                try:
                    page = doc[i]
                    pix = page.get_pixmap(dpi=dpi)
                    png_bytes = pix.tobytes("png")
                except invalid_errors as error:
                    raise InvalidInputError(
                        "cannot open the input as application/pdf",
                        provider=self.descriptor.id,
                    ) from error
                pages.append({
                    "page_number": i + 1,
                    "width": page.rect.width,
                    "height": page.rect.height,
                    "image_bytes_base64": _b64encode(png_bytes),
                    "size_bytes": len(png_bytes),
                })
        return {
            "pages": pages,
            "page_count": total,
            "source_filename": filename,
        }

    def _text_spans(
        self, payload: bytes | BinaryIO, params: dict[str, Any]
    ) -> dict[str, Any]:
        return text_spans(payload, params.get("pages"), provider_id=self.descriptor.id)

    def _render(
        self, payload: bytes | BinaryIO, filename: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Render a single PDF page to PNG."""
        dpi = _positive_integer(params, "dpi", 150, 600)
        page_number = _positive_integer(params, "page_number", 1, 1000000)

        width = height = 0.0
        png_bytes = b""
        invalid_errors = _invalid_doc_errors()
        with _open_document(payload, "pdf", provider_id=self.descriptor.id) as doc:
            if page_number < 1 or page_number > len(doc):
                raise InvalidInputError(
                    f"page {page_number} out of range (1-{len(doc)})",
                    provider=self.descriptor.id,
                )
            try:
                page = doc[page_number - 1]
                width = page.rect.width
                height = page.rect.height
                pix = page.get_pixmap(dpi=dpi)
                png_bytes = pix.tobytes("png")
            except invalid_errors as error:
                raise InvalidInputError(
                    "cannot open the input as application/pdf",
                    provider=self.descriptor.id,
                ) from error
        return {
            "page_number": page_number,
            "width": width,
            "height": height,
            "image_bytes_base64": _b64encode(png_bytes),
            "size_bytes": len(png_bytes),
            "source_filename": filename,
        }


    def _render_v2(
        self, payload: bytes | BinaryIO, filename: str, media_type: str,
        params: dict[str, Any],
    ) -> tuple[dict[str, Any], bytes]:
        """pdf.render@2: one page, optionally clipped and bounded, as a stored PNG."""
        filetype = RENDER_FILETYPES.get(media_type)
        if filetype is None:
            raise InvalidInputError(
                f"pdf.render@2 cannot open {media_type}", provider=self.descriptor.id
            )
        page_number = _positive_integer(params, "page_number", 1, 1_000_000)
        dpi = _positive_integer(params, "dpi", 150, 600)
        max_side = _optional_max_side(params, self.descriptor.id)

        try:
            with _open_document(payload, filetype, provider_id=self.descriptor.id) as doc:
                page_count = len(doc)
                if not 1 <= page_number <= page_count:
                    raise InvalidInputError(
                        f"page {page_number} out of range (1-{page_count})",
                        provider=self.descriptor.id,
                    )
                try:
                    # Raster formats are decoded lazily: a corrupt image fails here.
                    page = doc[page_number - 1]
                    page_rect = page.rect
                except Exception as error:
                    raise InvalidInputError(
                        f"cannot open the input as {media_type}: {error}",
                        provider=self.descriptor.id,
                    ) from error
                rect = _clip_rect(
                    page_rect,
                    parse_clip(params.get("clip"), provider=self.descriptor.id),
                    self.descriptor.id,
                )
                scale = dpi / 72
                if max_side is not None:
                    scale = min(scale, max_side / max(rect.width, rect.height))
                if rect.width * scale * rect.height * scale > MAX_RENDER_PIXELS:
                    raise InvalidInputError(
                        f"render exceeds {MAX_RENDER_PIXELS} pixels; lower dpi or set max_side",
                        provider=self.descriptor.id,
                    )
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False)
                png = pix.tobytes("png")
                document = {
                    "artifact_id": fingerprint_bytes(png),
                    "media_type": "image/png",
                    "size_bytes": len(png),
                    "page_number": page_number,
                    "page_count": page_count,
                    "page_width": page_rect.width,
                    "page_height": page_rect.height,
                    "clip": {
                        "left": rect.x0,
                        "top": rect.y0,
                        "right": rect.x1,
                        "bottom": rect.y1,
                    },
                    "scale": scale,
                    "dpi": scale * 72,
                    "width_px": pix.width,
                    "height_px": pix.height,
                    "source_media_type": media_type,
                    "source_filename": filename,
                }
        except (InvalidInputError, ProviderExecutionError):
            raise
        except Exception as error:
            raise InvalidInputError(
                f"cannot open the input as {media_type}: {error}", provider=self.descriptor.id
            ) from error
        return document, png

    def _render_v3(self, request: RenderV3Request) -> tuple[dict[str, Any], bytes | None]:
        """pdf.render@3: the v2 render surface plus shrink_to, raw_clip and status.

        Returns the ``artifact/image@3`` document and the PNG, or ``None`` for
        the PNG when the requested ``shrink_to`` scale is already within the
        requested ``dpi`` scale: that branch renders nothing, so it reports the
        no-op instead of an artifact.

        The request arrives already parsed and accepted, so this method only
        resolves geometry against the real page.
        """
        provider = self.descriptor.id
        filetype = RENDER_FILETYPES.get(request.media_type)
        if filetype is None:
            raise InvalidInputError(
                f"pdf.render@3 cannot open {request.media_type}", provider=provider
            )
        versions = {"composition": RENDER_V3_COMPOSITION, **self.versions()}
        binding = {
            # The request fingerprint covers the parameters as sent and the
            # versions that answered them, so a runtime change rebinds it.
            "request_fingerprint": fingerprint_bytes(
                canonical_json(
                    {"request": request.parameters, "versions": versions}
                ).encode("utf-8")
            ),
            "input_digest": fingerprint_bytes(request.payload),
            "versions": versions,
        }
        render_scale = request.dpi / 72

        try:
            with _open_document(
                request.payload, filetype, provider_id=provider
            ) as doc:
                page_count = len(doc)
                if not 1 <= request.page_number <= page_count:
                    raise InvalidInputError(
                        f"page {request.page_number} out of range (1-{page_count})",
                        provider=provider,
                    )
                try:
                    # Raster formats are decoded lazily: a corrupt image fails here.
                    page = doc[request.page_number - 1]
                    page_rect = page.rect
                except Exception as error:
                    raise InvalidInputError(
                        f"cannot open the input as {request.media_type}: {error}",
                        provider=provider,
                    ) from error
                if request.shrink_to is not None and render_scale <= request.shrink_to:
                    # The render scale is already within the requested bound, so
                    # there is nothing to shrink and nothing is rendered.
                    return {
                        "applied": False,
                        "no_op_reason": "already_within_scale",
                        "binding": binding,
                    }, None
                raw_rect = (
                    _best_effort_clip_rect(
                        page_rect, request.raw_clip, request.clip_min_side, provider
                    )
                    if request.raw_clip is not None
                    else None
                )
                rect = (
                    raw_rect
                    if raw_rect is not None
                    else _clip_rect(page_rect, request.clip, provider)
                )
                scale = render_scale if request.shrink_to is None else request.shrink_to
                if request.max_side is not None:
                    scale = min(scale, request.max_side / max(rect.width, rect.height))
                if rect.width * scale * rect.height * scale > MAX_RENDER_PIXELS:
                    raise InvalidInputError(
                        f"render exceeds {MAX_RENDER_PIXELS} pixels; lower dpi or set max_side",
                        provider=provider,
                    )
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False)
                png = pix.tobytes("png")
                document = {
                    "artifact_id": fingerprint_bytes(png),
                    "media_type": "image/png",
                    "size_bytes": len(png),
                    "page_number": request.page_number,
                    "page_count": page_count,
                    "page_width": page_rect.width,
                    "page_height": page_rect.height,
                    "clip": {
                        "left": rect.x0,
                        "top": rect.y0,
                        "right": rect.x1,
                        "bottom": rect.y1,
                    },
                    "scale": scale,
                    "dpi": scale * 72,
                    "width_px": pix.width,
                    "height_px": pix.height,
                    "source_media_type": request.media_type,
                    "source_filename": request.filename,
                    "applied": True,
                    "binding": binding,
                }
                if request.raw_clip is not None:
                    # The accepted raw_clip, back in the coordinate system and
                    # origin the caller sent it in.
                    document["clip_used"] = _clip_used(
                        rect, page_rect, request.raw_clip.coord_origin
                    )
        except (InvalidInputError, ProviderExecutionError):
            raise
        except Exception as error:
            raise InvalidInputError(
                f"cannot open the input as {request.media_type}: {error}", provider=provider
            ) from error
        return document, png


def _optional_max_side(params: Mapping[str, Any], provider: str) -> int | None:
    max_side = params.get("max_side")
    if max_side is not None and (
        type(max_side) is not int or not MAX_SIDE_RANGE[0] <= max_side <= MAX_SIDE_RANGE[1]
    ):
        raise InvalidInputError(
            f"max_side must be an integer between {MAX_SIDE_RANGE[0]} and {MAX_SIDE_RANGE[1]}",
            provider=provider,
        )
    return max_side


def _unusable_clip(provider: str, **details: Any) -> InvalidInputError:
    """DQ-2: an unusable raw_clip is one 400, never a no-op and never the whole page."""
    return InvalidInputError(
        "raw_clip cannot be used as a render region", provider=provider,
        reason="unusable_clip", **details,
    )


def _best_effort_clip_rect(
    page_rect: Any,
    raw_clip: RawClipBox,
    clip_min_side: float,
    provider: str,
) -> Any:
    """The usable region of a raw_clip, in top-left page units, inside the page.

    Best effort: the box is normalized, converted to a top-left origin,
    intersected with the page and, when a side is below ``clip_min_side``, grown
    around its centre up to that minimum and shifted (never enlarged) to stay on
    the page. A box that no adjustment can turn into a renderable region is
    refused as ``unusable_clip``; the whole page is never substituted for it.

    ``page_rect`` is the effective page: PyMuPDF reports it already normalized
    to the CropBox, so a page whose CropBox is inset inside its MediaBox has
    page-space coordinates starting at its own top-left corner.
    """
    left, top, right, bottom = (
        raw_clip.left, raw_clip.top, raw_clip.right, raw_clip.bottom
    )
    if raw_clip.coord_origin == "BOTTOMLEFT":
        top, bottom = page_rect.height - top, page_rect.height - bottom
    region = fitz.Rect(
        min(left, right), min(top, bottom), max(left, right), max(top, bottom)
    ) & page_rect
    if region.is_empty or region.width <= 0 or region.height <= 0:
        raise _unusable_clip(provider, field="raw_clip")
    width = min(max(region.width, clip_min_side), page_rect.width)
    height = min(max(region.height, clip_min_side), page_rect.height)
    if width < 1 or height < 1:
        # The page itself leaves nothing a crop could certify.
        raise _unusable_clip(provider, field="clip_min_side")
    centre_x, centre_y = (region.x0 + region.x1) / 2, (region.y0 + region.y1) / 2
    left, right = centre_x - width / 2, centre_x + width / 2
    top, bottom = centre_y - height / 2, centre_y + height / 2
    if left < page_rect.x0:
        right, left = right + (page_rect.x0 - left), page_rect.x0
    if right > page_rect.x1:
        left, right = left - (right - page_rect.x1), page_rect.x1
    if top < page_rect.y0:
        bottom, top = bottom + (page_rect.y0 - top), page_rect.y0
    if bottom > page_rect.y1:
        top, bottom = top - (bottom - page_rect.y1), page_rect.y1
    rect = fitz.Rect(
        max(left, page_rect.x0), max(top, page_rect.y0),
        min(right, page_rect.x1), min(bottom, page_rect.y1),
    )
    if rect.is_empty or rect.width < 1 or rect.height < 1:
        raise _unusable_clip(provider, field="raw_clip")
    return rect


def _clip_used(rect: Any, page_rect: Any, origin: str) -> dict[str, Any]:
    """The accepted region back in the coordinate system and origin it was sent in."""
    top, bottom = rect.y0, rect.y1
    if origin == "BOTTOMLEFT":
        top, bottom = page_rect.height - rect.y0, page_rect.height - rect.y1
    return {
        "left": rect.x0,
        "top": top,
        "right": rect.x1,
        "bottom": bottom,
        "coord_origin": origin,
    }


def pymupdf_version() -> str | None:
    """The release PyMuPDF reports, or ``None`` when PyMuPDF is not installed.

    One reading for every consumer: ``document.text.spans`` publishes it in the
    provenance and ``document.math.mark_inline`` binds its cache identity to it
    (Core addendum R6, section 5.4).
    """
    return None if fitz is None else str(fitz.__version__)


def text_spans(
    payload: bytes | BinaryIO, pages: Any = None, *, provider_id: str = "pymupdf-pdf"
) -> dict[str, Any]:
    """The text layer of the requested pages as lines of styled spans.

    Coordinates are the unrotated page space PyMuPDF extracts in (top-left
    origin, points); a rotated page reports its rotation. Image blocks and
    whitespace-only spans are skipped and spans are trimmed (``_span``):
    TeX writes inter-word glue as spans of its own, about a third of a
    page's spans, and the gap they leave is still in the boxes around it.

    ``document.text.spans`` and ``document.math.mark_inline`` read the text
    layer through this one function, so a capability that needs spans reuses
    this provider instead of holding an extraction of its own (ADR-0032).
    """
    try:
        with _open_document(payload, "pdf", provider_id=provider_id) as doc:
            page_count = len(doc)
            numbers = _span_page_numbers(pages, page_count, provider_id)
            try:
                # A password-protected PDF opens but fails on its first page.
                loaded = [doc[number - 1] for number in numbers]
            except Exception as error:
                raise InvalidInputError(
                    f"cannot open the input as application/pdf: {error}",
                    provider=provider_id,
                ) from error
            content = [
                _page_spans(page, number)
                for page, number in zip(loaded, numbers, strict=True)
            ]
    except (InvalidInputError, ProviderExecutionError):
        raise
    except Exception as error:
        raise InvalidInputError(
            f"cannot open the input as application/pdf: {error}",
            provider=provider_id,
        ) from error
    return {"page_count": page_count, "coord_origin": "TOPLEFT", "pages": content}


def _span_page_numbers(requested: Any, page_count: int, provider: str) -> list[int]:
    """The pages to read, in order: every page, or the requested ones, checked."""
    if requested is None:
        if page_count > MAX_SPAN_PAGES:
            raise InvalidInputError(
                f"the document has {page_count} pages; request at most "
                f"{MAX_SPAN_PAGES} with the pages parameter",
                provider=provider,
            )
        return list(range(1, page_count + 1))
    if (
        not isinstance(requested, list | tuple)
        or not requested
        or len(requested) > MAX_SPAN_PAGES
        or any(type(number) is not int for number in requested)
    ):
        raise InvalidInputError(
            f"pages must be a list of 1 to {MAX_SPAN_PAGES} page numbers",
            provider=provider,
        )
    out_of_range = [number for number in requested if not 1 <= number <= page_count]
    if out_of_range:
        raise InvalidInputError(
            f"pages {out_of_range} out of range (1-{page_count})",
            provider=provider,
        )
    return sorted(set(requested))


def _clip_rect(page_rect: Any, box: ClipBox | None, provider: str) -> Any:
    """The region to render, in top-left page units, intersected with the page.

    The ``clip`` structure was already accepted by ``parse_clip``, shared with
    the pre-cache contract; what is left is a question only the page can answer.
    """
    if box is None:
        return page_rect
    top, bottom = box.top, box.bottom
    if box.origin == "BOTTOMLEFT":
        top, bottom = page_rect.height - top, page_rect.height - bottom
    rect = fitz.Rect(
        min(box.left, box.right),
        min(top, bottom),
        max(box.left, box.right),
        max(top, bottom),
    ) & page_rect
    if rect.is_empty or rect.width < 1 or rect.height < 1:
        raise InvalidInputError("clip does not intersect the page", provider=provider)
    return rect


def _b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _page_spans(page: Any, page_number: int) -> dict[str, Any]:
    """One page of document.text.spans@1."""
    text = page.get_text("rawdict")
    lines = [
        {
            "bbox": _rounded(line["bbox"]),
            "spans": spans,
        }
        for block in text["blocks"]
        if block.get("type") == 0
        for line in block["lines"]
        if (spans := [out for span in line["spans"] if (out := _span(span))])
    ]
    return {
        "page_number": page_number,
        "width": round(text["width"], 2),
        "height": round(text["height"], 2),
        "rotation": page.rotation,
        "lines": lines,
    }


def _span(span: Mapping[str, Any]) -> dict[str, Any] | None:
    """A span trimmed to its visible characters, or None when it has none.

    PyMuPDF synthesizes a space where it sees a gap and puts it at the start
    of the next span, with the line's baseline: a lowered subscript would
    report the body's origin. The origin and box are therefore taken from the
    characters themselves, without the whitespace at either end.

    The text is the PDF's character mapping, not always what a reader sees: an
    OT1-encoded TeX font draws accents as glyphs of their own, so an accented
    letter comes back as the letter and a separate spacing accent.
    """
    chars = list(span["chars"])
    while chars and not chars[0]["c"].strip():
        chars.pop(0)
    while chars and not chars[-1]["c"].strip():
        chars.pop()
    if not chars:
        return None
    return {
        "text": "".join(char["c"] for char in chars),
        # A subset font is embedded as ABCDEF+CMMI12; the name is what matters.
        "font": str(span["font"]).split("+", 1)[-1],
        "size": round(span["size"], 2),
        "flags": int(span["flags"]),
        "bbox": _rounded(
            (
                min(char["bbox"][0] for char in chars),
                min(char["bbox"][1] for char in chars),
                max(char["bbox"][2] for char in chars),
                max(char["bbox"][3] for char in chars),
            )
        ),
        "origin": _rounded(chars[0]["origin"]),
    }


def _rounded(values: Any) -> list[float]:
    return [round(float(value), 2) for value in values]
