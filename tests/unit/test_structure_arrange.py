"""``document.structure.arrange@1`` (A11yDevs/acessilia#804, task 12C-1)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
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
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import docstruct_envelope, slide_structure, structure_arrange
from acessilia_toolbox.operations.docstruct_envelope import digest
from acessilia_toolbox.providers import create_adapter, docstruct_envelope_provider

ROOT = Path(__file__).resolve().parents[2]
CAPABILITY = "document.structure.arrange"
PROVIDERS = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
ORACLE = json.loads(
    (ROOT / "tests/fixtures/structure_arrange/core_oracle.json").read_text(encoding="utf-8")
)
TEXTS = {
    "heading": "Slide {number} de {total}",
    "heading_with_title": "Slide {number} de {total}: {title}",
}


def schema(kind: str) -> dict[str, Any]:
    path = ROOT / f"schemas/structure-arrange-{kind}@1.json"
    return json.loads(path.read_text(encoding="utf-8"))


def execute(body: Any, **kwargs: Any) -> dict[str, Any]:
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    kwargs.setdefault("media_type", "application/json")
    adapter = create_adapter(PROVIDERS.resolve(CAPABILITY))
    return adapter.execute(CAPABILITY, data, filename="request.json", **kwargs).document


def run(body: dict[str, Any]) -> dict[str, Any]:
    """Execute one valid request, holding both sides to the published schemas."""
    jsonschema.validate(body, schema("request"))
    document = execute(body)
    jsonschema.validate(document, schema("result"))
    return document


def element(
    element_id: str | None,
    kind: str = "paragraph",
    page: int | None = 1,
    order: int = 1,
    box: tuple[float, float, float, float] | None = None,
    text: str | None = "Text",
    level: int = 0,
    **extra: Any,
) -> dict[str, Any]:
    provenance = []
    if box is not None:
        names = ("left", "top", "right", "bottom")
        bbox = {**dict(zip(names, box, strict=True)), "coord_origin": "TOPLEFT"}
        provenance = [{"page_number": page, "bbox": bbox}]
    return {
        "id": element_id,
        "type": kind,
        "raw_label": kind,
        "reading_order": order,
        "hierarchy_level": level,
        "text": text,
        "page_number": page,
        "provenance": provenance,
        **extra,
    }


def structure(*elements: dict[str, Any], pages: int = 1, width: float = 960) -> dict[str, Any]:
    return {
        "pages": [
            {
                "page_number": number,
                "width": width,
                "height": 540,
                "element_ids": [
                    e["id"] for e in elements if e["page_number"] == number and e["id"]
                ],
            }
            for number in range(1, pages + 1)
        ],
        "elements": list(elements),
    }


def request(source: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "contract": "structure-arrange@1",
        "structure": source,
        "page_routing": None,
        "refine_reading_order": False,
        "presentation": None,
        **changes,
    }


def presentation(**changes: Any) -> dict[str, Any]:
    return {
        "visual_coverage": 0.5,
        "fold_figure_labels": True,
        "file_stem": "aula",
        "texts": dict(TEXTS),
        **changes,
    }


def routing(secondary: dict[str, Any], *pages: int) -> dict[str, Any]:
    return {
        "secondary_provider": "mineru",
        "secondary": secondary,
        "page_evidence": [
            {"page_number": number, "stats": {"route": "mineru", "similarity": 0.5}}
            for number in pages
        ],
    }


def ids(result: dict[str, Any]) -> list[str]:
    return [item["id"] for item in result["document"]["elements"]]


# -- Parity with the core ------------------------------------------------------


@pytest.mark.parametrize("case", ORACLE["cases"], ids=lambda case: case["name"])
def test_the_result_is_the_one_the_core_computed(case: dict[str, Any]) -> None:
    result = run(case["request"])

    elements = [
        {key: value for key, value in item.items() if value is not None}
        for item in result["document"]["elements"]
    ]
    assert elements == case["expected"]["elements"]
    assert result["document"]["pages"] == case["expected"]["pages"]
    assert result["facts"]["heading_gaps"] == case["expected"]["heading_gaps"]


def test_the_calibrated_thresholds_belong_to_this_composition() -> None:
    """Changing one of these requires a new ``COMPOSITION``."""
    assert structure_arrange.COMPOSITION == "structure-arrange/1.0.0"
    assert (
        slide_structure._BACKGROUND_COVERAGE,
        slide_structure._MAX_TEXT_OUTSIDE,
        slide_structure._LABEL_MAX_WORDS,
        slide_structure._NEAR_MARGIN,
    ) == (0.95, 0.05, 3, 0.08)


# -- Steps ---------------------------------------------------------------------


def test_nothing_requested_keeps_the_order_and_the_membership() -> None:
    source = structure(
        element("b", order=2, box=(0, 0, 9, 9)), element("a", order=1, box=(0, 50, 9, 60))
    )

    result = run(request(source))

    assert ids(result) == ["b", "a"]
    assert result["document"]["pages"][0]["element_ids"] == ["b", "a"]
    assert result["facts"]["reading_order"] == ["a", "b"]
    assert result["counts"] == {
        "page_count": 1,
        "element_count": 2,
        "element_types": {"paragraph": 2},
    }
    assert result["page_routing"] is None


def test_a_missing_or_empty_id_becomes_usable() -> None:
    result = run(request(structure(element(None), element("", order=2), element("x", order=3))))

    assert ids(result) == ["element-p1-1", "element-p1-2", "x"]
    assert result["document"]["pages"][0]["element_ids"] == ids(result)


def test_an_equation_number_leaves_the_formula_and_keeps_the_latex_mark() -> None:
    source = structure(element("f", "formula", text="x=y\\tag{1}"))

    (formula,) = run(request(source))["document"]["elements"]

    assert formula["text"] == "x=y"
    assert formula["metadata"]["equation_number"] == "1"
    assert formula["metadata"]["latex_markup"] is True


def test_the_reading_order_is_refined_only_when_requested() -> None:
    source = structure(
        element("low", order=1, box=(10, 300, 900, 320)),
        element("high", order=2, box=(10, 10, 900, 30)),
    )

    result = run(request(source, refine_reading_order=True))

    assert ids(result) == result["facts"]["reading_order"] == ["high", "low"]
    assert [e["reading_order"] for e in result["document"]["elements"]] == [1, 2]
    assert result["document"]["pages"][0]["element_ids"] == ["high", "low"]
    assert ids(run(request(source))) == ["low", "high"]


def test_heading_gaps_describe_the_document_after_routing() -> None:
    primary = structure(
        element("t", "title", 1, 1, level=1), element("h", "heading", 2, 2, level=2), pages=2
    )
    secondary = structure(element("h", "heading", 2, 1, level=4), pages=2)

    assert run(request(primary))["facts"]["heading_gaps"] == []
    routed = run(request(primary, page_routing=routing(secondary, 2)))
    assert routed["facts"]["heading_gaps"] == [
        {"element_id": "mineru-h", "previous_level": 1, "current_level": 4}
    ]


def test_routing_reports_the_routed_the_missing_and_the_replaced() -> None:
    primary = structure(element("a", page=1), element("b", page=2, order=2), pages=3)
    secondary = structure(element("s", page=2, box=(0, 0, 100, 100)), pages=3, width=480)

    result = run(request(primary, page_routing=routing(secondary, 2, 3)))

    assert ids(result) == ["a", "mineru-s"]
    adopted = result["document"]["elements"][1]
    assert adopted["metadata"] == {"provider": "mineru"}
    # The secondary's page is half as wide, so its box is scaled to the primary's.
    assert adopted["provenance"][0]["bbox"]["right"] == 200
    report = result["page_routing"]
    assert (report["routed_pages"], report["missing_pages"]) == ([2], [3])
    assert report["replaced_primary_pages"] == [
        {"page_number": 2, "elements": [primary["elements"][1]]}
    ]
    assert [entry["stats"].get("applied") for entry in report["page_evidence"]] == ["mineru", None]


def test_a_presentation_uses_the_callers_texts_and_file_name() -> None:
    source = structure(
        element("p", page=1, box=(10, 10, 900, 60), text="A long sentence of the slide."),
        element("h", "heading", 2, 2, (10, 10, 900, 60), "Uses {braces} and %s", 1),
        element("q", page=2, order=3, box=(10, 90, 900, 150), text="Another long sentence here."),
        pages=2,
    )

    result = run(request(source, refine_reading_order=True, presentation=presentation()))

    headings = [
        (e["hierarchy_level"], e["text"])
        for e in result["document"]["elements"]
        if e["type"] in {"title", "heading"}
    ]
    assert headings == [
        (1, "aula"),
        (2, "Slide 1 de 2"),
        (2, "Slide 2 de 2: Uses {braces} and %s"),
    ]


def test_the_visual_coverage_is_the_callers() -> None:
    source = structure(element("pic", "picture", box=(0, 0, 960, 324), text=None))

    def roles(coverage: float) -> list[bool]:
        body = request(source, presentation=presentation(visual_coverage=coverage))
        return [
            bool(e["metadata"].get("slide_visual")) for e in run(body)["document"]["elements"]
        ]

    assert True in roles(0.5)
    assert True not in roles(0.7)


def test_no_logical_state_is_returned() -> None:
    result = run(request(structure(element("a"))))

    assert set(result) == {
        "contract", "binding", "document", "counts", "facts", "page_routing"
    }  # fmt: skip
    assert set(result["document"]) == {"pages", "elements"}


# -- Binding -------------------------------------------------------------------


def test_the_binding_identifies_the_request_as_received_and_the_document() -> None:
    body = request(structure(element("a")))
    content = {key: value for key, value in body.items() if key != "contract"}

    result = run(body)

    binding = result["binding"]
    assert binding["input_digest"] == digest(content)
    assert binding["document_digest"] == digest(result["document"])
    assert binding["versions"] == {
        "composition": structure_arrange.COMPOSITION,
        "provider": "1.0.0",
        "docstruct": docstruct_envelope.DOCSTRUCT_VERSION,
    }
    assert run(deepcopy(body)) == result
    other = run({**body, "refine_reading_order": True})["binding"]
    assert other["input_digest"] != binding["input_digest"]
    assert other["request_fingerprint"] != binding["request_fingerprint"]


# -- Refusals ------------------------------------------------------------------


def _set(path: tuple[Any, ...], value: Any) -> Callable[[dict[str, Any]], None]:
    def change(body: dict[str, Any]) -> None:
        node: Any = body
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = value

    return change


def _nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth):
        value = {"a": value}
    return value


FIRST = ("structure", "elements", 0)
HEADING = ("presentation", "texts", "heading")
WITH_TITLE = ("presentation", "texts", "heading_with_title")


@pytest.mark.parametrize(
    "change",
    [
        _set(("contract",), "structure-arrange@2"),
        _set(("obligations",), []),
        _set(("structure", "title"), "Deck"),
        _set((*FIRST, "id"), 7),
        _set((*FIRST, "type"), "slide"),
        _set((*FIRST, "page_number"), 0),
        _set((*FIRST, "page_number"), 9),
        _set((*FIRST, "parent_id"), "nobody"),
        _set((*FIRST, "metadata"), _nested(40)),
        _set((*FIRST, "metadata"), {"figure_labels": "x"}),
        _set(("structure", "pages", 0, "element_ids"), ["nobody"]),
        _set(("refine_reading_order",), 1),
        _set(("presentation", "visual_coverage"), 0),
        _set(("presentation", "visual_coverage"), 1.5),
        _set(("presentation", "file_stem"), ""),
        _set(("presentation", "file_stem"), " \t\n"),
        _set(HEADING, " "),
        _set(HEADING, "Slide"),
        _set(HEADING, "Slide of {total}"),
        _set(HEADING, "Slide {{number}}"),
        _set(HEADING, "{number} {title}"),
        _set(HEADING, "{number.real}"),
        _set(HEADING, "{number!r}"),
        _set(HEADING, "{number:>99999999}"),
        _set(HEADING, "{number} {number}"),
        _set(HEADING, "{"),
        _set(HEADING, "{}"),
        _set(WITH_TITLE, "Slide {number}"),
        _set(WITH_TITLE, "{title}"),
        _set(WITH_TITLE, "Slide of {total}: {title}"),
    ],
)
def test_an_invalid_request_is_refused(change: Callable[[dict[str, Any]], None]) -> None:
    body = request(structure(element("a"), element("b", order=2)), presentation=presentation())
    run(body)
    change(body)

    with pytest.raises(InvalidInputError) as refused:
        execute(body)
    assert refused.value.http_status == 400


def test_untitled_slides_get_a_titled_deck_and_distinct_headings() -> None:
    source = structure(*(element(f"t{page}", order=page, page=page) for page in (1, 2, 3)), pages=3)
    elements = run(request(source, presentation=presentation()))["document"]["elements"]

    headings = [(e["hierarchy_level"], e["text"]) for e in elements if e["type"] != "paragraph"]
    assert headings == [
        (1, "aula"),
        (2, "Slide 1 de 3"),
        (2, "Slide 2 de 3"),
        (2, "Slide 3 de 3"),
    ]


@pytest.mark.parametrize(
    "data",
    [b"{", b"[]", b'{"contract":1,"contract":1}', b'{"a":NaN}', b'{"a":1e999}', b"\xff"],
)
def test_malformed_json_is_refused(data: bytes) -> None:
    with pytest.raises(InvalidInputError):
        execute(data)


def test_media_type_and_parameters_are_refused() -> None:
    body = request(structure(element("a")))
    with pytest.raises(UnsupportedMediaTypeError):
        execute(body, media_type="text/plain")
    with pytest.raises(InvalidInputError):
        execute(body, parameters={"refine": True})


def test_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    body = request(structure(element("a"), element("b", order=2)), presentation=presentation())
    monkeypatch.setattr(structure_arrange, "MAX_SLIDE_ELEMENTS", 1)
    with pytest.raises(InvalidInputError) as refused:
        execute(body)
    assert refused.value.details["reason"] == "slide_too_large"
    # The limit is about slides: a document is not affected.
    run(request(body["structure"]))

    many = request(structure())
    many["structure"]["elements"] = [element("a")] * (structure_arrange.MAX_ELEMENTS + 1)
    with pytest.raises(InvalidInputError):
        execute(many)

    monkeypatch.setattr(structure_arrange, "MAX_REQUEST_BYTES", 8)
    with pytest.raises(UploadTooLargeError):
        execute(body)


def test_elements_without_a_page_do_not_count_towards_a_slide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loose = [element(f"loose-{i}", page=None, order=i + 2) for i in range(3)]
    body = request(structure(element("a"), *loose), presentation=presentation())
    monkeypatch.setattr(structure_arrange, "MAX_SLIDE_ELEMENTS", 1)

    assert ids(run(body))[-3:] == ["loose-0", "loose-1", "loose-2"]


def test_an_inserted_id_the_document_already_uses_is_refused() -> None:
    source = structure(element("element-slide-deck-title"))

    with pytest.raises(InvalidInputError) as refused:
        execute(request(source, presentation=presentation()))
    assert refused.value.details["reason"] == "reserved_element_id"


def test_a_reference_to_a_removed_parent_is_cleared() -> None:
    """Docling files the text inside a picture under it; a visual slide replaces both.

    The declared difference from the core, which kept the dangling reference and
    refused the same manifest when it was reloaded from a checkpoint.
    """
    source = structure(
        element("pic", "picture", box=(0, 0, 900, 500), text=None),
        element("h", "heading", 1, 2, (10, 10, 300, 60), "Title on it", 1, parent_id="pic"),
        element("p", page=1, order=3, box=(10, 90, 300, 120), text="Inside", parent_id="pic"),
    )

    result = run(request(source, presentation=presentation()))

    deck, heading, visual = result["document"]["elements"]
    assert (deck["id"], heading["id"]) == ("element-slide-deck-title", "h")
    assert heading["parent_id"] is None
    assert visual["metadata"]["replaced_element_ids"] == ["pic", "p"]


def test_an_inconsistent_result_is_never_published(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(pages: Any, elements: Any) -> Any:
        elements[0].parent_id = "nobody"
        return elements

    monkeypatch.setattr(structure_arrange, "split_across_slides", broken)
    monkeypatch.setattr(structure_arrange, "structure_as_slides", lambda p, e, *a, **k: e)
    with pytest.raises(ProviderOutputInvalidError):
        execute(request(structure(element("a")), presentation=presentation()))


def test_the_time_budget_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docstruct_envelope_provider, "MAX_EXECUTION_SECONDS", -1.0)
    with pytest.raises(ProviderTimeoutError):
        execute(request(structure(element("f", "formula", text="x"))))


def test_another_docstruct_release_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docstruct_envelope, "DOCSTRUCT_VERSION", "9.9.9")
    with pytest.raises(ProviderUnavailableError):
        execute(request(structure(element("a"))))


# -- Publication ---------------------------------------------------------------


def test_the_published_schemas_are_current() -> None:
    script = ROOT / "scripts/export_structure_arrange_schemas.py"
    subprocess.run([sys.executable, str(script), "--check"], check=True)


def test_rest_serves_the_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "arrange-test-key")
    app = create_app(CapabilityRegistry.from_directory(ROOT / "capabilities"), PROVIDERS)
    endpoint = f"/v1/capabilities/{CAPABILITY}:execute"
    headers = {"Authorization": "Bearer arrange-test-key"}
    body = request(structure(element("a")))
    files = {"file": ("request.json", json.dumps(body).encode(), "application/json")}
    with TestClient(app) as client:
        assert client.post(endpoint, files=files).status_code == 401
        response = client.post(endpoint, files=files, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["provider"] == "docstruct-arrange"
        assert response.json()["document"] == run(body)
        bad = client.post(
            endpoint, headers=headers, files={"file": ("r.json", b"{}", "application/json")}
        )
        assert (bad.status_code, bad.json()["code"]) == (400, "invalid_input")
