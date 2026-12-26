"""Version-1 DTOs and the three operations of ``document.visual.context@1``.

C-10 phase 1 (A11yDevs/acessilia#1135) composes existing pure docstruct
functions; it decides nothing the caller owns:

- ``analyze_ownership``: :func:`docstruct.visual_text.analyze_visual_text_ownership`
  and :func:`docstruct.visual_text.collect_picture_context` over the received
  elements. Every decision is local to a page. The raw docstruct context is
  returned; clearing it for slide or injected pictures stays a Core policy.
- ``deduplicate_description``: a fixed pipeline, in this order --
  optional repetition collapse (:func:`docstruct.fusion.repetition.collapse`),
  redundant-sentence removal, logo confirmation and scene-text residue.
  ``repetition_collapsed`` is true exactly when the collapse stage was requested
  *and* cut at least one token; it is never derived from the request alone.
- ``check_formula_reading``: a vision model's LaTeX for a formula, with its
  delimiters stripped and its equation number apart
  (:func:`docstruct.text.equations.split_equation_number`), and how well it agrees
  with the text layer (:func:`docstruct.text.latex.latex_text_agreement`). It is what
  ``math.recognize@2`` does for its own reading.

See ``docs/visual-context.md``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from docstruct.fusion.repetition import collapse, token_norm
from docstruct.geometry.boxes import OrientedBox
from docstruct.text.equations import split_equation_number
from docstruct.text.latex import bare_latex, latex_text_agreement
from docstruct.visual_text import (
    analyze_visual_text_ownership,
    collect_picture_context,
    deduplicate_picture_description,
    is_confirmed_logo_description,
    scene_text_residue,
)
from pydantic import AfterValidator, Field, TypeAdapter, model_validator

from acessilia_toolbox.core.errors import InvalidInputError
from acessilia_toolbox.operations.docstruct_envelope import (
    Digest,
    EnvelopeDTO,
    Id,
    PageNumber,
    array,
    binding_values,
)

COMPOSITION = "visual-context/1.0.0"
CONTRACT: Literal["visual-context@1"] = "visual-context@1"

MAX_PAGES = 2_000
MAX_ELEMENTS = 20_000
MAX_SCENE_TEXTS = 5_000
MAX_SURROUNDING_TEXTS = 64
MAX_MENTIONED_ELEMENTS = 1_000
MAX_SHORT_TEXT = 10_000
MAX_DESCRIPTION = 100_000
MAX_FORMULA_CHARS = 100_000
MAX_ELEMENT_TEXT = 1_000_000
MAX_CONTEXT_ITEMS = 6
MAX_CONTEXT_ITEM_CHARS = 160

#: The collapse thresholds are part of the public definition of
#: ``repetition_collapsed``; changing them changes ``composition``.
COLLAPSE_REPS = 5
COLLAPSE_MAX_N = 12
#: Characters of ``description`` plus every ``scene_text`` and
#: ``surrounding_text`` entry accepted when ``collapse_repetition`` is true and
#: a source entry is not empty (white space counts). Only the scan of the sources is
#: expensive: a description alone is bounded by ``MAX_DESCRIPTION``.
#: docstruct's collapse cannot be interrupted, so its input is bounded instead,
#: at the largest size whose measured cost keeps the slowest input inside the
#: 30 s budget (see ``docs/visual-context.md``, Latency).
MAX_COLLAPSE_INPUT_CHARS = 6_000

ElementType = Literal[
    "title",
    "heading",
    "paragraph",
    "list_item",
    "table",
    "picture",
    "formula",
    "code",
    "caption",
    "footnote",
    "page_header",
    "page_footer",
    "checkbox",
    "key_value",
    "form",
    "group",
    "unknown",
]
Role = Literal[
    "document_text", "scene_text", "figure_label", "caption", "decorative", "uncertain"
]
Reason = Literal[
    "slide_structure",
    "caption_element",
    "standalone_scene_ocr",
    "contained_scene_fragment",
    "ambiguous_contained_text",
    "independent_content",
]

Nature = Annotated[str, Field(max_length=64)] | None
ShortText = Annotated[str, Field(max_length=MAX_SHORT_TEXT)]


def _closed_confidence(value: float) -> float:
    if value not in (0.5, 1.0):
        raise ValueError("confidence must be 0.5 or 1.0")
    return value


Confidence = Annotated[
    float, AfterValidator(_closed_confidence), Field(json_schema_extra={"enum": [0.5, 1.0]})
]


# -- Requests -----------------------------------------------------------------


class MediaFacts(EnvelopeDTO):
    document_artifact: bool
    scene_artifact: bool
    artifact_nature: Nature


class Page(EnvelopeDTO):
    page_number: PageNumber
    width: Annotated[float, Field(ge=0)] | None
    height: Annotated[float, Field(ge=0)] | None


class BoundingBox(EnvelopeDTO):
    page_number: PageNumber
    left: float
    top: float
    right: float
    bottom: float
    coord_origin: Literal["TOPLEFT", "BOTTOMLEFT", "UNKNOWN"]


class MetadataFlags(EnvelopeDTO):
    injected_picture: bool
    has_slide_role: bool
    enumerated: bool
    furniture: bool
    artifact_nature: Nature
    inspection_artifact_nature: Nature


class Element(EnvelopeDTO):
    id: Id
    type: ElementType
    raw_label: Annotated[str, Field(max_length=256)]
    text: Annotated[str, Field(max_length=MAX_ELEMENT_TEXT)] | None
    page_number: PageNumber | None
    bbox: BoundingBox | None
    metadata_flags: MetadataFlags


class AnalyzeOwnershipRequest(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["analyze_ownership"]
    media_facts: MediaFacts
    pages: Annotated[tuple[Page, ...], Field(max_length=MAX_PAGES), array(MAX_PAGES)]
    elements: Annotated[tuple[Element, ...], Field(max_length=MAX_ELEMENTS), array(MAX_ELEMENTS)]

    @model_validator(mode="after")
    def unique_identities(self) -> AnalyzeOwnershipRequest:
        if len({page.page_number for page in self.pages}) != len(self.pages):
            raise ValueError("page_number values must be unique")
        if len({element.id for element in self.elements}) != len(self.elements):
            raise ValueError("element ids must be unique")
        return self


class DeduplicateDescriptionRequest(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["deduplicate_description"]
    description: Annotated[str, Field(max_length=MAX_DESCRIPTION)]
    scene_text: Annotated[
        tuple[ShortText, ...], Field(max_length=MAX_SCENE_TEXTS), array(MAX_SCENE_TEXTS)
    ]
    surrounding_text: Annotated[
        tuple[ShortText, ...],
        Field(max_length=MAX_SURROUNDING_TEXTS),
        array(MAX_SURROUNDING_TEXTS),
    ]
    mentioned_elements: Annotated[
        tuple[ShortText, ...],
        Field(max_length=MAX_MENTIONED_ELEMENTS),
        array(MAX_MENTIONED_ELEMENTS),
    ]
    described: bool
    classified_as_logo: bool | None
    collapse_repetition: bool


class CheckFormulaReadingRequest(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["check_formula_reading"]
    latex: Annotated[str, Field(max_length=MAX_FORMULA_CHARS)]
    #: What the PDF's text layer holds for the formula; ``null`` compares nothing.
    text_layer: Annotated[str, Field(max_length=MAX_FORMULA_CHARS)] | None


AnyRequest = AnalyzeOwnershipRequest | DeduplicateDescriptionRequest | CheckFormulaReadingRequest
VisualContextRequest = Annotated[AnyRequest, Field(discriminator="operation")]
VisualContextRequestAdapter: TypeAdapter[AnyRequest] = TypeAdapter(VisualContextRequest)


# -- Results ------------------------------------------------------------------


class Versions(EnvelopeDTO):
    composition: Literal["visual-context/1.0.0"]
    provider: Annotated[str, Field(min_length=1)]
    docstruct: Annotated[str, Field(min_length=1)]


class Binding(EnvelopeDTO):
    request_fingerprint: Digest
    input_digest: Digest
    versions: Versions


class Ownership(EnvelopeDTO):
    element_id: Id
    role: Role
    owner_picture_id: Id | None
    confidence: Confidence
    reason: Reason


class PictureContext(EnvelopeDTO):
    picture_id: Id
    scene_text: Annotated[tuple[str, ...], array()]
    surrounding_text: Annotated[
        tuple[Annotated[str, Field(max_length=MAX_CONTEXT_ITEM_CHARS)], ...],
        Field(max_length=MAX_CONTEXT_ITEMS),
        array(),
    ]


class OwnershipResult(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["analyze_ownership"]
    binding: Binding
    ownership: Annotated[tuple[Ownership, ...], Field(max_length=MAX_ELEMENTS), array()]
    picture_contexts: Annotated[
        tuple[PictureContext, ...], Field(max_length=MAX_ELEMENTS), array()
    ]


class DeduplicateResult(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["deduplicate_description"]
    binding: Binding
    text: Annotated[str, Field(max_length=MAX_DESCRIPTION)]
    deduplicated: bool
    is_confirmed_logo: bool
    scene_text_residue: Annotated[
        tuple[str, ...], Field(max_length=MAX_SCENE_TEXTS), array()
    ]
    repetition_collapsed: bool


class FormulaReadingResult(EnvelopeDTO):
    contract: Literal["visual-context@1"]
    operation: Literal["check_formula_reading"]
    binding: Binding
    latex: Annotated[str, Field(max_length=MAX_FORMULA_CHARS)]
    equation_number: Annotated[str, Field(min_length=1)] | None
    text_layer_agreement: Annotated[float, Field(ge=0, le=1)] | None


AnyResult = OwnershipResult | DeduplicateResult | FormulaReadingResult
VisualContextResult = Annotated[AnyResult, Field(discriminator="operation")]
VisualContextResultAdapter: TypeAdapter[AnyResult] = TypeAdapter(VisualContextResult)


# -- Execution ----------------------------------------------------------------


@dataclass(frozen=True)
class _DocstructElement:
    """What the docstruct ownership heuristics read of an element."""

    id: str
    type: str
    raw_label: str
    text: str | None
    page_number: int | None
    metadata: Mapping[str, Any]


def _docstruct_element(element: Element, media: MediaFacts) -> _DocstructElement:
    flags = element.metadata_flags
    nature = flags.artifact_nature
    # A document page stamps its nature on pictures that carry none of their own.
    if (
        nature is None
        and element.type == "picture"
        and media.document_artifact
        and media.artifact_nature
    ):
        nature = media.artifact_nature
    metadata: dict[str, Any] = {
        "injected_picture": flags.injected_picture,
        "slide_role": flags.has_slide_role,
        "enumerated": flags.enumerated,
    }
    if flags.furniture:
        metadata["content_layer"] = "furniture"
    if nature is not None:
        metadata["artifact_nature"] = nature
    if flags.inspection_artifact_nature is not None:
        metadata["media_inspection"] = {"artifact_nature": flags.inspection_artifact_nature}
    return _DocstructElement(
        id=element.id,
        type=element.type,
        raw_label=element.raw_label,
        text=element.text,
        page_number=element.page_number,
        metadata=metadata,
    )


def _page_boxes(
    request: AnalyzeOwnershipRequest,
) -> dict[str, tuple[float, float, float, float]]:
    """Element boxes as page fractions; an unknown or empty page leaves no box."""
    pages = {page.page_number: page for page in request.pages}
    boxes: dict[str, tuple[float, float, float, float]] = {}
    for element in request.elements:
        box = element.bbox
        if box is None:
            continue
        page = pages.get(box.page_number)
        if page is None:
            continue
        fractions = OrientedBox(
            box.left, box.top, box.right, box.bottom, box.coord_origin
        ).page_fractions(page.width, page.height)
        if fractions is not None:
            boxes[element.id] = fractions
    return boxes


def _analyze_ownership(
    request: AnalyzeOwnershipRequest,
    binding: Binding,
    check_deadline: Callable[[], None],
) -> OwnershipResult:
    by_page: dict[int, list[_DocstructElement]] = {}
    elements: list[_DocstructElement] = []
    for element in request.elements:
        item = _docstruct_element(element, request.media_facts)
        elements.append(item)
        by_page.setdefault(item.page_number or 1, []).append(item)

    boxes = _page_boxes(request)
    decisions = {}
    # One call per page is what docstruct does internally; it lets the time
    # budget be enforced between pages.
    for page_elements in by_page.values():
        check_deadline()
        decisions.update(
            analyze_visual_text_ownership(
                page_elements,
                page_boxes=boxes,
                standalone_image=request.media_facts.scene_artifact,
            )
        )

    ownership: list[Ownership] = []
    contexts: list[PictureContext] = []
    for item in elements:
        if item.type != "picture":
            decision = decisions[item.id]
            ownership.append(
                Ownership.model_validate(
                    {
                        "element_id": item.id,
                        "role": decision.role,
                        "owner_picture_id": decision.owner_id,
                        "confidence": decision.confidence,
                        "reason": decision.reason,
                    }
                )
            )
            continue
        check_deadline()
        context = collect_picture_context(item.id, by_page[item.page_number or 1], decisions)
        contexts.append(
            PictureContext(
                picture_id=item.id,
                scene_text=context.scene_text,
                surrounding_text=context.surrounding_text,
            )
        )
    return OwnershipResult(
        contract=CONTRACT,
        operation="analyze_ownership",
        binding=binding,
        ownership=tuple(ownership),
        picture_contexts=tuple(contexts),
    )


def _squash(text: str) -> str:
    return " ".join(text.split())


def check_collapse_input(request: AnyRequest) -> None:
    """Refuse an input too large to collapse beside its sources.

    The provider asks before the cache is read, so a stored answer never admits
    a request this contract refuses; the operation asks again, for a caller that
    runs it directly.
    """
    if not isinstance(request, DeduplicateDescriptionRequest) or not request.collapse_repetition:
        return
    sources = sum(map(len, (*request.scene_text, *request.surrounding_text)))
    if sources and len(request.description) + sources > MAX_COLLAPSE_INPUT_CHARS:
        raise InvalidInputError(
            "input is too large to collapse repetition",
            reason="limit_exceeded",
            max_collapse_input_chars=MAX_COLLAPSE_INPUT_CHARS,
        )


def _deduplicate_description(
    request: DeduplicateDescriptionRequest,
    binding: Binding,
    check_deadline: Callable[[], None],
) -> DeduplicateResult:
    base, cut = request.description, 0
    check_collapse_input(request)
    if request.collapse_repetition:
        # Repetition the source itself shows is legitimate and is kept.
        refs = [
            token_norm(" ".join(request.scene_text)).split(),
            token_norm(" ".join(request.surrounding_text)).split(),
        ]
        base, cut = collapse(request.description, refs, COLLAPSE_REPS, COLLAPSE_MAX_N)
    base = base.strip()
    check_deadline()
    text = deduplicate_picture_description(base, request.surrounding_text)
    check_deadline()
    confirmed = is_confirmed_logo_description(
        text,
        request.mentioned_elements,
        described=request.described,
        classified_as_logo=request.classified_as_logo,
    )
    residue = scene_text_residue(
        request.scene_text, text, request.mentioned_elements, described=request.described
    )
    return DeduplicateResult(
        contract=CONTRACT,
        operation="deduplicate_description",
        binding=binding,
        text=text,
        deduplicated=_squash(text) != _squash(base),
        is_confirmed_logo=confirmed,
        scene_text_residue=residue,
        repetition_collapsed=cut > 0,
    )


def _check_formula_reading(
    request: CheckFormulaReadingRequest, binding: Binding
) -> FormulaReadingResult:
    latex, number = split_equation_number(bare_latex(request.latex))
    text_layer = (request.text_layer or "").strip()
    return FormulaReadingResult(
        contract=CONTRACT,
        operation="check_formula_reading",
        binding=binding,
        latex=latex,
        equation_number=number,
        # Only the reading loses its number. One the text layer holds still counts, as in
        # ``math.recognize@2``, and lowers the score.
        text_layer_agreement=latex_text_agreement(latex, text_layer)
        if latex and text_layer
        else None,
    )


def run_visual_context(
    request: AnyRequest,
    raw: Mapping[str, Any],
    check_deadline: Callable[[], None],
) -> AnyResult:
    """Execute one validated visual-context operation; ``raw`` is the request as received."""
    binding = Binding.model_validate(binding_values(raw, COMPOSITION))
    if isinstance(request, AnalyzeOwnershipRequest):
        return _analyze_ownership(request, binding, check_deadline)
    if isinstance(request, DeduplicateDescriptionRequest):
        return _deduplicate_description(request, binding, check_deadline)
    if isinstance(request, CheckFormulaReadingRequest):
        return _check_formula_reading(request, binding)
    raise InvalidInputError("unsupported visual-context operation")


__all__ = [
    "COLLAPSE_MAX_N",
    "COLLAPSE_REPS",
    "COMPOSITION",
    "CONTRACT",
    "MAX_COLLAPSE_INPUT_CHARS",
    "MAX_ELEMENTS",
    "MAX_PAGES",
    "AnalyzeOwnershipRequest",
    "DeduplicateDescriptionRequest",
    "DeduplicateResult",
    "OwnershipResult",
    "VisualContextRequestAdapter",
    "VisualContextResultAdapter",
    "check_collapse_input",
    "run_visual_context",
]
