"""``document.canonical.prepare@1`` (A11yDevs/acessilia#804, task 12B-1)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
)
from acessilia_toolbox.core.normalization.models import ManifestElement
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import canonical_pages, canonical_prepare
from acessilia_toolbox.operations.canonical_pages import AssemblyTexts, assemble_pages
from acessilia_toolbox.operations.docstruct_envelope import digest
from acessilia_toolbox.providers import create_adapter, docstruct_envelope_provider

ROOT = Path(__file__).resolve().parents[2]
CAPABILITY = "document.canonical.prepare"
PROVIDERS = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
ORACLE = json.loads(
    (ROOT / "tests/fixtures/canonical_prepare/core_oracle.json").read_text(encoding="utf-8")
)["cases"]
TEXTS = {
    "letterhead": "Logo. {lines}.",
    "scene_text": "Text in the image: {fragments}.",
    "undescribed_picture_with_text": "Picture with text",
    "undescribed_picture": "Picture",
    "image_in_page_text": "Image",
    "table_detected": "Table detected",
    "formula_detected": "Formula detected.",
    "no_text_in_document": "This document has no text.",
}


def schema(kind: str) -> dict[str, Any]:
    path = ROOT / f"schemas/canonical-prepare-{kind}@1.json"
    return json.loads(path.read_text(encoding="utf-8"))


REQUEST_SCHEMA, RESULT_SCHEMA = schema("request"), schema("result")


def execute(body: Any) -> dict[str, Any]:
    adapter = create_adapter(PROVIDERS.resolve(CAPABILITY))
    data = json.dumps(body, ensure_ascii=False).encode()
    return adapter.execute(
        CAPABILITY, data, filename="request.json", media_type="application/json"
    ).document


def run(body: dict[str, Any]) -> dict[str, Any]:
    """Execute one valid request, holding both sides to the published schemas."""
    jsonschema.validate(body, REQUEST_SCHEMA)
    document = execute(body)
    jsonschema.validate(document, RESULT_SCHEMA)
    return document


def element(element_id: str, kind: str = "paragraph", text: str | None = "Text.", **extra: Any):
    return {
        "id": element_id,
        "type": kind,
        "raw_label": kind,
        "reading_order": 1,
        "hierarchy_level": 1,
        "text": text,
        "source_ref": None,
        "parent_id": None,
        "page_number": 1,
        "confidence": None,
        "provenance": [],
        "metadata": {},
        **extra,
    }


def elements(*items: dict[str, Any]) -> dict[str, Any]:
    ordered = [{**item, "reading_order": order} for order, item in enumerate(items, start=1)]
    page = {
        "page_number": 1,
        "width": 600.0,
        "height": 800.0,
        "element_ids": [i["id"] for i in items],
    }
    return {"representation": "elements", "pages": [page], "elements": ordered}


def request(structure: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "contract": "canonical-prepare@1",
        "source": {"document_id": "d-1", "revision": "r-1", "digest": digest(structure)},
        "structure": structure,
        "document": {
            "default_title": "Report",
            "language": "en",
            "verbosity": "detailed",
            "audience": ["reader"],
            "source_name": "report.pdf",
        },
        "texts": dict(TEXTS),
        "conversions": [],
        "recorded_conversions": [],
        **changes,
    }


def converted(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The conversions the recorded Core got for what ``result`` still lacks."""
    found: dict[tuple[bool, str], dict[str, Any]] = {}
    for item in result["math"]["expressions"]:
        display, latex = item["display"], item["latex"]
        for kind in item["missing"]:
            entry = found.setdefault((display, latex), {"display": display, "latex": latex})
            entry[kind] = (
                f"<math><mtext>{len(latex)}</mtext></math>"
                if kind == "mathml"
                else f"{'formula' if display else 'span'}: {latex}"
            )
    return list(found.values())


