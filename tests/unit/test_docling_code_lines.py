"""Code listings get their lines back from the PDF's text layer (A11yDevs/acessilia#1304)."""

from __future__ import annotations

import io
from typing import Any

import httpx
import pymupdf
import pytest

from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import pymupdf_pdf
from acessilia_toolbox.providers.docling import DoclingProvider, _convert_params
from acessilia_toolbox.providers.docling_code_lines import (
    _lines,
    _Piece,
    _same_text,
    restore_code_lines,
)

HEIGHT = 842.0
SOURCE = [
    "def area(r):", "    if r < 0:", "        return None", "", "    return 3.14 * r",
    "print(area(2))",
]


def _pdf(lines: list[str], *, font: str = "cour", rotation: int = 0) -> bytes:
    """One page with each line drawn where its indentation puts it, as a typesetter does."""
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=HEIGHT)
        page.insert_text((72, 60), "Listing 1", fontname="helv", fontsize=10)
        for index, line in enumerate(lines):
            if line:
                indent = pymupdf.get_text_length(line[: len(line) - len(line.lstrip())], font, 10)
                page.insert_text(
                    (72 + indent, 100 + 12 * index), line.lstrip(), fontname=font, fontsize=10
                )
        page.set_rotation(rotation)
        return bytes(pdf.tobytes())


def _document(text: str, *, label: str = "code", bottom: float = 170.0) -> dict[str, Any]:
    return {
        "texts": [
            {
                "self_ref": "#/texts/0",
                "label": label,
                "text": text,
                "prov": [
                    {
                        "page_no": 1,
                        "bbox": {
                            "l": 72, "t": HEIGHT - 90, "r": 400, "b": HEIGHT - bottom,
                            "coord_origin": "BOTTOMLEFT",
                        },
                    }
                ],
            }
        ],
        "pages": {"1": {"size": {"width": 595, "height": HEIGHT}}},
    }


def _joined(lines: list[str]) -> str:
    return " ".join(line.strip() for line in lines if line)


def _restored(document: dict[str, Any], pdf: bytes) -> str:
    restore_code_lines(document, pdf)
    return str(document["texts"][0]["text"])


@pytest.mark.parametrize("font", ["cour", "helv"])
def test_lines_indentation_and_blank_lines_come_back(font: str) -> None:
    assert _restored(_document(_joined(SOURCE)), _pdf(SOURCE, font=font)) == "\n".join(SOURCE)


def test_a_listing_without_indentation_comes_back() -> None:
    lines = ["cd /opt/example", "git pull", "docker compose pull"]
    assert _restored(_document(_joined(lines)), _pdf(lines)) == "\n".join(lines)


def test_what_docling_changes_in_the_text_does_not_stop_it() -> None:
    """A hyphen it dropped at a line end comes back; its straight quotes are the same text."""
    lines = ["tar --exclude-", "vcs 'a'"]
    assert _restored(_document("tar --excludevcs 'a'"), _pdf(lines)) == "\n".join(lines)
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=HEIGHT)
        writer = pymupdf.TextWriter(page.rect)
        for index, line in enumerate(["print(\u201ca\u201d)", "x = 'b'"]):
            writer.append((72, 100 + 12 * index), line, font=pymupdf.Font("cour"), fontsize=10)
        writer.write_text(page)
        curly = bytes(pdf.tobytes())
    plain = ['print("a")', "x = 'b'"]
    assert _restored(_document(_joined(plain)), curly) == "\n".join(plain)


@pytest.mark.parametrize(
    ("source", "delivered", "same"),
    [
        ("\u2018a\u2019 \ufb01le", "'a' file", True),
        ("ab-\ncd", "abcd", True),
        ("ab-\ncd", "ab- cd", True),
        ("a --b", "a --b", True),
        ("x = -1", "x = 1", False),
        ("x = 1", "x = -1", False),
        ("a-b\nc", "ab c", False),
        ("a--\nb", "a- b", True),
        ("a--\nb", "a b", False),
        ("a", "ab", False),
    ],
)
def test_only_a_hyphen_at_a_line_end_may_be_missing(
    source: str, delivered: str, same: bool
) -> None:
    assert _same_text(source, delivered) is same


def _piece(text: str, middle: float, *, left: float = 0.0, height: float = 10.0) -> _Piece:
    top, bottom = middle - height / 2, middle + height / 2
    return _Piece(text, left, left + 6.0 * len(text), top, bottom, 10.0, (0.6,) * len(text))


def test_pieces_without_height_do_not_break_the_lines() -> None:
    flat = [_piece(text, y, height=0.0) for text, y in (("a", 5.0), ("b", 17.0), ("c", 29.0))]
    assert _lines([*flat, _piece("d", 5.0, left=12.0, height=0.0)]) == ["a d", "b", "c"]


def test_an_offset_inside_a_line_adds_no_blank_lines() -> None:
    """A raised character just out of its line's reach is not the distance between lines."""
    pieces = [_piece("a", 0.0), _piece("b", 12.0), _piece("2", 9.0, left=6.0, height=4.0)]
    lines = _lines([*pieces, _piece("c", 24.0), _piece("d", 36.0)])
    assert "" not in lines


