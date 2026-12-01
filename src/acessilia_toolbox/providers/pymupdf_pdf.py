"""PyMuPDF provider adapter for PDF operations (split and render).

Thin adapter that uses PyMuPDF (fitz) directly for deterministic PDF
operations: splitting multi-page PDFs into single pages and rendering
pages to PNG images.

``pdf.render`` has two contracts. Version 1 renders a PDF page at a DPI and
returns it inline as base64. Version 2 also takes PNG and JPEG inputs, an
optional ``clip`` region and a ``max_side`` bound, and returns the PNG as a
binary output that the executor stores as an artifact, together with the
transformation actually applied (see docs/pdf-render.md).

``document.text.spans`` reads the text layer as lines of spans with their
font, size, style flags and geometry (see docs/text-spans.md).
"""

from __future__ import annotations

import base64
import math
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any, BinaryIO

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes
from acessilia_toolbox.core.normalization.extraction import BinaryOutput, ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth

fitz: Any
try:
    import pymupdf as fitz
except ImportError:
    fitz = None


#: pdf.render@2 refuses renders above this many pixels (width times height).
MAX_RENDER_PIXELS = 20_000_000
#: Bounds of the pdf.render@2 ``max_side`` parameter, in pixels.
MAX_SIDE_RANGE = (16, 10_000)
#: Input media types pdf.render@2 opens, mapped to the PyMuPDF file type.
RENDER_FILETYPES = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpeg"}
CLIP_ORIGINS = {"TOPLEFT", "BOTTOMLEFT"}
#: document.text.spans reads at most this many pages per call.
MAX_SPAN_PAGES = 200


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

    supports_streaming_input = True
    version_policy = "declared"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        if fitz is None:
            raise ProviderUnavailableError(
                "PyMuPDF (fitz) is not installed. "
                "Install it with: pip install pymupdf",
                provider=descriptor.id,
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

        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document=document,
            backend="pymupdf",
            started_at=started_at,
            completed_at=completed_at,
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
        if fitz is None:
            return {"provider": self.descriptor.version}
        return {
            "provider": self.descriptor.version,
            "pymupdf": str(fitz.version[0]),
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
            version=str(fitz.version[0]),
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
        """The text layer of the requested pages as lines of styled spans.

        Coordinates are the unrotated page space PyMuPDF extracts in (top-left
        origin, points); a rotated page reports its rotation. Image blocks and
        whitespace-only spans are skipped and spans are trimmed (``_span``):
        TeX writes inter-word glue as spans of its own, about a third of a
        page's spans, and the gap they leave is still in the boxes around it.
        """
        requested = params.get("pages")
        try:
            with _open_document(payload, "pdf", provider_id=self.descriptor.id) as doc:
                page_count = len(doc)
                numbers = self._span_page_numbers(requested, page_count)
                try:
                    # A password-protected PDF opens but fails on its first page.
                    loaded = [doc[number - 1] for number in numbers]
                except Exception as error:
                    raise InvalidInputError(
                        f"cannot open the input as application/pdf: {error}",
                        provider=self.descriptor.id,
                    ) from error
                pages = [
                    _page_spans(page, number)
                    for page, number in zip(loaded, numbers, strict=True)
                ]
        except (InvalidInputError, ProviderExecutionError):
            raise
        except Exception as error:
            raise InvalidInputError(
                f"cannot open the input as application/pdf: {error}",
                provider=self.descriptor.id,
            ) from error
        return {"page_count": page_count, "coord_origin": "TOPLEFT", "pages": pages}

    def _span_page_numbers(self, requested: Any, page_count: int) -> list[int]:
        if requested is None:
            if page_count > MAX_SPAN_PAGES:
                raise InvalidInputError(
                    f"the document has {page_count} pages; request at most "
                    f"{MAX_SPAN_PAGES} with the pages parameter",
                    provider=self.descriptor.id,
                )
            return list(range(1, page_count + 1))
        if (
            not isinstance(requested, list)
            or not requested
            or len(requested) > MAX_SPAN_PAGES
            or any(type(number) is not int for number in requested)
        ):
            raise InvalidInputError(
                f"pages must be a list of 1 to {MAX_SPAN_PAGES} page numbers",
                provider=self.descriptor.id,
            )
        out_of_range = [n for n in requested if not 1 <= n <= page_count]
        if out_of_range:
            raise InvalidInputError(
                f"pages {out_of_range} out of range (1-{page_count})",
                provider=self.descriptor.id,
            )
        return sorted(set(requested))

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
        max_side = params.get("max_side")
        if max_side is not None and (
            type(max_side) is not int or not MAX_SIDE_RANGE[0] <= max_side <= MAX_SIDE_RANGE[1]
        ):
            raise InvalidInputError(
                f"max_side must be an integer between {MAX_SIDE_RANGE[0]} and {MAX_SIDE_RANGE[1]}",
                provider=self.descriptor.id,
            )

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
                rect = _clip_rect(page_rect, params.get("clip"), self.descriptor.id)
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


def _clip_rect(page_rect: Any, clip: Any, provider: str) -> Any:
    """The region to render, in top-left page units, intersected with the page."""
    if clip is None:
        return page_rect
    if not isinstance(clip, dict):
        raise InvalidInputError("clip must be an object", provider=provider)
    unknown = set(clip) - {"left", "top", "right", "bottom", "origin"}
    if unknown:
        raise InvalidInputError(f"unknown clip fields: {sorted(unknown)}", provider=provider)
    origin = clip.get("origin", "TOPLEFT")
    if origin not in CLIP_ORIGINS:
        raise InvalidInputError(
            f"clip.origin must be one of {sorted(CLIP_ORIGINS)}", provider=provider
        )
    values = [clip.get(key) for key in ("left", "top", "right", "bottom")]
    # Strict like the other parameters: no numeric strings, and bool is not a number.
    if not all(
        isinstance(value, int | float) and not isinstance(value, bool) for value in values
    ):
        raise InvalidInputError(
            "clip needs numeric left, top, right and bottom", provider=provider
        )
    left, top, right, bottom = (float(value) for value in values)
    if not all(math.isfinite(value) for value in (left, top, right, bottom)):
        raise InvalidInputError("clip coordinates must be finite", provider=provider)
    if origin == "BOTTOMLEFT":
        top, bottom = page_rect.height - top, page_rect.height - bottom
    rect = fitz.Rect(
        min(left, right), min(top, bottom), max(left, right), max(top, bottom)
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