def blocks(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [block for page in result["pages"] for block in page["blocks"]]


# -- Parity with the core ------------------------------------------------------


@pytest.mark.parametrize("case", ORACLE, ids=lambda case: case["name"].split("::", 1)[-1])
def test_the_result_is_the_one_the_core_built(case: dict[str, Any]) -> None:
    body, expected = case["request"], case["expected"]

    first = run(body)
    assert first["pages"] == expected["pages"]
    assert first["document"] == expected["document"]
    assert first["math"]["variables"] == expected["variables"]
    assert first["minimal_section"] is expected["minimal_section"]
    assert first["counts"]["block_count"] == expected["block_count"]
    # What is missing is what the core asked the Toolbox to convert, in order.
    asked = [
        [kind, item["latex"]] for item in first["math"]["expressions"] for kind in item["missing"]
    ]
    assert asked == expected["calls"]

    second = run({**body, "conversions": converted(first)})
    assert second["document"] == expected.get("converted_document", expected["document"])
    assert second["pages"] == first["pages"]
    assert second["math"] == {
        "variables": first["math"]["variables"],
        "expressions": [{**item, "missing": []} for item in first["math"]["expressions"]],
    }

    # Every element is accounted for.
    shown = {block["metadata"]["manifest_element_id"] for block in blocks(first)}
    merged = {key for item in first["merged_lists"] for key in item["element_ids"]}
    omitted = {item["element_id"] for item in first["omitted"]}
    assert {item["id"] for item in body["structure"]["elements"]} <= shown | merged | omitted
    assert not omitted & (shown | merged)


@pytest.mark.parametrize("case", ORACLE[::10], ids=lambda case: case["name"].split("::", 1)[-1])
def test_the_pages_of_an_earlier_call_give_the_same_document(case: dict[str, Any]) -> None:
    first = run(case["request"])
    structure = {"representation": "pages", "text": "", "pages": first["pages"]}

    caller = {key: case["request"][key] for key in ("document", "texts")}
    again = run(request(structure, **caller))

    assert again["pages"] is None and again["omitted"] == []
    assert {**again["document"], "id": None} == {**first["document"], "id": None}
    assert again["math"] == first["math"]


def test_the_recorded_cases_reach_every_reason() -> None:
    seen = {item["reason"] for case in ORACLE for item in execute(case["request"])["omitted"]}
    published = RESULT_SCHEMA["$defs"]["OmittedElement"]["properties"]["reason"]["enum"]
    # The recorded core left the captions as paragraphs (A11yDevs/acessilia#1308).
    assert seen == set(published) - {"table_caption"}


# -- Table captions ------------------------------------------------------------


def table_element(**extra: Any) -> dict[str, Any]:
    cells = [{"text": "Water", "header": False, "scope": "none", "rowspan": 1, "colspan": 1}]
    tree = {"header": [], "body": [{"cells": cells}], "footer": []}
    return element("t", "table", None, metadata={"table_ast": {**tree, **extra}})


def caption(key: str = "c", text: str = "Table 1. Samples", **extra: Any) -> dict[str, Any]:
    return element(key, "caption", text, parent_id="t", **extra)


@pytest.mark.parametrize("above", [True, False])
@pytest.mark.parametrize("repeated", [True, False])
def test_the_caption_of_a_table_goes_into_the_table(above: bool, repeated: bool) -> None:
    table = table_element(caption="Table 1. Samples") if repeated else table_element()
    pair = [caption(), table] if above else [table, caption()]

    result = run(request(elements(element("p"), *pair)))

    assert [block["id"] for block in blocks(result)] == ["p", "t"]
    assert blocks(result)[1]["table_ast"]["caption"] == "Table 1. Samples"
    assert result["omitted"] == [{"element_id": "c", "reason": "table_caption"}]
    assert "Table 1. Samples" in result["pages"][0]["text"]
    [section] = result["document"]["sections"]
    assert [block["type"] for block in section["blocks"]] == ["paragraph", "table"]


@pytest.mark.parametrize(
    "items",
    [
        [caption(), caption("d", "Source: the laboratory"), table_element()],
        [caption(), table_element(caption="Another caption")],
        [{**caption(), "parent_id": None}, table_element()],
        [{**caption(), "type": "paragraph"}, table_element()],
        [{**caption(), "parent_id": "p"}, element("p", "picture", "A cup."), table_element()],
    ],
    ids=["two-captions", "another-caption", "no-parent", "not-a-caption", "of-a-picture"],
)
def test_a_caption_that_does_not_name_one_table_stays_a_paragraph(
    items: list[dict[str, Any]],
) -> None:
    result = run(request(elements(*items)))

    shown = {block["id"]: block for block in blocks(result)}
    assert set(shown) == {item["id"] for item in items} and result["omitted"] == []
    assert shown["c"]["text"] == "Table 1. Samples"
    assert shown["t"]["table_ast"].get("caption") in (None, "Another caption")


def test_each_caption_goes_to_its_own_table_whatever_the_order() -> None:
    """The link decides, not the distance: here every caption is nearest to another table."""
    tables = [{**table_element(), "id": key} for key in ("a", "b", "c")]
    captions = [
        {**caption(f"of-{key}", f"Caption of {key}"), "parent_id": key} for key in ("c", "a", "b")
    ]
    mixed = [item for pair in zip(captions, tables, strict=True) for item in pair]

    result = run(request(elements(*mixed)))

    assert {block["id"]: block["table_ast"]["caption"] for block in blocks(result)} == {
        key: f"Caption of {key}" for key in ("a", "b", "c")
    }


@pytest.mark.parametrize("text", [None, "", "  "])
def test_a_caption_without_text_names_no_table(text: str | None) -> None:
    result = run(request(elements({**caption(), "text": text}, table_element())))

    assert [block["id"] for block in blocks(result)] == ["c", "t"] and result["omitted"] == []
    assert "caption" not in blocks(result)[1]["table_ast"]


def test_a_caption_on_another_page_stays_there() -> None:
    structure = elements(table_element(), caption(page_number=2))
    first = {**structure["pages"][0], "element_ids": ["t"]}
    second = {**first, "page_number": 2, "element_ids": ["c"]}

    result = run(request({**structure, "pages": [first, second]}))

    assert [block["id"] for block in blocks(result)] == ["t", "c"]


def test_a_caption_takes_its_converted_formulas_to_the_table() -> None:
    spans = [
        {"source": source, "latex": source, "mathml": "<math/>", "speech": "spoken"}
        for source in ("x^2", "y^2")
    ]
    named = caption(text="Table 1. $x^2$ and $y^2$", metadata={"inline_math": spans})

    result = run(request(elements(named, table_element())))

    [table] = blocks(result)
    assert [item["source"] for item in table["metadata"]["inline_math"]] == ["x^2", "y^2"]
    assert [item["missing"] for item in result["math"]["expressions"]] == [[], []]


# -- The closed metadata -------------------------------------------------------


class _Recording(dict[str, Any]):
    """Element metadata that remembers which keys were asked for by name."""

    read: set[str]

    def get(self, key: str, default: Any = None) -> Any:
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key: str) -> Any:
        self.read.add(key)
        return super().__getitem__(key)


