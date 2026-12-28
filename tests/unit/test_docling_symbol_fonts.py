"""Symbol font characters get their Unicode name back (A11yDevs/acessilia#868)."""
# ruff: noqa: RUF001 - the characters that look alike are the point of these tests

from __future__ import annotations

from typing import Any

import httpx
import pytest

from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import docling_symbol_fonts, pymupdf_pdf
from acessilia_toolbox.providers.docling import DoclingProvider
from acessilia_toolbox.providers.docling_symbol_fonts import name_symbol_characters

DOT = "\uf0d7"


def _pdf(monkeypatch: pytest.MonkeyPatch, *pages: list[tuple[str, str]]) -> bytes:
    """A PDF whose pages report the given (font, text) spans.

    The spans are given by hand: PyMuPDF cannot write a font whose text map is the
    private use area, which is how office programs embed Symbol.
    """
    with pymupdf_pdf.fitz.open() as pdf:
        for _ in pages:
            pdf.new_page()
        payload = bytes(pdf.tobytes())

    read = docling_symbol_fonts._page_characters

    class _Page:
        def __init__(self, page: Any) -> None:
            self.spans = pages[page.number]

        def get_text(self, _: str) -> dict[str, Any]:
            spans = [{"font": font, "text": text} for font, text in self.spans]
            return {"blocks": [{"lines": [{"spans": spans}]}, {"type": 1}]}

    monkeypatch.setattr(docling_symbol_fonts, "_page_characters", lambda page: read(_Page(page)))
    return payload


def _document(text: str, page: int = 1) -> dict[str, Any]:
    return {"texts": [{"label": "text", "text": text, "orig": text, "prov": [{"page_no": page}]}]}


def _named(document: dict[str, Any], payload: bytes) -> str:
    assert name_symbol_characters(document, payload)
    return str(document["texts"][0]["text"])


@pytest.mark.parametrize(
    ("font", "code", "expected"),
    [
        ("ABCDEF+SymbolMT", "\uf0d7", "⋅"),
        ("Symbol", "\uf0b4", "×"),
        ("Symbol", "\uf0ae", "→"),
        ("Symbol", "\uf0b0", "°"),
        ("Symbol", "\uf06d", "μ"),
        ("Symbol", "\uf057", "Ω"),
        ("Symbol", "\uf0e5", "∑"),
        ("Wingdings-Regular", "\uf0fc", "✓"),
        ("Wingdings", "\uf0e0", "→"),
        ("Wingdings2", "\uf0fc", "\uf0fc"),
        ("Webdings", "\uf0fc", "\uf0fc"),
        ("CompanyIcons", "\uf0d7", "\uf0d7"),
        ("Symbol", "\uf0e6", "\uf0e6"),
    ],
)
def test_the_font_decides_what_the_code_means(
    monkeypatch: pytest.MonkeyPatch, font: str, code: str, expected: str
) -> None:
    payload = _pdf(monkeypatch, [("Calibri", "NA = 6.022 140 76 "), (font, code)])
    assert _named(_document(f"76 {code} 10"), payload) == f"76 {expected} 10"


def test_pymupdf_may_give_the_last_byte_of_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _pdf(monkeypatch, [("Calibri", "3 \u00d7 4"), ("SymbolMT", "\u00d7")])
    assert _named(_document(f"76 {DOT} 10, 3 \u00d7 4"), payload) == "76 ⋅ 10, 3 × 4"


def test_two_fonts_with_the_same_code_on_a_page_decide_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _pdf(monkeypatch, [("Symbol", "\uf0e0"), ("Wingdings", "\uf0e0")])
    assert _named(_document("a \uf0e0 b"), payload) == "a \uf0e0 b"


def test_only_the_item_page_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _pdf(monkeypatch, [("Symbol", DOT)], [("CompanyIcons", DOT)])
    assert _named(_document(DOT, page=1), payload) == "⋅"
    assert _named(_document(DOT, page=2), payload) == DOT


def test_table_cells_are_named_too(monkeypatch: pytest.MonkeyPatch) -> None:
    cell = {"text": f"10 {DOT} 2", "row_span": 1}
    table = {"data": {"table_cells": [cell], "grid": [[dict(cell)]]}, "prov": [{"page_no": 1}]}
    document: dict[str, Any] = {"tables": [table]}
    assert name_symbol_characters(document, _pdf(monkeypatch, [("Symbol", DOT)]))
    assert table["data"] == {
        "table_cells": [{"text": "10 ⋅ 2", "row_span": 1}],
        "grid": [[{"text": "10 ⋅ 2", "row_span": 1}]],
    }


def test_a_document_without_such_characters_does_not_open_the_pdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pymupdf_pdf, "fitz", None)
    assert name_symbol_characters(_document("plain × text"), b"not a pdf")


def test_text_stays_when_the_pdf_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    document = _document(DOT)
    assert name_symbol_characters(document, b"not a pdf")
    monkeypatch.setattr(pymupdf_pdf, "fitz", None)
    assert not name_symbol_characters(document, b"%PDF")
    assert document == _document(DOT)


@pytest.mark.parametrize("page", [0, 2, None, True])
def test_an_item_without_a_valid_page_stays(monkeypatch: pytest.MonkeyPatch, page: Any) -> None:
    payload = _pdf(monkeypatch, [("Symbol", DOT)])
    assert _named(_document(DOT, page=page), payload) == DOT


def test_the_adapter_names_the_characters_of_a_pdf_only(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _pdf(monkeypatch, [("Symbol", DOT)])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"document": {"json_content": _document(DOT)}})
        return httpx.Response(200, json={"docling": "2.0"})

    provider = DoclingProvider(
        ProviderDescriptor(id="docling", version="1", endpoint="http://docling")
    )
    monkeypatch.setattr(
        provider,
        "_client",
        lambda timeout=None: httpx.Client(
            transport=httpx.MockTransport(respond), base_url="http://docling"
        ),
    )

    def extracted(media_type: str) -> str:
        result = provider.execute(
            "document.structure.extract", payload, filename="a", media_type=media_type
        )
        assert result.configuration["symbol_fonts"] == docling_symbol_fonts.SYMBOL_FONTS_VERSION
        ((item, _),) = result.document.iterate_items()
        return str(item.text)

    assert extracted("application/pdf") == "⋅"
    assert extracted("text/html") == DOT
