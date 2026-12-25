"""Code listings get their lines back from the PDF's text layer (A11yDevs/acessilia#1304)."""

from __future__ import annotations

import io
from typing import Any

import httpx
import pymupdf
import pytest

from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import pymupdf_pdf
from acessilia_toolbox.providers.docling import DoclingProvider, _convert_params
from acessilia_toolbox.providers.docling_code_lines import _compared, restore_code_lines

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
    assert _compared("\u2018a\u2019 \ufb01le") == _compared("'a' file")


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


@pytest.mark.parametrize("stream", [False, True], ids=["bytes", "stream"])
def test_the_extraction_delivers_the_lines(stream: bool) -> None:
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
    pdf = _pdf(SOURCE)
    extraction = adapter.execute(
        "document.structure.extract",
        io.BytesIO(pdf) if stream else pdf,
        filename="a.pdf",
        media_type="application/pdf",
    )
    assert [item.text for item, _ in extraction.document.iterate_items()] == ["\n".join(SOURCE)]
    # The step is in the cache key and in the record, and is not sent to docling-serve.
    assert adapter.effective_options()["code_lines"] == extraction.configuration["code_lines"]
    assert "code_lines" not in _convert_params(descriptor, None)