def test_the_assembly_reads_no_key_outside_the_contract() -> None:
    """A rule that starts reading another key must add it to the contract."""
    texts = AssemblyTexts(**{k: v for k, v in TEXTS.items() if k != "no_text_in_document"})
    read: set[str] = set()
    for case in ORACLE:
        source = case["request"]["structure"]
        items = [ManifestElement.model_validate(item) for item in deepcopy(source["elements"])]
        for item in items:
            metadata = _Recording(item.metadata)
            metadata.read = read
            item.metadata = metadata
        pages = [canonical_prepare.PageDescriptor.model_validate(p) for p in source["pages"]]
        assemble_pages(pages, items, texts, lambda: None)
    assert "vision_description_complete" in read
    assert read <= set(canonical_prepare.ElementMetadata.model_fields)


def test_reduced_keys_are_read_and_never_returned() -> None:
    picture = element(
        "p",
        "picture",
        "A form.",
        metadata={"injected_picture": True, "media_inspection": {"artifact_nature": "photo"}},
    )
    slash = element("s", text="/", metadata={"negation_overlay": True})
    result = run(request(elements(picture, slash)))

    assert "media_inspection" not in json.dumps(result)
    assert result["omitted"] == [{"element_id": "s", "reason": "negation_overlay"}]


def test_received_metadata_comes_back_as_received() -> None:
    metadata = {
        "marker": None,
        "enumerated": False,
        "vision_failure_reason": None,
        "visual_text_ownership": {"role": "document_text", "owner_id": None},
        "callout_title": "#/texts/1",
    }
    [block] = blocks(run(request(elements(element("a", metadata=metadata)))))

    assert block["metadata"] == {
        **metadata,
        "callout_title": "/texts/1",
        "manifest_element_id": "a",
        "raw_label": "paragraph",
        "source_ref": None,
        "parent_id": None,
        "confidence": None,
    }


