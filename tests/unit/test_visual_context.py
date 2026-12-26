"""``analyze_ownership`` and the dedup envelope of ``document.visual.context@1`` (#1135)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from docstruct.visual_text import analyze_visual_text_ownership, collect_picture_context
from tests.fixtures.docstruct_envelope import (
    ROOT,
    VISUAL,
    dedup_request,
    element,
    execute_bytes,
    ownership_request,
    payload,
    run,
)

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.operations import visual_context
from acessilia_toolbox.operations.visual_context import MAX_COLLAPSE_INPUT_CHARS, MAX_DESCRIPTION

FRAGMENTS = json.loads(
    (ROOT / "tests/fixtures/visual_context/deduplicate_description_oracle.json").read_text(
        encoding="utf-8"
    )
)["cases"][-1]["request"]["scene_text"]


def roles(result: dict[str, Any]) -> dict[str, tuple[str, str | None, str]]:
    return {
        item["element_id"]: (item["role"], item["owner_picture_id"], item["reason"])
        for item in result["ownership"]
    }


def context(result: dict[str, Any], picture_id: str) -> dict[str, Any]:
    return next(c for c in result["picture_contexts"] if c["picture_id"] == picture_id)


def direct_docstruct(request: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
    """The same elements, fed to docstruct as the Core manifest would hold them."""
    sizes = {p["page_number"]: (p["width"], p["height"]) for p in request["pages"]}
    elements, boxes = [], {}
    for item in request["elements"]:
        marks = item["metadata_flags"]
        metadata: dict[str, Any] = {}
        if marks["injected_picture"]:
            metadata["injected_picture"] = True
        if marks["has_slide_role"]:
            metadata["slide_role"] = "title"
        if marks["enumerated"]:
            metadata["enumerated"] = True
        if marks["furniture"]:
            metadata["content_layer"] = "furniture"
        nature = marks["artifact_nature"]
        media = request["media_facts"]
        if nature is None and item["type"] == "picture" and media["document_artifact"]:
            nature = media["artifact_nature"]
        if nature:
            metadata["artifact_nature"] = nature
        if marks["inspection_artifact_nature"]:
            metadata["media_inspection"] = {
                "artifact_nature": marks["inspection_artifact_nature"]
            }
        elements.append(
            SimpleNamespace(**{k: item[k] for k in ("id", "type", "raw_label", "text")},
                            page_number=item["page_number"], metadata=metadata)
        )
        box = item["bbox"]
        if box:
            width, height = sizes[box["page_number"]]
            top, bottom = box["top"], box["bottom"]
            if box["coord_origin"] == "BOTTOMLEFT":
                top, bottom = height - top, height - bottom
            boxes[item["id"]] = (
                box["left"] / width, top / height, box["right"] / width, bottom / height
            )
    owners = analyze_visual_text_ownership(
        elements, page_boxes=boxes, standalone_image=request["media_facts"]["scene_artifact"]
    )
    return owners, [
        collect_picture_context(e.id, elements, owners) for e in elements if e.type == "picture"
    ]


def assert_parity(request: dict[str, Any]) -> dict[str, Any]:
    result = run(request)
    owners, contexts = direct_docstruct(request)

    assert [o["element_id"] for o in result["ownership"]] == [
        e["id"] for e in request["elements"] if e["type"] != "picture"
    ]
    for item in result["ownership"]:
        decision = owners[item["element_id"]]
        assert (item["role"], item["owner_picture_id"], item["confidence"], item["reason"]) == (
            decision.role, decision.owner_id, decision.confidence, decision.reason
        )
    assert result["picture_contexts"] == [
        {
            "picture_id": c.picture_id,
            "scene_text": list(c.scene_text),
            "surrounding_text": list(c.surrounding_text),
        }
        for c in contexts
    ]
    return result


def standalone_photo() -> dict[str, Any]:
    return ownership_request(
        [element("pic", "picture", box=(0, 0, 100, 200), injected_picture=True)]
        + [element(f"f{i}", text=text) for i, text in enumerate(FRAGMENTS)],
        scene_artifact=True,
        artifact_nature="photo",
    )


def test_standalone_photo_owns_the_398_fragments_in_order():
    result = assert_parity(standalone_photo())

    owned = context(result, "pic")["scene_text"]
    assert {item["role"] for item in result["ownership"]} == {"scene_text"}
    assert {item["owner_picture_id"] for item in result["ownership"]} == {"pic"}
    # Repetitions are preserved in the context; the residue is what deduplicates them.
    assert owned == FRAGMENTS
    assert owned.count("SAMBA") == 2


def test_scanned_page_keeps_its_text_as_document_text():
    request = ownership_request(
        [
            element("pic", "picture", box=(0, 0, 100, 200), injected_picture=True),
            element("label", text="NOME", box=(10, 10, 40, 20)),
        ],
        document_artifact=True,
        artifact_nature="scanned_page",
    )

    result = assert_parity(request)
    assert roles(result) == {"label": ("document_text", None, "independent_content")}
    assert context(result, "pic")["scene_text"] == []

    photo = {**request, "media_facts": {**request["media_facts"], "document_artifact": False}}
    assert roles(run(photo))["label"][0] == "scene_text"


def test_a_picture_keeps_its_own_nature_over_the_document_nature():
    request = ownership_request(
        [
            element("pic", "picture", box=(0, 0, 100, 200), artifact_nature="photo",
                    injected_picture=True),
            element("label", text="NOME", box=(10, 10, 40, 20)),
        ],
        document_artifact=True,
        artifact_nature="scanned_page",
    )

    assert roles(assert_parity(request))["label"][0] == "scene_text"


def test_inspection_nature_marks_the_injected_picture_as_a_document_page():
    request = ownership_request(
        [
            element("pic", "picture", box=(0, 0, 100, 200), injected_picture=True,
                    inspection_artifact_nature="paginated_document"),
            element("label", text="NOME", box=(10, 10, 40, 20)),
        ]
    )

    assert roles(assert_parity(request))["label"][0] == "document_text"


def contained_elements(origin: str = "TOPLEFT") -> list[dict[str, Any]]:
    def box(left: float, top: float, right: float, bottom: float) -> tuple[float, ...]:
        if origin == "BOTTOMLEFT":
            return (left, 200 - top, right, 200 - bottom)
        return (left, top, right, bottom)

    return [
        element("pic", "picture", box=box(0, 0, 100, 100), origin=origin),
        element("sign", text="ZECA", box=box(10, 10, 30, 20), origin=origin),
        element("odd", text="uma placa", box=box(10, 30, 60, 40), origin=origin),
        element("prose", text="Este parágrafo explica o método usado aqui.",
                box=box(10, 50, 90, 60), origin=origin),
        element("outside", text="ZECA", box=box(10, 150, 30, 160), origin=origin),
        element("cap", "caption", text="Figura 1: mural", box=box(0, 101, 100, 110),
                origin=origin),
        element("slide", text="ZECA", box=box(10, 10, 30, 20), origin=origin,
                has_slide_role=True),
        element("item", "list_item", text="ZECA", box=box(10, 10, 30, 20), origin=origin,
                enumerated=True),
        element("bullet", "list_item", text="ZECA", box=box(10, 10, 30, 20), origin=origin),
    ]


@pytest.mark.parametrize("origin", ["TOPLEFT", "BOTTOMLEFT"])
def test_contained_text_caption_slide_role_and_enumeration(origin: str) -> None:
    result = assert_parity(ownership_request(contained_elements(origin)))

    assert roles(result) == {
        "sign": ("scene_text", "pic", "contained_scene_fragment"),
        "odd": ("uncertain", "pic", "ambiguous_contained_text"),
        "prose": ("document_text", None, "independent_content"),
        "outside": ("document_text", None, "independent_content"),
        "cap": ("caption", "pic", "caption_element"),
        "slide": ("document_text", None, "slide_structure"),
        "item": ("document_text", None, "independent_content"),
        "bullet": ("scene_text", "pic", "contained_scene_fragment"),
    }
    assert [o["confidence"] for o in result["ownership"] if o["element_id"] == "odd"] == [0.5]


@pytest.mark.parametrize(
    "pages",
    [[], [{"page_number": 1, "width": None, "height": 200}],
     [{"page_number": 1, "width": 100, "height": 0}],
     [{"page_number": 2, "width": 100, "height": 200}]],
    ids=["no-page", "null-width", "zero-height", "other-page"],
)
def test_an_unusable_page_size_leaves_no_box(pages: list[dict[str, Any]]) -> None:
    result = run(ownership_request(contained_elements(), pages=pages))

    assert roles(result)["sign"] == ("document_text", None, "independent_content")


def test_header_and_furniture_enter_the_surrounding_context_first():
    request = ownership_request(
        [
            element("near", text="Texto próximo da figura, em prosa.", box=(0, 150, 90, 160)),
            element("pic", "picture", box=(0, 20, 100, 120)),
            element("furn", text="Rodapé institucional da página inteira.", furniture=True),
            element("head", "page_header", text="Universidade de Exemplo"),
        ]
    )

    result = assert_parity(request)
    assert context(result, "pic")["surrounding_text"] == [
        "Rodapé institucional da página inteira.",
        "Universidade de Exemplo",
        "Texto próximo da figura, em prosa.",
    ]


def two_pages() -> dict[str, Any]:
    return ownership_request(
        [
            element("p2pic", "picture", page=2, box=(0, 0, 100, 200)),
            element("p1pic", "picture", page=1, box=(0, 0, 100, 200)),
            element("p1a", text="ZECA", page=1, box=(10, 10, 30, 20)),
            element("p2a", text="LUCI", page=2, box=(10, 10, 30, 20)),
            element("none", text="DONA", page=None),
            element("p2b", text="Contexto da segunda página.", page=2),
        ],
        pages=[
            {"page_number": 1, "width": 100, "height": 200},
            {"page_number": 2, "width": 100, "height": 200},
        ],
    )


def test_two_pages_with_interleaved_ids_follow_the_request_order():
    result = assert_parity(two_pages())

    assert [o["element_id"] for o in result["ownership"]] == ["p1a", "p2a", "none", "p2b"]
    assert [c["picture_id"] for c in result["picture_contexts"]] == ["p2pic", "p1pic"]
    assert context(result, "p1pic")["scene_text"] == ["ZECA"]
    assert context(result, "p2pic")["scene_text"] == ["LUCI"]


def test_permuting_elements_changes_the_neighbourhood_and_nothing_else_varies():
    near = element("near", text="Primeiro parágrafo vizinho da figura.")
    filler = [element(f"x{i}", text=f"Parágrafo de preenchimento número {i}.") for i in range(6)]
    picture = element("pic", "picture")

    before = run(ownership_request([near, picture, *filler]))
    after = run(ownership_request([picture, *filler, near]))

    assert near["text"] in context(before, "pic")["surrounding_text"]
    assert near["text"] not in context(after, "pic")["surrounding_text"]

    data = payload(two_pages())
    first = execute_bytes(VISUAL, data).document
    second = execute_bytes(VISUAL, data).document
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_empty_document_yields_empty_arrays():
    result = run(ownership_request([], pages=[]))

    assert result["ownership"] == []
    assert result["picture_contexts"] == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["elements"].append(r["elements"][0]),
        lambda r: r["pages"].append(r["pages"][0]),
        lambda r: r["elements"][0].update(type="figure"),
        lambda r: r["elements"][1]["bbox"].update(coord_origin="CENTER"),
        lambda r: r["elements"][0].update(page_number=0),
        lambda r: r["elements"][0].update(page_number=1.0),
        lambda r: r["elements"][0].update(id=""),
        lambda r: r["elements"][0].update(id="x" * 257),
        lambda r: r["pages"][0].update(width=-1),
        lambda r: r["media_facts"].update(artifact_nature="n" * 65),
    ],
    ids=["duplicate-id", "duplicate-page", "unknown-type", "unknown-origin", "page-zero",
         "float-page", "empty-id", "long-id", "negative-width", "long-nature"],
)
def test_invalid_ownership_requests_are_rejected(mutate: Any) -> None:
    request = ownership_request(
        [element("a", text="x"), element("pic", "picture", box=(0, 0, 1, 1))]
    )
    mutate(request)

    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(request))


@pytest.mark.parametrize(
    ("field", "limit", "item_length"),
    [("scene_text", 5_000, 10_000), ("surrounding_text", 64, 10_000),
     ("mentioned_elements", 1_000, 10_000)],
)
def test_dedup_text_limits(field: str, limit: int, item_length: int) -> None:
    run(dedup_request(**{field: ["a"] * limit}))
    run(dedup_request(**{field: ["a" * item_length]}))
    for value in (["a"] * (limit + 1), ["a" * (item_length + 1)]):
        with pytest.raises(InvalidInputError):
            execute_bytes(VISUAL, payload(dedup_request(**{field: value})))


def test_description_limit():
    run(dedup_request("a" * 100_000))
    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(dedup_request("a" * 100_001)))


def test_without_a_description_the_logo_answer_means_not_discarded():
    result = run(dedup_request("", described=False))

    assert result["text"] == ""
    assert result["is_confirmed_logo"] is True
    assert result["deduplicated"] is False
    assert result["repetition_collapsed"] is False


def test_whitespace_only_rejoining_is_not_reported_as_deduplication():
    result = run(
        dedup_request(
            "Um mural colorido.\n\nHá pessoas ao redor.",
            surrounding_text=["Contexto sem relação"],
        )
    )

    assert result["text"] == "Um mural colorido. Há pessoas ao redor."
    assert result["deduplicated"] is False


def collapse_request(description: int, scene: int, surrounding: int, **overrides: Any):
    """A dedup request with that many characters in each of the three inputs."""

    def entries(total: int) -> list[str]:
        return ["x" * min(10_000, total - start) for start in range(0, total, 10_000)]

    return dedup_request(
        "d" * description,
        scene_text=entries(scene),
        surrounding_text=entries(surrounding),
        **{"collapse_repetition": True, **overrides},
    )


@pytest.mark.parametrize(
    "sizes",
    [(6_000, 1, 0), (6_000, 0, 1), (1, 6_000, 0), (1, 0, 6_000), (2_000, 2_000, 2_001)],
    ids=["plus-scene", "plus-surrounding", "scene", "surrounding", "all-three"],
)
def test_oversized_collapse_input_is_refused_before_any_work(
    monkeypatch: pytest.MonkeyPatch, sizes: tuple[int, int, int]
) -> None:
    def called(*args: object, **kwargs: object) -> None:
        raise AssertionError("work started on an input over the collapse limit")

    for name in (
        "collapse",
        "token_norm",
        "deduplicate_picture_description",
        "is_confirmed_logo_description",
        "scene_text_residue",
    ):
        monkeypatch.setattr(visual_context, name, called)

    with pytest.raises(InvalidInputError) as raised:
        execute_bytes(VISUAL, payload(collapse_request(*sizes)))

    assert raised.value.details == {
        "reason": "limit_exceeded",
        "max_collapse_input_chars": MAX_COLLAPSE_INPUT_CHARS,
    }


@pytest.mark.parametrize(
    "sizes",
    [(1, 5_999, 0), (1, 0, 5_999), (2_000, 2_000, 2_000)],
    ids=["scene", "surrounding", "all-three"],
)
def test_collapse_runs_on_exactly_the_input_limit(
    monkeypatch: pytest.MonkeyPatch, sizes: tuple[int, int, int]
) -> None:
    calls = []
    real = visual_context.collapse
    monkeypatch.setattr(
        visual_context, "collapse", lambda *args: calls.append(args) or real(*args)
    )

    assert (MAX_COLLAPSE_INPUT_CHARS, sum(sizes)) == (6_000, 6_000)
    assert run(collapse_request(*sizes))["repetition_collapsed"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("copies", [4, 5, 6, 8])
@pytest.mark.parametrize("size", [1, 2, 12])
def test_a_long_description_without_sources_is_collapsed_whole(copies: int, size: int) -> None:
    """A repetition past the bound with sources is seen as one run, wherever it falls."""
    before = " ".join(f"word{index}" for index in range(2_000))[: MAX_COLLAPSE_INPUT_CHARS - 20]
    loop = " ".join(f"loop{index}" for index in range(size))
    after = "tail\n\nwith  its\tspacing"
    text = "\n\n".join([before, " ".join([loop] * copies), after])
    assert len(text) > MAX_COLLAPSE_INPUT_CHARS

    result = run(dedup_request(text, collapse_repetition=True))

    kept = loop if copies >= visual_context.COLLAPSE_REPS else " ".join([loop] * copies)
    assert result["repetition_collapsed"] is (copies >= visual_context.COLLAPSE_REPS)
    # The first copy is the one kept, with the white space that followed it.
    separator = " " if copies >= visual_context.COLLAPSE_REPS else "\n\n"
    assert result["text"] == f"{before}\n\n{kept}{separator}{after}"


def test_empty_source_entries_do_not_bound_the_description() -> None:
    body = dedup_request(
        "d" * MAX_DESCRIPTION,
        scene_text=[""],
        surrounding_text=[""],
        collapse_repetition=True,
    )

    assert run(body)["text"] == "d" * MAX_DESCRIPTION


def test_a_white_space_source_bounds_the_description() -> None:
    body = dedup_request(
        "d" * MAX_COLLAPSE_INPUT_CHARS, scene_text=[" "], collapse_repetition=True
    )
    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(body))


def test_a_description_over_its_own_bound_is_refused_without_sources() -> None:
    body = dedup_request("d" * (MAX_DESCRIPTION + 1), scene_text=[], collapse_repetition=True)
    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(body))


def test_the_collapse_limit_does_not_apply_without_collapsing():
    body = collapse_request(2_000, 2_000, 2_001, collapse_repetition=False)

    assert run(body)["repetition_collapsed"] is False


def formula_reading(latex: str, text_layer: str | None = None) -> dict[str, Any]:
    result = run(
        {
            "contract": "visual-context@1",
            "operation": "check_formula_reading",
            "latex": latex,
            "text_layer": text_layer,
        }
    )
    return {key: result[key] for key in ("latex", "equation_number", "text_layer_agreement")}


@pytest.mark.parametrize(
    "latex, expression, number",
    [
        (r"$$x = y \tag{2.1}$$", "x = y", "2.1"),
        (r"\[\frac{a}{b} \qquad (3)\]", r"\frac{a}{b}", "3"),
        ("x = y (4)", "x = y", "4"),
        ("f(1)", "f(1)", None),
        (r"\sin(2)", r"\sin(2)", None),
        ("", "", None),
    ],
)
def test_the_equation_number_of_a_reading_is_apart(latex, expression, number):
    assert formula_reading(latex) == {
        "latex": expression, "equation_number": number, "text_layer_agreement": None
    }


def test_the_agreement_leaves_the_number_of_the_reading_out():
    assert formula_reading(r"x = y \tag{12345}", "x = y")["text_layer_agreement"] == 1.0
    assert formula_reading("a = b", "x + y")["text_layer_agreement"] == 0.0
    assert formula_reading("x = y", "  ")["text_layer_agreement"] is None
    assert formula_reading("", "x = y")["text_layer_agreement"] is None
    assert formula_reading(r"\quad", "\u200b")["text_layer_agreement"] is None


@pytest.mark.parametrize(
    "latex, text_layer, score",
    [
        (r"x=y \tag{2.12}", "x=y", 1.0),
        (r"x=y \tag{2.12}", "x=y (2.12)", 6 / 9),
        (r"x=y \tag{1}", "x=y (2)", 6 / 7),
        ("f(1)", "f(1)", 1.0),
        ("x = f(1)", "x = f(1)", 1.0),
    ],
)
def test_a_number_in_the_text_layer_still_counts(latex, text_layer, score):
    """The score the Core and math.recognize@2 always had, kept by the migration."""
    assert formula_reading(latex, text_layer)["text_layer_agreement"] == pytest.approx(score)


@pytest.mark.parametrize("hint", ["a b = c", "a b = c (7)"])
def test_the_reading_is_checked_as_math_recognize_checks_its_own(hint):
    from acessilia_toolbox.operations.math_recognize import (
        build_math_recognition_document,
        parse_math_recognize_v2_request,
    )

    latex = r"\frac{a}{b} = c \tag{7}"
    document = build_math_recognition_document(
        {"latex": latex, "confidence": 0.9},
        parse_math_recognize_v2_request(
            media_type="image/png", parameters={"text_layer_hint": hint}
        ),
        provider="pp-formulanet",
        provider_version="1.0",
    )
    [candidate] = document["candidates"]

    assert formula_reading(latex, hint) == {
        "latex": candidate["latex"],
        "equation_number": document["equation_number"]["label"],
        "text_layer_agreement": candidate["text_layer_agreement"],
    }


@pytest.mark.parametrize("change", [{"latex": None}, {"latex": "x" * 100_001}, {"scene_text": []}])
def test_an_invalid_formula_reading_is_refused(change):
    body = {
        "contract": "visual-context@1", "operation": "check_formula_reading",
        "latex": "x", "text_layer": None, **change,
    }
    with pytest.raises(InvalidInputError):
        execute_bytes(VISUAL, payload(body))
