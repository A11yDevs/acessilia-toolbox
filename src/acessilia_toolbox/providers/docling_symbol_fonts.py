"""Names the characters that a PDF draws with a symbol font (A11yDevs/acessilia#868).

The Symbol and Wingdings fonts number their glyphs on their own, and many PDFs give those
numbers as text, in the private use area (U+F020 to U+F0FF). Such a character means nothing
outside its font: no screen reader says it, and a PDF/UA that writes it in another font
fails ISO 14289-1, 7.21.8. This reads the font of each one in the PDF and puts the Unicode
character that the font draws in its place. A character of any other font, or without a
Unicode equivalent here, stays as it came: nothing is guessed.
"""
# ruff: noqa: RUF001 - the characters that look alike are the point of these tables

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any, BinaryIO

from acessilia_toolbox.core.errors import InvalidInputError

LOG = logging.getLogger(__name__)

#: Part of the extraction's effective options, so results cached before a change of this
#: step are not reused.
SYMBOL_FONTS_VERSION = "text-layer/1"

#: Where a symbol font's code goes when it is written as text.
_BASE = 0xF000
_PRIVATE = re.compile("[\uf020-\uf0ff]")

#: The collections of a Docling document whose items carry text and a page.
_COLLECTIONS = ("texts", "tables", "key_value_items", "form_items")


def _coded(first: int, characters: str) -> dict[int, str]:
    """Consecutive codes; a space marks one without an equivalent."""
    return {first + index: char for index, char in enumerate(characters) if char != " "}


#: Adobe's encoding of the Symbol font. The pieces that build a tall bracket or integral,
#: the radical's bar and the arrows' extensions are left out.
_SYMBOL = {
    0x20: " ",
    **_coded(0x21, "!∀#∃%&∋()∗+,−./0123456789:;<=>?"),
    **_coded(0x40, "≅ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ[∴]⊥_"),
    **_coded(0x61, "αβχδεφγηιϕκλμνοπθρστυϖωξψζ{|}∼"),
    **_coded(0xA0, "€ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓"),
    **_coded(0xB0, "°±″≥×∝∂•÷≠≡≈…  ↵"),
    **_coded(0xC0, "ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉"),
    **_coded(0xD0, "∠∇®©™∏√⋅¬∧∨⇔⇐⇑⇒⇓"),
    **_coded(0xE0, "◊⟨®©™∑"),
    0xF1: "⟩",
    0xF2: "∫",
}

#: The marks that slide editors offer as bullets, and the arrows they write for "->".
_WINGDINGS = {
    0x20: " ", 0x6C: "●", 0x6E: "■", 0x71: "❑", 0x72: "❒", 0x75: "◆", 0x76: "❖",
    0x9F: "•", 0xA7: "▪", 0xA8: "◻", 0xD8: "➢", 0xDF: "←", 0xE0: "→", 0xFC: "✓", 0xFE: "☑",
}

#: By the start of the font's name, its subset prefix and separators removed. The first
#: match counts. A font without a table draws glyphs that are not named here.
_FONTS: tuple[tuple[str, Mapping[int, str]], ...] = (
    ("symbol", _SYMBOL),
    ("wingdings2", {}),
    ("wingdings3", {}),
    ("wingdings", _WINGDINGS),
    ("webdings", {}),
)


def name_symbol_characters(document: dict[str, Any], payload: bytes | BinaryIO) -> bool:
    """Replace, in place, the symbol font characters of the document's text.

    Returns False when the step applied and could not run for a reason that is not the
    document's (PyMuPDF missing, no disk to stage it): that result must not be cached.
    """
    items = [
        item
        for collection in _COLLECTIONS
        for item in document.get(collection) or []
        if isinstance(item, dict) and _has_private(item)
    ]
    if not items:
        return True
    from acessilia_toolbox.providers import pymupdf_pdf

    if pymupdf_pdf.fitz is None:
        LOG.warning("PyMuPDF is not installed: %d items keep symbol font codes", len(items))
        return False
    try:
        with pymupdf_pdf._open_document(payload, "pdf", provider_id="docling") as pdf:
            pages: dict[int, dict[int, str]] = {}
            for item in items:
                named = _named_on(_item_pages(item, pdf.page_count), pdf, pages)
                if named:
                    _translate(item, named)
    except InvalidInputError:
        LOG.warning("symbol fonts were not read: PyMuPDF cannot open the PDF")
    except Exception as error:
        # The extraction is complete without this step.
        LOG.warning("symbol fonts were not read from the PDF: %s", type(error).__name__)
        return False
    left = sum(_has_private(item) for item in items)
    LOG.info("items with symbol font characters named: %d of %d", len(items) - left, len(items))
    return True


def _has_private(value: Any) -> bool:
    if isinstance(value, str):
        return _PRIVATE.search(value) is not None
    if isinstance(value, dict):
        return any(_has_private(each) for each in value.values())
    return isinstance(value, list) and any(_has_private(each) for each in value)


def _translate(value: Any, named: Mapping[int, str]) -> Any:
    """The value with its strings translated; dictionaries and lists change in place."""
    if isinstance(value, str):
        return value.translate(named)
    if isinstance(value, dict):
        for key, each in value.items():
            value[key] = _translate(each, named)
    elif isinstance(value, list):
        value[:] = [_translate(each, named) for each in value]
    return value


def _item_pages(item: Mapping[str, Any], page_count: int) -> set[int]:
    numbers = (
        region.get("page_no") for region in item.get("prov") or [] if isinstance(region, Mapping)
    )
    return {number for number in numbers if type(number) is int and 1 <= number <= page_count}


def _named_on(numbers: set[int], pdf: Any, pages: dict[int, dict[int, str]]) -> dict[int, str]:
    """What each code means on these pages; a code with two meanings has none."""
    for number in numbers - pages.keys():
        pages[number] = _page_characters(pdf[number - 1])
    meanings: dict[int, set[str]] = {}
    for number in numbers:
        for code, char in pages[number].items():
            meanings.setdefault(code, set()).add(char)
    return {
        code: next(iter(chars))
        for code, chars in meanings.items()
        if len(chars) == 1 and "" not in chars
    }


def _page_characters(page: Any) -> dict[int, str]:
    """The character of each code on the page, or "" when a font does not tell it."""
    found: dict[int, set[str]] = {}
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", ()):
            for span in line["spans"]:
                table = _font_table(span["font"])
                for char in span["text"]:
                    code = _private_code(char, in_symbol_font=table is not None)
                    if code is not None:
                        found.setdefault(code, set()).add((table or {}).get(code - _BASE, ""))
    return {code: next(iter(chars)) if len(chars) == 1 else "" for code, chars in found.items()}


def _private_code(char: str, *, in_symbol_font: bool) -> int | None:
    """The private use code of a symbol font's character, however PyMuPDF writes it.

    Depending on its version, PyMuPDF gives U+F0D7 or its last byte (U+00D7).
    """
    if _PRIVATE.fullmatch(char):
        return ord(char)
    if in_symbol_font and 0x20 <= ord(char) <= 0xFF:
        return _BASE + ord(char)
    return None


def _font_table(font: str) -> Mapping[int, str] | None:
    """What the codes of a symbol font draw, or None for any other font."""
    name = re.sub(r"[^a-z0-9]", "", font.rpartition("+")[2].lower())
    return next((table for start, table in _FONTS if name.startswith(start)), None)
