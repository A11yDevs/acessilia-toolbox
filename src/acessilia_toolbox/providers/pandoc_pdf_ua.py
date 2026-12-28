"""Pandoc PDF/UA export provider adapter.

Thin client of the ``/render`` route of the ``pdf-ua-render`` sidecar, which
owns the pinned Pandoc and TeX Live toolchain (see ``pandoc_sidecar``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from acessilia_toolbox.operations.canonical_render import MAX_BYTES
from acessilia_toolbox.providers.pandoc_canonical import CanonicalPandocProvider

PDF_MEDIA_TYPE = "application/pdf"
PDF_STANDARD = "ua-1"


class PandocPdfUaProvider(CanonicalPandocProvider):
    """Calls the pdf-ua-render sidecar to turn a document into PDF/UA."""

    LABEL = "PDF/UA"
    RENDER_PATH = "/render"
    MEDIA_TYPE = PDF_MEDIA_TYPE
    SUFFIX = "pdf"
    MAGIC = b"%PDF-"
    FORMAT = "pdf_ua"
    #: The search by named formula starts with room for two renders (2 x 180 s) and the
    #: search by halves with three (3 x 180 s), so this is the larger and 60 s for the
    #: first one. Nine renders of a 5-page document with 16 formulas took 42 s on the
    #: deployed renderer, 7.3 s at most each.
    TOTAL_SECONDS = 600.0
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset(
        {("document.export.pdf_ua", 2)}
    )
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {
        ("document.export.pdf_ua", 2): MAX_BYTES
    }
    # Everything the sidecar reports that shapes the PDF bytes. All of it enters
    # the cache key, so a TeX Live, Pandoc, template or filter change never reuses an old PDF.
    VERSION_KEYS = (
        "version",
        "pandoc",
        "engine",
        "engine_version",
        "latex_kernel",
        "template_sha256",
        "formula_alt_filter_sha256",
        "repeated_title_filter_sha256",
    )

    def _document(self, content: bytes, toolchain: dict[str, str]) -> dict[str, Any]:
        return {
            **super()._document(content, toolchain),
            "pdf_standard": PDF_STANDARD,
            "engine": toolchain.get("engine", ""),
        }