# -- Formulas ------------------------------------------------------------------


def test_an_inline_span_is_one_expression_for_the_document() -> None:
    body = request(
        elements(
            element("a", text="Let $x$ be real."),
            element("b", text="So $x$ again."),
            element("c", "formula", "x"),
        )
    )
    first = run(body)
    assert first["math"]["expressions"] == [
        {"display": False, "block_id": "a", "latex": "x", "missing": ["mathml", "speech"]},
        {"display": True, "block_id": "c", "latex": "x", "missing": ["mathml", "speech"]},
    ]

    spoken = [{"display": False, "latex": "x", "speech": "ex"}]
    result = run({**body, "conversions": spoken})
    assert [item["missing"] for item in result["math"]["expressions"]] == [
        ["mathml"],
        ["mathml", "speech"],
    ]
    found = result["document"]["sections"][0]["blocks"]
    entry = {"source": "x", "latex": "x", "speech": "ex"}
    assert [block["metadata"].get("inline_math") for block in found] == [[entry], [entry], None]


def test_a_conversion_never_replaces_what_the_element_carries() -> None:
    carried = {"mathml": "<math><mi>x</mi></math>", "verbalization": "Formula: x"}
    body = request(
        elements(element("f", "formula", "x", metadata=carried)),
        conversions=[{"display": True, "latex": "x", "mathml": "<math/>", "speech": "other"}],
    )
    result = run(body)
    [block] = result["document"]["sections"][0]["blocks"]
    assert (block["metadata"]["mathml"], block["alt_text"]) == tuple(carried.values())
    assert result["math"]["expressions"][0]["missing"] == []


def test_a_recorded_conversion_is_affected_only_when_its_latex_changes() -> None:
    body = request(
        elements(
            element("f", "formula", "h(12 + h)"),
            element("g", "formula", "a = 1"),
            element("t", text="With $h = 2$."),
        ),
        recorded_conversions=[
            {"element_id": "f", "kind": "mathml", "variables": []},
            {"element_id": "f", "kind": "speech", "variables": ["h"]},
            {"element_id": "g", "kind": "speech", "variables": []},
        ],
    )
    result = run(body)
    assert "h" in result["math"]["variables"]
    assert [item["affected"] for item in result["recorded_conversions"]] == [True, False, False]


# -- Other representations -----------------------------------------------------


def test_plain_text_is_read_with_its_broken_paragraphs_joined() -> None:
    structure = {"representation": "text", "text": "# Title\n\nA sentence that was\nbroken."}
    result = run(request(structure))

    assert result["pages"] is None
    [section] = result["document"]["sections"]
    assert section["title"] == result["document"]["title"] == "Title"
    assert [block["text"] for block in section["blocks"]] == ["A sentence that was broken."]


