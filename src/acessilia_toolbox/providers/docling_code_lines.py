"""Gives a code listing back the lines that Docling joined (A11yDevs/acessilia#1304).

Docling writes the text of every region as one line, code included: the lines are joined
with a space, a hyphen at a line end is dropped and typographic quotes are replaced. In a
listing the lines and the indentation are content. This reads the listing's region again
from the PDF's own text layer and uses that text only when it has the same characters as
Docling's, those changes and whitespace aside. Nothing is recognized or guessed: a scanned
page, a rotated one or any other difference leaves Docling's text as it came.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping
from itertools import pairwise
from statistics import median
from typing import Any, BinaryIO, NamedTuple

LOG = logging.getLogger(__name__)

#: Part of the extraction's effective options, so results cached before a change of this
#: algorithm are not reused.
CODE_LINES_VERSION = "text-layer/1"

#: Points a region is widened by: Docling's boxes fit the glyphs tightly.
_MARGIN = 2.0
#: Points the page heights of Docling and of the PDF may differ by.
_PAGE_TOLERANCE = 1.0
#: Character widths within this share of each other are a monospaced font.
_MONOSPACED_SPREAD = 0.05
#: Width of a space in a proportional font, as a share of its size.
_PROPORTIONAL_SPACE = 0.28
#: Blank lines kept between two lines; a larger gap is layout, not source.
_MAX_BLANK_LINES = 2

#: Docling's own replacements, kept in the listing: a typesetter's quotes are not the
#: source's, and a ligature is two letters of it.
_REPLACED = str.maketrans({
    "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
    "\u2022": "\u00b7", "\u2044": "/",
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
})
#: Not compared: whitespace, and the hyphens Docling may drop at a line end.
_NOT_COMPARED = re.compile(r"[\s\u00ad-]+")


class _Piece(NamedTuple):
    """A run of text on one line of the page, from its first to its last visible character."""

    text: str
    left: float
    right: float
    top: float
    bottom: float
    advance: float

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


def restore_code_lines(document: dict[str, Any], payload: bytes | BinaryIO) -> None:
    """Replace, in place, the text of each code item whose lines the PDF still has."""
    items = [item for item in document.get("texts") or [] if _is_joined_code(item)]
    if not items:
        return
    from acessilia_toolbox.providers import pymupdf_pdf

    if pymupdf_pdf.fitz is None:
        LOG.warning("PyMuPDF is not installed: %d code listings keep joined lines", len(items))
        return
    restored = 0
    try:
        with pymupdf_pdf._open_document(payload, "pdf", provider_id="docling") as pdf:
            pages: dict[int, list[_Piece]] = {}
            for item in items:
                text = _source_text(item, document, pdf, pages)
                if text is not None:
                    item["text"] = text
                    restored += 1
    except Exception as error:
        # The extraction is complete without this step.
        LOG.warning("code lines were not read from the PDF: %s", type(error).__name__)
    LOG.info("code listings with their lines read from the PDF: %d of %d", restored, len(items))


def _is_joined_code(item: Any) -> bool:
    if not isinstance(item, dict) or item.get("label") != "code":
        return False
    text = item.get("text")
    return isinstance(text, str) and bool(text.strip()) and "\n" not in text.strip()


def _source_text(
    item: Mapping[str, Any], document: Mapping[str, Any], pdf: Any, pages: dict[int, list[_Piece]]
) -> str | None:
    """The listing as the text layer has it, or None when it is not the same text."""
    lines: list[str] = []
    for region in item.get("prov") or []:
        number = region.get("page_no")
        if type(number) is not int or not 1 <= number <= pdf.page_count:
            return None
        page = pdf[number - 1]
        box = _box(region.get("bbox"), _page_height(document, number), page)
        if box is None:
            return None
        if number not in pages:
            pages[number] = _pieces(page)
        lines.extend(_lines([piece for piece in pages[number] if _inside(piece, box)]))
    text = "\n".join(lines).translate(_REPLACED)
    if len(lines) < 2 or _compared(text) != _compared(str(item["text"])):
        return None
    return text


def _compared(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text.translate(_REPLACED))
    return _NOT_COMPARED.sub("", folded)


def _page_height(document: Mapping[str, Any], number: int) -> float | None:
    pages = document.get("pages")
    page = pages.get(str(number)) if isinstance(pages, dict) else None
    height = ((page or {}).get("size") or {}).get("height")
    return float(height) if isinstance(height, (int, float)) else None


def _box(
    bbox: Any, height: float | None, page: Any
) -> tuple[float, float, float, float] | None:
    """Docling's region as (left, top, right, bottom) from the page's top left corner."""
    if not isinstance(bbox, dict) or height is None or page.rotation:
        return None
    if abs(page.rect.height - height) > _PAGE_TOLERANCE:
        return None
    try:
        left, top, right, bottom = (float(bbox[key]) for key in ("l", "t", "r", "b"))
    except (KeyError, TypeError, ValueError):
        return None
    if str(bbox.get("coord_origin", "TOPLEFT")).upper() == "BOTTOMLEFT":
        top, bottom = height - top, height - bottom
    return left - _MARGIN, top - _MARGIN, right + _MARGIN, bottom + _MARGIN


def _inside(piece: _Piece, box: tuple[float, float, float, float]) -> bool:
    left, top, right, bottom = box
    return left <= (piece.left + piece.right) / 2 <= right and top <= piece.middle <= bottom


def _pieces(page: Any) -> list[_Piece]:
    """Every horizontal run of text of the page."""
    found = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", ()):
            if tuple(round(value, 3) for value in line["dir"]) != (1.0, 0.0):
                continue
            chars = [
                (char["c"], char["bbox"], span["size"])
                for span in line["spans"]
                for char in span["chars"]
            ]
            visible = [char for char in chars if not char[0].isspace()]
            if not visible:
                continue
            text = "".join(char for char, _, _ in chars).strip()
            widths = [box[2] - box[0] for _, box, _ in visible]
            advance = median(widths)
            if max(widths) - min(widths) > _MONOSPACED_SPREAD * advance:
                advance = _PROPORTIONAL_SPACE * visible[0][2]
            found.append(
                _Piece(
                    text=text,
                    left=visible[0][1][0],
                    right=visible[-1][1][2],
                    top=min(box[1] for _, box, _ in visible),
                    bottom=max(box[3] for _, box, _ in visible),
                    advance=advance,
                )
            )
    return found


def _lines(pieces: list[_Piece]) -> list[str]:
    """The pieces as lines of text, with the indentation and blank lines of the page."""
    rows: list[list[_Piece]] = []
    for piece in sorted(pieces, key=lambda each: each.middle):
        if rows and piece.top < rows[-1][0].middle < piece.bottom:
            rows[-1].append(piece)
        else:
            rows.append([piece])
    if not rows:
        return []
    margin = min(piece.left for piece in pieces)
    gaps = [below[0].middle - above[0].middle for above, below in pairwise(rows)]
    lines = []
    for index, row in enumerate(rows):
        if index and len(gaps) > 1:
            blank = round(gaps[index - 1] / min(gaps)) - 1
            lines.extend([""] * min(max(blank, 0), _MAX_BLANK_LINES))
        lines.append(_line(sorted(row, key=lambda each: each.left), margin))
    return lines


def _line(row: list[_Piece], margin: float) -> str:
    text, right = "", margin
    for piece in row:
        spaces = round((piece.left - right) / piece.advance) if piece.advance > 0 else 0
        text += " " * max(spaces, 1 if text else 0) + piece.text
        right = piece.right
    return text