def test_a_glyph_of_another_width_keeps_the_indentation() -> None:
    wide = _piece("x -> y = 1", 12.0, left=24.0)
    wide = wide._replace(widths=(1.0, *wide.widths[1:]))
    assert _lines([_piece("def f(x):", 0.0), wide]) == ["def f(x):", "    x -> y = 1"]


@pytest.mark.parametrize("prov", [["not a region"], [{"page_no": 1, "bbox": {"l": "?"}}]])
def test_a_listing_that_fails_does_not_stop_the_next(prov: list[Any]) -> None:
    document = _document(_joined(SOURCE))
    document["texts"].insert(0, {"label": "code", "text": "a b", "prov": prov})
    assert restore_code_lines(document, _pdf(SOURCE)) is True
    assert [item["text"] for item in document["texts"]] == ["a b", "\n".join(SOURCE)]


def test_an_error_in_one_listing_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    from acessilia_toolbox.providers import docling_code_lines

    real, calls = docling_code_lines._source_text, []

    def fails_once(*args: Any) -> str | None:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("broken region")
        return real(*args)

    monkeypatch.setattr(docling_code_lines, "_source_text", fails_once)
    document = _document(_joined(SOURCE))
    document["texts"].insert(0, {"label": "code", "text": "a b", "prov": []})
    assert restore_code_lines(document, _pdf(SOURCE)) is True
    assert document["texts"][1]["text"] == "\n".join(SOURCE)


@pytest.mark.parametrize(
    ("document", "pdf"),
    [
        (_document("another text"), _pdf(SOURCE)),
        (_document(_joined(SOURCE), bottom=115.0), _pdf(SOURCE)),
        (_document(_joined(SOURCE), label="text"), _pdf(SOURCE)),
        (_document(_joined(SOURCE)), _pdf([])),
        (_document(_joined(SOURCE)), _pdf(SOURCE, rotation=90)),
        (_document(_joined(SOURCE)), b"not a pdf"),
        ({**_document(_joined(SOURCE)), "pages": {}}, _pdf(SOURCE)),
    ],
    ids=["other-text", "part", "prose", "scanned", "rotated", "unreadable", "no-page-size"],
)
def test_any_doubt_leaves_doclings_text(document: dict[str, Any], pdf: bytes) -> None:
    before = document["texts"][0]["text"]
    assert _restored(document, pdf) == before


def test_a_listing_that_already_has_lines_is_not_read_again() -> None:
    assert _restored(_document("a = 1\nb = 2"), _pdf(SOURCE)) == "a = 1\nb = 2"


def test_without_pymupdf_the_text_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    pdf = _pdf(SOURCE)
    monkeypatch.setattr(pymupdf_pdf, "fitz", None)
    assert _restored(_document(_joined(SOURCE)), pdf) == _joined(SOURCE)


def _adapter() -> DoclingProvider:
    descriptor = ProviderDescriptor.model_validate({
        "id": "docling", "version": "1.32", "endpoint": "http://docling-serve:5001",
        "capabilities": ["document.structure.extract"], "timeout_seconds": 5.0,
    })
    adapter = DoclingProvider(descriptor)

    def answer(request: httpx.Request) -> httpx.Response:
        request.read()
        if request.url.path == "/version":
            return httpx.Response(200, json={"docling-serve": "1.32.0"})
        return httpx.Response(200, json={"document": {"json_content": _document(_joined(SOURCE))}})

    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(answer), base_url=adapter.base_url
    )
    return adapter


def _extract(adapter: DoclingProvider, payload: bytes | io.BytesIO) -> ExtractionResult:
    return adapter.execute(
        "document.structure.extract", payload, filename="a.pdf", media_type="application/pdf"
    )


@pytest.mark.parametrize("stream", [False, True], ids=["bytes", "stream"])
def test_the_extraction_delivers_the_lines(stream: bool) -> None:
    adapter, pdf = _adapter(), _pdf(SOURCE)
    extraction = _extract(adapter, io.BytesIO(pdf) if stream else pdf)
    assert extraction.cache_write_allowed is True
    assert [item.text for item, _ in extraction.document.iterate_items()] == ["\n".join(SOURCE)]
    # The step is in the cache key and in the record, and is not sent to docling-serve.
    assert adapter.effective_options()["code_lines"] == extraction.configuration["code_lines"]
    assert "code_lines" not in _convert_params(adapter.descriptor, None)


def test_a_step_that_could_not_run_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next instance may have PyMuPDF, or room to stage the PDF."""
    pdf = _pdf(SOURCE)

    def no_space(*args: Any, **kwargs: Any) -> None:
        raise OSError("no space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(pymupdf_pdf.tempfile, "TemporaryDirectory", no_space)
        assert _extract(_adapter(), io.BytesIO(pdf)).cache_write_allowed is False
    monkeypatch.setattr(pymupdf_pdf, "fitz", None)
    assert _extract(_adapter(), pdf).cache_write_allowed is False


@pytest.mark.parametrize("pdf", [_pdf([]), _pdf(["other text"]), b"not a pdf"])
def test_a_document_without_the_lines_is_cached(pdf: bytes) -> None:
    assert _extract(_adapter(), pdf).cache_write_allowed is True