def test_a_document_without_text_gets_the_callers_sentence() -> None:
    result = run(request(elements(element("p", "unknown", metadata={"blank_page": True}))))

    assert result["minimal_section"] is True
    [section] = result["document"]["sections"]
    assert section["title"] == "Report"
    assert [block["text"] for block in section["blocks"]] == [TEXTS["no_text_in_document"]]


def test_the_callers_texts_are_the_only_ones_added() -> None:
    result = run(
        request(
            elements(
                element("a", "picture", None),
                element("b", "table", None),
                element("c", "formula", None),
            )
        )
    )
    assert result["pages"][0]["text"].splitlines() == [
        "Picture",
        "Table detected",
        "Formula detected.",
    ]


# -- Binding -------------------------------------------------------------------


def test_the_binding_covers_the_request_and_the_result() -> None:
    body = request(elements(element("a")))
    result = run(body)
    binding = result.pop("binding")

    assert result["source"] == body["source"]
    assert result["document"]["id"] == "d-1"
    assert result["document"]["source"] == {"name": "report.pdf"}
    assert not {"metadata", "technical_warnings", "audit"} & set(result["document"])
    assert binding["result_digest"] == digest(result)
    assert binding["input_digest"] == digest({k: v for k, v in body.items() if k != "contract"})
    assert run(body)["binding"] == binding


# -- Refusals ------------------------------------------------------------------


def _with(path: str, value: Any) -> dict[str, Any]:
    body = request(elements(element("f", "formula", "x")))
    target: Any = body
    *parents, last = [int(part) if part.isdigit() else part for part in path.split("/")]
    for part in parents:
        target = target[part]
    target[last] = value
    body["source"]["digest"] = digest(body["structure"])
    return body


METADATA = "structure/elements/0/metadata"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param(f"{METADATA}/region_crop", "/srv/a.png", id="unknown-metadata"),
        pytest.param(f"{METADATA}/src", "data:image/png;base64,AA==", id="image-bytes"),
        pytest.param(f"{METADATA}/vision_elements", "logo", id="metadata-type"),
        pytest.param("document/source_name", "/srv/report.pdf", id="source-path"),
        pytest.param("document/source_name", "C:\\report.pdf", id="windows-path"),
        pytest.param("texts/letterhead", "Logo.", id="template-without-its-field"),
        pytest.param("texts/letterhead", "{lines.__class__}", id="template-attribute"),
        pytest.param("conversions", [{"display": True, "latex": "x"}], id="empty-conversion"),
        pytest.param(
            "conversions",
            2 * [{"display": True, "latex": "x", "speech": "ex"}],
            id="repeated-conversion",
        ),
        pytest.param(
            "conversions",
            [
                {"display": True, "latex": "x", "mathml": "<math>1</math>"},
                {"display": False, "latex": "x", "mathml": "<math>2</math>"},
            ],
            id="two-mathml-for-one-latex",
        ),
        pytest.param(
            "recorded_conversions",
            [{"element_id": "g", "kind": "speech", "variables": []}],
            id="recorded-conversion-of-no-formula",
        ),
        pytest.param("structure/elements", 2 * [element("f")], id="repeated-element"),
        pytest.param("structure/representation", "html", id="unknown-representation"),
    ],
)
def test_what_the_contract_refuses(path: str, value: Any) -> None:
    with pytest.raises(InvalidInputError):
        execute(_with(path, value))


TREE = {"body": [{"cells": [{"text": "a", "metadata": {"column_index": 0}}, {"text": "b"}]}]}
OUTSIDE = [
    "/srv/private/report.pdf",
    "file:///srv/report.pdf",
    "C:\\report.pdf",
    "http://internal-host/texts/1",
    "data:image/png;base64,AA==",
    "#/texts/1/../../srv",
    "/texts/1\n/srv",
]


