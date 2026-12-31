"""mineru-api adapter behavior, exercised over a simulated transport."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import jsonschema
import pytest
from docstruct.tables.ast import rows_from_table_ast
from docstruct.text.math_spans import inline_math_sources

from acessilia_toolbox.core.errors import (
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.mineru import MineruProvider
from acessilia_toolbox.providers.mineru_document import INLINE_MATH_NORMALIZATION_VERSION

# middle_json shape produced by the MinerU pipeline backend.
MIDDLE_JSON = {
    "_backend": "pipeline",
    "_version_name": "2.1.11",
    "pdf_info": [
        {
            "page_idx": 0,
            "page_size": [595, 842],
            "preproc_blocks": [
                {
                    "type": "title",
                    "bbox": [50.0, 20.0, 545.0, 80.0],
                    "lines": [
                        {"spans": [{"type": "text", "content": "Relatório Anual"}]}
                    ],
                },
                {
                    "type": "text",
                    "bbox": [50.0, 90.0, 545.0, 200.0],
                    "lines": [
                        {
                            "spans": [
                                {"type": "text", "content": "Resultados do "}
                            ]
                        },
                        {"spans": [{"type": "text", "content": "exercício"}]},
                    ],
                },
                {
                    "type": "table",
                    "bbox": [50.0, 210.0, 545.0, 400.0],
                    "blocks": [
                        {
                            "type": "table_body",
                            "lines": [
                                {
                                    "spans": [
                                        {
                                            "type": "table",
                                            "html": "<table><tr><td>2025</td></tr></table>",
                                        }
                                    ]
                                }
                            ],
                        }
                    ],
                },
                {
                    "type": "interline_equation",
                    "bbox": [100.0, 410.0, 500.0, 460.0],
                    "lines": [
                        {
                            "spans": [
                                {
                                    "type": "equation",
                                    "content": r"E = mc^2",
                                }
                            ]
                        }
                    ],
                },
                {
                    "type": "image",
                    "bbox": [50.0, 470.0, 300.0, 600.0],
                    "blocks": [],
                },
            ],
            "discarded_blocks": [],
        },
        {
            "page_idx": 1,
            "page_size": [595, 842],
            "preproc_blocks": [],
            "discarded_blocks": [],
        },
    ],
}

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mineru"

# MinerU 4 protocol: ordered blocks, normalized bboxes and source-page geometry.
# The fixture is validated against the DocVortex 2.0 schema below.
MIDDLE_JSON_V4 = json.loads(
    (FIXTURES / "middle_json_v4.json").read_text(encoding="utf-8")
)
MIDDLE_JSON_V4_SCHEMA = json.loads(
    (FIXTURES / "middle-2.0.schema.json").read_text(encoding="utf-8")
)

PARSE_RESPONSE = {
    "status": "completed",
    "files": [{"status": "completed", "content": {"middle_json": MIDDLE_JSON_V4}}],
}


def descriptor(**overrides: object) -> ProviderDescriptor:
    base = {
        "id": "mineru",
        "version": "4.0.12",
        "endpoint": "http://mineru-serve:5002",
        "capabilities": ["document.structure.extract"],
        "timeout_seconds": 5.0,
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def provider_with(handler, provider_id: str = "mineru") -> MineruProvider:
    factory = MineruProvider
    capability_id = "document.structure.extract"
    if provider_id == "mineru-layout":
        from acessilia_toolbox.providers.mineru_layout import MineruLayoutProvider

        factory = MineruLayoutProvider
        capability_id = "document.layout.analyze"
    elif provider_id == "mineru-ocr":
        from acessilia_toolbox.providers.mineru_ocr import MineruOcrProvider

        factory = MineruOcrProvider
        capability_id = "document.ocr"
    adapter = factory(descriptor(id=provider_id, capabilities=[capability_id]))
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


def parse_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/health":
        return httpx.Response(200, json={"version": "4.0.12"})
    return httpx.Response(200, json=PARSE_RESPONSE)


def extract(adapter: MineruProvider, **params: object):
    return adapter.execute(
        adapter.descriptor.capabilities[0],
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        parameters=params or None,
    )


# ── document facade ──────────────────────────────────────────────────


def _facade():
    from acessilia_toolbox.providers.mineru_document import MineruDocument

    return MineruDocument(MIDDLE_JSON)


def _v4_facade(payload=None, *, include_inline_math: bool = False):
    from acessilia_toolbox.providers.mineru_document import MineruDocument

    return MineruDocument(
        MIDDLE_JSON_V4 if payload is None else payload,
        include_inline_math=include_inline_math,
    )


def _walk_blocks(blocks):
    for block in blocks:
        if not isinstance(block, dict):
            continue
        yield block
        content = block.get("content")
        if isinstance(content, list):
            yield from _walk_blocks(content)


def test_document_facade_exposes_pages() -> None:
    document = _facade()
    assert document.page_count == 2
    assert document.pages[1].size.width == 595
    assert document.pages[1].size.height == 842


def test_document_facade_exposes_texts_tables_formulas() -> None:
    document = _facade()

    texts = document.texts
    assert len(texts) == 2
    assert texts[0].label == "title"
    assert texts[0].text == "Relatório Anual"
    assert texts[1].text == "Resultados do exercício"

    tables = document.tables
    assert len(tables) == 1
    assert tables[0].html == "<table><tr><td>2025</td></tr></table>"

    formulas = document.formulas
    assert len(formulas) == 1
    assert formulas[0].latex == r"E = mc^2"

    pictures = document.pictures
    assert len(pictures) == 1


def test_document_facade_bbox_and_pages() -> None:
    document = _facade()
    title = document.texts[0]
    assert title.page_no == 0
    assert title.bbox.as_tuple() == (50.0, 20.0, 545.0, 80.0)


def test_document_facade_full_text_preserves_reading_order() -> None:
    document = _facade()
    text = document.full_text
    assert text.index("Relatório Anual") < text.index("Resultados do exercício")


# ── MinerU 4 protocol ────────────────────────────────────────────────


def test_v4_fixture_matches_docvortex_schema() -> None:
    jsonschema.validate(instance=MIDDLE_JSON_V4, schema=MIDDLE_JSON_V4_SCHEMA)
    for block in _walk_blocks(
        block for page in MIDDLE_JSON_V4["pages"] for block in page.get("blocks") or []
    ):
        bbox = block.get("bbox")
        if bbox is None:
            continue
        assert all(0.0 <= value <= 1.0 for value in bbox)
        assert bbox[0] < bbox[2]
        assert bbox[1] < bbox[3]


def test_v4_normalized_bbox_is_converted_with_source_page_geometry() -> None:
    document = _v4_facade()
    paragraph = next(
        item for item in document.texts if item.text.startswith("Use ")
    )
    assert paragraph.bbox.as_tuple() == pytest.approx((59.5, 126.3, 535.5, 210.5))
    assert paragraph.bbox.coord_origin.value == "TOPLEFT"
    provenance = paragraph.prov[0]
    assert provenance.page_no == 1
    assert provenance.bbox.as_tuple() == pytest.approx((59.5, 126.3, 535.5, 210.5))


def test_v4_partial_page_selection_keeps_source_page_numbers_and_sizes() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["page_idx"] = 3
    payload["pages"][1]["page_idx"] = 6
    payload["extensions"]["docvortex_layout"]["pages"] = [
        {"page_idx": 3, "width_pt": 612, "height_pt": 792},
        {"page_idx": 6, "width_pt": 595, "height_pt": 842},
    ]

    document = _v4_facade(payload)

    assert sorted(document.pages) == [4, 7]
    assert document.pages[4].size.width == 612
    assert document.pages[7].size.height == 842
    title = document.texts[0]
    assert title.prov[0].page_no == 4
    assert title.bbox.as_tuple() == pytest.approx((61.2, 15.84, 550.8, 47.52))
    second_page = next(item for item in document.texts if item.text == "Segunda página")
    assert second_page.prov[0].page_no == 7
    assert second_page.bbox.as_tuple() == pytest.approx((59.5, 84.2, 535.5, 126.3))


def test_v4_inline_spans_preserve_equation_code_and_hyperlink_text() -> None:
    document = _v4_facade(include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Use "))
    assert paragraph.text == r"Use \(x^2\) and print(x) linked text"
    assert inline_math_sources(paragraph.text) == ["x^2"]


def test_v4_inline_math_handles_adjacent_and_consecutive_equations() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": "variável"},
        {"type": "equation_inline", "content": "x"},
        {"type": "equation_inline", "content": "y"},
        {"type": "text", "content": " final"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("variável"))

    assert paragraph.text == r"variável\(x\)\(y\) final"
    assert inline_math_sources(paragraph.text) == ["x", "y"]


def test_v4_inline_math_uses_dollars_when_formula_contains_a_closing_delimiter() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": "Condição "},
        {"type": "equation_inline", "content": r"\text{para \(x>0\)}"},
        {"type": "text", "content": " no modelo"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Condição "))

    assert paragraph.text == r"Condição $\text{para \(x>0\)}$ no modelo"
    assert inline_math_sources(paragraph.text) == [r"\text{para \(x>0\)}"]


def test_v4_inline_math_preserves_safe_formula_when_another_cannot_be_delimited() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": "A "},
        {"type": "equation_inline", "content": "y"},
        {"type": "text", "content": r" veja o código \( e calcule "},
        {"type": "equation_inline", "content": "x"},
        {"type": "text", "content": "5"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("A "))

    assert paragraph.text == r"A \(y\) veja o código \( e calcule x5"
    assert inline_math_sources(paragraph.text) == ["y"]


def test_v4_inline_math_keeps_a_separable_formula_after_conflicting_boundaries() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": r"Literal \( and "},
        {"type": "equation_inline", "content": "x"},
        {"type": "text", "content": "5, "},
        {"type": "equation_inline", "content": "y"},
        {"type": "text", "content": "6 then "},
        {"type": "equation_inline", "content": "z"},
        {"type": "text", "content": "."},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Literal "))

    assert paragraph.text == r"Literal \( and x5, y6 then $z$."
    assert inline_math_sources(paragraph.text) == ["z"]


def test_v4_inline_math_tries_full_preservation_before_omitting_a_formula() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": r"Valor \(a\) e x"},
        {"type": "equation_inline", "content": "y"},
        {"type": "text", "content": " e "},
        {"type": "equation_inline", "content": r"\text{para \(z\)}"},
        {"type": "text", "content": ", depois "},
        {"type": "equation_inline", "content": r"\text{com \(w\)}"},
        {"type": "text", "content": "."},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Valor "))

    assert paragraph.text == (
        r"Valor \(a\) e x\(y\) e $\text{para \(z\)}$, depois $\text{com \(w\)}$."
    )
    assert inline_math_sources(paragraph.text) == [
        "a", "y", r"\text{para \(z\)}", r"\text{com \(w\)}"
    ]


def test_v4_inline_math_uses_formula_whitespace_when_checking_dollar_boundaries() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": r"Literal \( conflicts; value"},
        {"type": "equation_inline", "content": " z "},
        {"type": "text", "content": "."},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Literal "))

    assert paragraph.text == r"Literal \( conflicts; value $z$ ."
    assert inline_math_sources(paragraph.text) == ["z"]


def test_v4_inline_math_keeps_an_escaped_dollar_in_the_candidate_formula() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": r"Literal \( conflicts; "},
        {"type": "equation_inline", "content": r"\$"},
        {"type": "text", "content": " and "},
        {"type": "equation_inline", "content": "z"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Literal "))

    assert paragraph.text == r"Literal \( conflicts; $\$$ and $z$"
    assert inline_math_sources(paragraph.text) == [r"\$", "z"]


def test_v4_inline_math_long_conflict_paragraph_uses_a_bounded_number_of_candidates() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": r"Nota sobre a sequência \( antes de fórmulas: "},
        *[
            part
            for index in range(256)
            for part in (
                {"type": "equation_inline", "content": f"x_{{{index}}}"},
                {"type": "text", "content": " + "},
            )
        ],
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Nota sobre"))

    assert inline_math_sources(paragraph.text) == [f"x_{{{index}}}" for index in range(256)]


def test_v4_inline_math_keeps_existing_plain_math_before_equation() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": "$a$ and "},
        {"type": "equation_inline", "content": "x"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("$a$"))

    assert paragraph.text == r"$a$ and \(x\)"
    assert inline_math_sources(paragraph.text) == ["a", "x"]


def test_v4_inline_math_does_not_pair_with_dollar_text_in_code() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "code_inline", "content": "Path $PATH +"},
        {"type": "text", "content": " fórmula "},
        {"type": "equation_inline", "content": "x^2"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("Path "))

    assert paragraph.text == r"Path $PATH + fórmula \(x^2\)"
    assert inline_math_sources(paragraph.text) == ["x^2"]


def test_v4_inline_math_preserves_text_when_no_delimiter_is_safe() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "code_inline", "content": r"\("},
        {"type": "code_inline", "content": "Path $PATH +"},
        {"type": "equation_inline", "content": "x^2"},
        {"type": "text", "content": "5"},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith(r"\("))

    assert paragraph.text == r"\(Path $PATH +x^25"
    assert inline_math_sources(paragraph.text) == []


def test_v4_inline_equation_keeps_currency_code_and_link_as_prose() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][2]["content"] = [
        {"type": "text", "content": "O preço é R$ 5; use código "},
        {"type": "code_inline", "content": r"\("},
        {"type": "text", "content": " então fórmula "},
        {"type": "equation_inline", "content": " x^2 "},
        {"type": "text", "content": "; no código aparece "},
        {"type": "code_inline", "content": "price = '$5'"},
        {"type": "text", "content": " e veja "},
        {
            "type": "hyperlink",
            "url": "https://example.com/",
            "content": [{"type": "text", "content": "este link"}],
        },
        {"type": "equation_inline", "content": "  "},
    ]

    document = _v4_facade(payload, include_inline_math=True)
    paragraph = next(item for item in document.texts if item.text.startswith("O preço é"))

    assert paragraph.text == (
        "O preço é R$ 5; use código "
        r"\("
        " então fórmula  $x^2$ ; no código aparece price = '$5' e veja este link  "
    )
    assert inline_math_sources(paragraph.text) == ["x^2"]
    assert "$$" not in paragraph.text


def test_v4_inline_equations_are_marked_only_in_canonical_prose() -> None:
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][0]["content"] = [
        {"type": "text", "content": "Título "},
        {"type": "equation_inline", "content": "x^2"},
    ]
    payload["pages"][0]["blocks"][4]["content"][1]["content"] = [
        {"type": "text", "content": "Tabela "},
        {"type": "equation_inline", "content": "x^2"},
    ]
    payload["pages"][0]["blocks"][7]["content"] = [
        {"type": "code_body", "content": "print(x^2)"},
        {
            "type": "algorithm_body",
            "content": [
                {"type": "text", "content": "compute "},
                {"type": "equation_inline", "content": "x^2"},
            ],
        },
    ]

    document = _v4_facade(payload, include_inline_math=True)
    title = next(item for item in document.texts if item.label == "title")
    paragraph = next(item for item in document.texts if item.text.startswith("Use "))
    caption = next(item for item in document.texts if item.text.startswith("Tabela "))
    code = next(item for item in document.texts if item.label == "code")

    assert title.text == "Título x^2"
    assert paragraph.text == r"Use \(x^2\) and print(x) linked text"
    assert caption.text == r"Tabela \(x^2\)"
    assert code.text == "print(x^2)\ncompute x^2"
    assert inline_math_sources(title.text) == []
    assert inline_math_sources(paragraph.text) == ["x^2"]
    assert inline_math_sources(caption.text) == ["x^2"]
    assert inline_math_sources(code.text) == []


def test_v4_table_equation_and_visual_annotations_are_read() -> None:
    document = _v4_facade()

    table = document.tables[0]
    assert table.html == "<table><tr><td>2025</td></tr></table>"
    assert table.table_ast is not None
    assert rows_from_table_ast(table.table_ast) == [["2025"]]

    formula = document.formulas[0]
    assert formula.latex == "E = mc^2"
    assert formula.text == "E = mc^2"

    texts = [item.text for item in document.texts]
    assert "Tabela 1" in texts
    assert "Figura 1" in texts
    assert "Nota de rodapé" in texts
    assert "print(1)" in texts


def test_v4_titles_lists_and_headings_map_to_document_types() -> None:
    document = _v4_facade()
    title = document.texts[0]
    assert (title.raw_label, title.label, title.level) == ("doc_title", "title", 1)
    heading = document.texts[1]
    assert (heading.raw_label, heading.label, heading.level) == (
        "paragraph_title",
        "heading",
        2,
    )
    list_items = [item for item in document.texts if item.label == "list_item"]
    assert [item.text for item in list_items] == ["Primeiro item", "Segundo item"]
    assert document.full_text.startswith("Relatório Anual\n\nResultados")


# ── provider adapter ─────────────────────────────────────────────────


def test_extraction_wraps_the_middle_json() -> None:
    extraction = extract(provider_with(parse_handler))

    assert extraction.backend == "mineru"
    assert extraction.version == "4.0.12"
    document = extraction.document
    assert document.page_count == 2
    assert len(document.texts) == 10


def test_parse_request_carries_defaults_and_parameters() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"version": "4.0.12"})
        captured["data"] = dict(request.url.params) if request.url.query else None
        captured["content_type"] = request.headers.get("content-type", "")
        return httpx.Response(200, json=PARSE_RESPONSE)

    extract(provider_with(handler), tier="basic", ocr_mode="ocr")

    assert "multipart/form-data" in str(captured["content_type"])
    assert captured["data"]["tier"] == "basic"
    assert captured["data"]["ocr_mode"] == "ocr"
    assert captured["data"]["output_formats"] == "middle_json"


def test_empty_results_raise_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "completed", "files": []})

    with pytest.raises(ProviderExecutionError):
        extract(provider_with(handler))


def test_missing_middle_json_raises_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "completed", "files": [{"status": "completed", "content": {}}]},
        )

    with pytest.raises(ProviderExecutionError):
        extract(provider_with(handler))


def test_middle_json_as_serialized_string_is_accepted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "completed", "files": [
                {"status": "completed", "content": {"middle_json": json.dumps(MIDDLE_JSON_V4)}}
            ]},
        )

    extraction = extract(provider_with(handler))
    assert extraction.document.page_count == 2
    assert len(extraction.document.texts) == 10


def test_http_error_maps_to_provider_execution_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": "bad file"})

    with pytest.raises(ProviderExecutionError) as excinfo:
        extract(provider_with(handler))
    assert excinfo.value.details.get("status_code") == 422
    assert "mineru-api rejected the document: HTTP 422 - bad file" in str(excinfo.value)


def test_timeout_maps_to_provider_timeout_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow")

    with pytest.raises(ProviderTimeoutError):
        extract(provider_with(handler))


def test_connection_error_maps_to_provider_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(ProviderUnavailableError):
        extract(provider_with(handler))


def test_health_uses_v1_probe() -> None:
    health = provider_with(parse_handler).health()
    assert health.healthy is True
    assert health.version == "4.0.12"


def test_health_reports_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    health = provider_with(handler).health()
    assert health.healthy is False
    assert "ConnectError" in (health.detail or "")


def test_registry_creates_mineru_adapters() -> None:
    for provider_id in ("mineru", "mineru-layout", "mineru-ocr"):
        adapter = create_adapter(descriptor(id=provider_id))
        assert adapter.descriptor.id == provider_id


# ── layout provider ──────────────────────────────────────────────────


def test_layout_provider_classifies_regions() -> None:
    extraction = extract(provider_with(parse_handler, "mineru-layout"))

    regions = extraction.configuration["layout_regions"]
    types = {region["type"] for region in regions}
    assert {
        "title",
        "text",
        "list_block",
        "table",
        "formula",
        "embedded_image",
    } <= types
    assert regions[0]["page"] == 0
    title = next(region for region in regions if region["source_label"] == "title")
    assert title["raw_label"] == "doc_title"
    assert title["bbox"]["right"] == pytest.approx(535.5)
    assert extraction.configuration["region_count"] == len(regions)
    assert extraction.configuration["backend"] == "mineru-layout"


# ── ocr provider ─────────────────────────────────────────────────────


def test_ocr_provider_flattens_text_items() -> None:
    extraction = extract(provider_with(parse_handler, "mineru-ocr"), lang="ch")

    items = extraction.configuration["ocr_items"]
    assert len(items) == 10
    assert items[0]["text"] == "Relatório Anual"
    assert items[0]["page"] == 0
    assert "Relatório Anual" in extraction.configuration["full_text"]
    assert extraction.configuration["language"] == "ch"
    assert extraction.configuration["backend"] == "mineru-ocr"


def test_v4_document_preserves_geometry_reading_order_and_components() -> None:
    from acessilia_toolbox.providers.mineru_document import MineruDocument

    document = MineruDocument(MIDDLE_JSON_V4)
    assert document.pages[1].size.width == 595
    assert document.pages[1].size.height == 842
    assert [item.text for item in document.texts] == [
        "Relatório Anual",
        "Resultados",
        "Use x^2 and print(x) linked text",
        "Primeiro item",
        "Segundo item",
        "Tabela 1",
        "Figura 1",
        "print(1)",
        "Nota de rodapé",
        "Segunda página",
    ]
    assert document.tables[0].html == "<table><tr><td>2025</td></tr></table>"
    assert document.formulas[0].latex == r"E = mc^2"
    assert document.pictures[0].label == "image"
    assert document.version_name == "4.0.12"


def test_v4_async_202_uses_task_result(monkeypatch: pytest.MonkeyPatch) -> None:
    import acessilia_toolbox.providers.mineru as module

    monkeypatch.setattr(module, "sleep", lambda seconds: None)
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/v1/file_parse":
            return httpx.Response(202, json={"task_id": "job-123"})
        return httpx.Response(200, json=PARSE_RESPONSE)

    assert extract(provider_with(handler)).document.page_count == 2
    assert requests == ["/v1/file_parse", "/v1/tasks/job-123/result"]


def test_v4_downloads_middle_json_when_not_inlined() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/file_parse":
            return httpx.Response(200, json={"status": "completed", "files": [
                {"status": "completed", "output_files": {
                    "middle_json": {"file_id": "artifact-1"}
                }}
            ]})
        assert request.url.path == "/v1/files/artifact-1/content"
        return httpx.Response(200, json=MIDDLE_JSON_V4)

    assert extract(provider_with(handler)).document.page_count == 2


def test_v4_rejects_unrecognized_schema() -> None:
    invalid = {**MIDDLE_JSON_V4, "schema": "docvortex.model"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "completed", "files": [
            {"status": "completed", "content": {"middle_json": invalid}}
        ]})

    with pytest.raises(ProviderExecutionError):
        extract(provider_with(handler))


def test_v4_manifest_uses_converted_geometry_and_full_content(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from acessilia_toolbox.core.normalization.builder import build_processing_manifest
    from acessilia_toolbox.core.normalization.extraction import ExtractionResult
    from acessilia_toolbox.providers.mineru_document import MineruDocument

    now = datetime.now(UTC)
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-test")
    payload = copy.deepcopy(MIDDLE_JSON_V4)
    payload["pages"][0]["blocks"][4]["content"][1]["content"] = [
        {"type": "text", "content": "Tabela 1 e "},
        {"type": "equation_inline", "content": "x^2"},
    ]
    extraction = ExtractionResult(
        document=MineruDocument(payload, include_inline_math=True),
        backend="mineru",
        started_at=now,
        completed_at=now,
        duration_ms=0,
        version="4.0.12",
        configuration={"extractor": "mineru-v1"},
    )

    manifest = build_processing_manifest(source, extraction)

    assert manifest.title == "Relatório Anual"
    by_text = {element.text: element for element in manifest.elements if element.text}
    assert by_text["Relatório Anual"].type == "title"
    assert by_text["Resultados"].type == "heading"
    assert by_text["Resultados"].hierarchy_level == 2
    paragraph = by_text[r"Use \(x^2\) and print(x) linked text"]
    assert paragraph.type == "paragraph"
    assert paragraph.provenance[0].bbox is not None
    assert paragraph.provenance[0].bbox.left == pytest.approx(59.5)
    assert paragraph.provenance[0].bbox.top == pytest.approx(126.3)
    assert paragraph.provenance[0].bbox.coord_origin == "TOPLEFT"
    caption = by_text[r"Tabela 1 e \(x^2\)"]
    assert caption.type == "caption"
    table = next(element for element in manifest.elements if element.type == "table")
    assert rows_from_table_ast(table.metadata["table_ast"]) == [["2025"]]
    formula = next(element for element in manifest.elements if element.type == "formula")
    assert formula.text == "E = mc^2"
    assert all(element.type != "unknown" for element in manifest.elements)


def test_mineru_structure_extract_omits_formula_latex_by_default_and_reports_options(
    tmp_path: Path,
) -> None:
    """#169: keep document.structure.extract structural and report effective options."""
    from acessilia_toolbox.core.normalization.builder import build_processing_manifest

    adapter = MineruProvider(descriptor(config={"tier": "basic", "ocr_mode": "txt"}))
    transport = httpx.MockTransport(parse_handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )

    extraction = extract(adapter)
    assert extraction.configuration["tier"] == "basic"
    assert extraction.configuration["ocr_mode"] == "txt"
    assert extraction.configuration["formula_enable"] is False
    assert extraction.configuration["table_enable"] is True
    assert extraction.version_verified is True
    assert len(extraction.document.formulas) == 1
    assert extraction.document.formulas[0].latex is None
    assert extraction.document.formulas[0].text == ""
    assert extraction.document.tables[0].html == "<table><tr><td>2025</td></tr></table>"

    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-test")
    manifest = build_processing_manifest(source, extraction)
    formula = next(element for element in manifest.elements if element.type == "formula")
    assert formula.text is None
    assert formula.provenance[0].bbox is not None
    assert manifest.extractor.configuration["formula_enable"] is False
    assert manifest.extractor.configuration["ocr_mode"] == "txt"
    # Inline prose has no standalone crop geometry; structural extraction marks
    # it for canonical preparation while preserving the source text.
    paragraph = next(
        element
        for element in manifest.elements
        if element.type == "paragraph" and (element.text or "").startswith("Use ")
    )
    assert paragraph.text == r"Use \(x^2\) and print(x) linked text"


