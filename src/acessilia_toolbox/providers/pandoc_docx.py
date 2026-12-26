"""Pandoc DOCX export provider adapter.

Thin client of the ``/render/docx`` route of the ``pdf-ua-render`` sidecar,
which runs the same pinned Pandoc as the PDF/UA export (see ``pandoc_sidecar``).
DOCX needs no TeX, so only the sidecar, Pandoc and what the sidecar gives it (a template
and a filter) enter the cache key.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from acessilia_toolbox.operations.canonical_render import MAX_BYTES
from acessilia_toolbox.providers.pandoc_canonical import CanonicalPandocProvider

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class PandocDocxProvider(CanonicalPandocProvider):
    """Calls the Pandoc sidecar to turn a document into DOCX."""

    LABEL = "DOCX"
    RENDER_PATH = "/render/docx"
    MEDIA_TYPE = DOCX_MEDIA_TYPE
    SUFFIX = "docx"
    # A DOCX file is a ZIP archive.
    MAGIC = b"PK\x03\x04"
    # Nothing of TeX: it does not shape a DOCX. A sidecar before 1.2.0 has no digests to
    # report, because it used Pandoc's own template and no filter.
    VERSION_KEYS = (
        "version",
        "pandoc",
        "docx_template_sha256",
        "repeated_title_filter_sha256",
    )
    FORMAT = "docx"
    #: One render, bounded by the provider's timeout.
    TOTAL_SECONDS = 180.0
    pre_cache_validated: ClassVar[frozenset[tuple[str, int]]] = frozenset(
        {("document.export.docx", 2)}
    )
    pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {
        ("document.export.docx", 2): MAX_BYTES
    }