def _pages_with(change: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """The pages of a table document, sent back with ``change`` in its block."""
    table = element("t", "table", "a b", source_ref="#/tables/0", metadata={"table_ast": TREE})
    pages = run(request(elements(table)))["pages"]
    block = pages[0]["blocks"][0]
    assert block["metadata"]["source_ref"] == "/tables/0"
    block.update(change)
    block["metadata"].update(metadata)
    return request({"representation": "pages", "text": "", "pages": pages})


def _refused(body: dict[str, Any]) -> InvalidInputError:
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(body, REQUEST_SCHEMA)
    with pytest.raises(InvalidInputError) as caught:
        execute(body)
    assert caught.value.message == "invalid canonical-prepare request"
    return caught.value


@pytest.mark.parametrize("value", OUTSIDE)
def test_a_source_reference_points_only_inside_the_extraction(value: str) -> None:
    error = _refused(_with("structure/elements/0/source_ref", value))
    assert error.details == {"fields": ["structure.elements.0.source_ref"]}

    error = _refused(_pages_with({}, {"source_ref": value}))
    assert error.details == {"fields": ["structure.pages.0.blocks.0.metadata.source_ref"]}


@pytest.mark.parametrize(
    "value", ["#/texts/12", "/pictures/3", "#/body", "#/elements/4", "#/teleocr/0"]
)
def test_the_references_the_providers_write_are_accepted(value: str) -> None:
    result = run(request(elements(element("a", source_ref=value))))
    [block] = result["pages"][0]["blocks"]
    assert block["metadata"]["source_ref"] == value.removeprefix("#")


@pytest.mark.parametrize(
    ("tree", "where"),
    [
        ({**TREE, "region_crop": "/srv/private/crop.png"}, "region_crop"),
        ({**TREE, "metadata": {"vision_failure_detail": "x"}}, "metadata.vision_failure_detail"),
        ({"body": [{"cells": [{"text": "a"}], "src": "data:,"}]}, "body.0.src"),
        ({"body": [{"cells": [{"text": "a", "src": "data:,"}]}]}, "body.0.cells.0.src"),
        (
            {"body": [{"cells": [{"text": "a", "metadata": {"column_index": 0, "path": "/srv"}}]}]},
            "body.0.cells.0.metadata.path",
        ),
    ],
    ids=["table", "table-metadata", "row", "cell", "cell-metadata"],
)
def test_a_table_tree_is_closed_at_every_level(tree: dict[str, Any], where: str) -> None:
    error = _refused(_with(f"{METADATA}/table_ast", tree))
    assert f"structure.elements.0.metadata.table_ast.{where}" in error.details["fields"]

    error = _refused(_pages_with({"table_ast": tree}, {}))
    assert f"structure.pages.0.blocks.0.table_ast.{where}" in error.details["fields"]

    error = _refused(_pages_with({}, {"table_ast": tree}))
    assert f"structure.pages.0.blocks.0.metadata.table_ast.{where}" in error.details["fields"]


def test_a_paragraph_cannot_carry_paths_bytes_or_error_details() -> None:
    paragraph = element(
        "p",
        source_ref="/srv/private/report.pdf",
        metadata={
            "table_ast": {
                "region_crop": "/srv/private/crop.png",
                "src": "data:image/png;base64,AA==",
                "vision_failure_detail": "http://internal-host",
            },
            "vision_failure_reason": "timeout at http://internal-host",
        },
    )
    error = _refused(request(elements(paragraph)))

    metadata = "structure.elements.0.metadata"
    assert len(error.details["fields"]) == 5
    assert "structure.elements.0.source_ref" in error.details["fields"]
    assert f"{metadata}.vision_failure_reason" in error.details["fields"]
    shown = json.dumps(error.to_payload())
    assert not [text for text in ("private", "base64", "internal-host") if text in shown]


def test_an_error_names_the_unknown_key_and_hides_one_that_is_not_a_name() -> None:
    body = _with(METADATA, {"region_crop": "/srv/a.png", "/srv/private.png": 1, "k" * 65: 1})
    error = _refused(body)
    metadata = "structure.elements.0.metadata"
    assert error.details == {"fields": [f"{metadata}.region_crop", f"{metadata}.?"]}

    body = request(elements(element("a")))
    del body["structure"]["elements"][0]["text"]
    assert _refused(body).details == {"fields": ["structure.elements.0.text"]}


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        pytest.param(
            _with("conversions", [{"display": True, "latex": "y", "speech": "why"}]),
            "unused_conversion",
            id="conversion-of-no-expression",
        ),
        pytest.param(
            _with("conversions", [{"display": False, "latex": "x", "speech": "ex"}]),
            "unused_conversion",
            id="inline-conversion-of-a-displayed-formula",
        ),
        pytest.param(
            {
                **request(elements(element("a"))),
                "source": {
                    "document_id": "d",
                    "revision": "r",
                    "digest": "sha256:" + "0" * 64,
                },
            },
            "source_digest_mismatch",
            id="digest",
        ),
    ],
)
def test_what_the_composition_refuses(body: dict[str, Any], reason: str) -> None:
    with pytest.raises(InvalidInputError) as caught:
        execute(body)
    assert caught.value.details["reason"] == reason