def test_mineru_sibling_layout_and_ocr_retain_formula_content_by_default() -> None:
    """P1-06: layout and OCR capabilities keep formula text/preview unchanged."""
    layout_extraction = extract(provider_with(parse_handler, "mineru-layout"))
    assert layout_extraction.configuration["formula_enable"] is True
    formula_region = next(
        region
        for region in layout_extraction.configuration["layout_regions"]
        if region["type"] == "formula"
    )
    assert formula_region["text_preview"] == "E = mc^2"
    layout_text = next(
        region
        for region in layout_extraction.configuration["layout_regions"]
        if region["source_label"] == "text"
    )
    assert layout_text["text_preview"] == "Use x^2 and print(x) linked text"
    assert inline_math_sources(layout_text["text_preview"]) == []

    ocr_extraction = extract(provider_with(parse_handler, "mineru-ocr"), lang="pt")
    assert ocr_extraction.configuration["formula_enable"] is True
    assert "E = mc^2" in ocr_extraction.configuration["full_text"]
    assert "Use x^2 and print(x) linked text" in ocr_extraction.configuration["full_text"]
    assert inline_math_sources(ocr_extraction.configuration["full_text"]) == []


def test_mineru_formula_enable_override_retains_latex_and_validates_types() -> None:
    from acessilia_toolbox.core.errors import InvalidInputError

    extraction = extract(provider_with(parse_handler), formula_enable=True, ocr_mode="ocr")
    assert extraction.configuration["formula_enable"] is True
    assert extraction.configuration["ocr_mode"] == "ocr"
    assert (
        extraction.configuration["inline_math_normalization"] == INLINE_MATH_NORMALIZATION_VERSION
    )
    assert extraction.document.formulas[0].latex == "E = mc^2"

    with pytest.raises(InvalidInputError, match="formula_enable"):
        extract(provider_with(parse_handler), formula_enable="yes")
    with pytest.raises(InvalidInputError, match="table_enable"):
        extract(provider_with(parse_handler), table_enable=False)
    with pytest.raises(InvalidInputError, match="start_page_id"):
        extract(provider_with(parse_handler), start_page_id="abc")
    with pytest.raises(InvalidInputError, match="end_page_id"):
        extract(provider_with(parse_handler), end_page_id=True)


def test_mineru_descriptor_config_changes_executor_cache_key() -> None:
    from acessilia_toolbox.core.capability import CapabilityRegistry
    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.core.provider import ProviderRegistry

    root = Path(__file__).resolve().parents[2]
    caps = CapabilityRegistry.from_directory(root / "capabilities")

    def run_with_config(cfg: dict[str, object]) -> str:
        desc = descriptor(config=cfg)
        adapter = MineruProvider(desc)
        transport = httpx.MockTransport(parse_handler)
        adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
            transport=transport, base_url=adapter.base_url
        )
        executor = CapabilityExecutor(caps, ProviderRegistry([desc]), lambda _: adapter)
        res = executor.execute(
            "document.structure.extract",
            b"%PDF-test",
            filename="sample.pdf",
            media_type="application/pdf",
        )
        return res.provenance.cache_key or ""

    default_key = run_with_config({"tier": "basic"})
    formula_on_key = run_with_config({"tier": "basic", "formula_enable": True})
    standard_tier_key = run_with_config({"tier": "standard"})
    assert default_key != formula_on_key
    assert default_key != standard_tier_key
    assert default_key == run_with_config({"tier": "basic", "formula_enable": False})