def test_an_unknown_page_element_is_refused() -> None:
    structure = elements(element("a"))
    structure["pages"][0]["element_ids"].append("ghost")
    with pytest.raises(InvalidInputError):
        execute(request(structure))


def test_a_page_too_dense_to_compare_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(canonical_pages, "MAX_PAGE_COMPARISONS", 1)
    with pytest.raises(InvalidInputError) as caught:
        execute(request(elements(element("p", "picture"), element("a"))))
    assert caught.value.details["reason"] == "page_too_dense"


def test_a_lost_element_is_an_error_of_the_toolbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(canonical_pages, "merge_list_blocks", lambda blocks: blocks[:1])
    monkeypatch.setattr(canonical_pages._Assembly, "_merged", lambda self, blocks: blocks[:1])
    with pytest.raises(ProviderOutputInvalidError) as caught:
        execute(request(elements(element("a"), element("b"))))
    assert caught.value.details["reason"] == "element_not_covered"


def test_the_time_budget_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docstruct_envelope_provider, "MAX_EXECUTION_SECONDS", 0.0)
    with pytest.raises(ProviderTimeoutError):
        execute(request(elements(element("a"))))


# -- Publication ---------------------------------------------------------------


def test_the_published_schemas_are_current() -> None:
    script = ROOT / "scripts/export_canonical_prepare_schemas.py"
    subprocess.run([sys.executable, str(script), "--check"], check=True)


def test_every_list_limit_is_published_as_a_list_limit() -> None:
    """``maxLength`` on an array means nothing in JSON Schema."""

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            assert not (node.get("type") == "array" and "maxLength" in node), node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(REQUEST_SCHEMA)
    walk(RESULT_SCHEMA)
    for name in ("conversions", "recorded_conversions"):
        assert REQUEST_SCHEMA["properties"][name]["maxItems"] > 0


def test_rest_serves_the_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "prepare-test-key")
    app = create_app(CapabilityRegistry.from_directory(ROOT / "capabilities"), PROVIDERS)
    endpoint = f"/v1/capabilities/{CAPABILITY}:execute"
    headers = {"Authorization": "Bearer prepare-test-key"}
    body = request(elements(element("a")))
    files = {"file": ("request.json", json.dumps(body).encode(), "application/json")}
    with TestClient(app) as client:
        response = client.post(endpoint, files=files, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "docstruct-canonical"
        assert response.json()["document"] == run(body)
        bad = client.post(
            endpoint, headers=headers, files={"file": ("r.json", b"{}", "application/json")}
        )
        assert (bad.status_code, bad.json()["code"]) == (400, "invalid_input")
