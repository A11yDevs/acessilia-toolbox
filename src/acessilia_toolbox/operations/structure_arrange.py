"""Version-1 contract and composition of ``document.structure.arrange@1``.

Task 12C-1 of the migration in A11yDevs/acessilia#804 (G02/G03): after the
extraction, one call returns the document's structure already arranged. The
composition is deterministic, uses no model and runs, in this order:

1. page routing between two providers, when requested
   (:func:`docstruct.fusion.payload.route_pages`);
2. usable element ids and page membership
   (:func:`docstruct.fusion.payload.normalize_element_ids`);
3. the equation number split from each formula, with the ``latex_markup`` mark
   (:func:`docstruct.text.equations.preserve_equation_number`);
4. in a presentation, elements read across slides split into one per slide;
5. the reading order, when requested;
6. in a presentation, the slide structure
   (:mod:`acessilia_toolbox.operations.slide_structure`);
7. facts about the final result: reading order and heading gaps.

Steps 5 and 7 are the ones of :mod:`acessilia_toolbox.operations.bootstrap_facts`.
Everything happens in one call, so the facts describe the document after routing
and layout (A11yDevs/acessilia#1106, D1).

The caller owns the rest: whether to route, refine or treat the source as a
presentation, the localized texts, and every observation, obligation and goal
derived from the result. See ``docs/structure-arrange.md``.
"""

from __future__ import annotations

import string
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from docstruct.fusion.payload import normalize_element_ids, route_pages
from docstruct.manifest import document_invariant_findings
from docstruct.text.equations import preserve_equation_number
from docstruct.text.latex import has_latex_markup
from pydantic import AfterValidator, BeforeValidator, Field, TypeAdapter, model_validator

from acessilia_toolbox.core.errors import InvalidInputError, ProviderOutputInvalidError
from acessilia_toolbox.core.normalization.models import (
    ElementType,
    ManifestElement,
    PageDescriptor,
    Provenance,
)
from acessilia_toolbox.operations.bootstrap_facts import heading_gap_facts, refined_order
from acessilia_toolbox.operations.docstruct_envelope import (
    Digest,
    EnvelopeDTO,
    Id,
    PageNumber,
    array,
    binding_values,
    digest,
)
from acessilia_toolbox.operations.slide_structure import (
    SlideOptions,
    split_across_slides,
    structure_as_slides,
    sync_page_element_ids,
)

#: Covers the order of the steps and every threshold of ``slide_structure``.
COMPOSITION = "structure-arrange/1.0.0"
CONTRACT: Literal["structure-arrange@1"] = "structure-arrange@1"

MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_PAGES = 2_000
MAX_ELEMENTS = 20_000
#: Elements on one slide. Docstruct's ``union_area`` is quadratic and cannot be
#: interrupted: this is the largest size measured inside the time budget.
MAX_SLIDE_ELEMENTS = 4_000
MAX_DEPTH = 32
MAX_TEMPLATE_LENGTH = 512
MAX_FALLBACK_TITLE_LENGTH = 1_024

#: Metadata the slide structure appends to, so a value already there must be a list.
_APPENDED_METADATA = ("figure_labels", "figure_label_ids", "merged_picture_ids")


def _bounded_depth(value: object) -> object:
    """Refuse JSON nested deeper than ``MAX_DEPTH``, without recursion."""
    level = [value]
    depth = 0
    while level:
        if depth > MAX_DEPTH:
            raise ValueError("JSON depth exceeded")
        following: list[object] = []
        for item in level:
            if isinstance(item, dict):
                following.extend(item.values())
            elif isinstance(item, list):
                following.extend(item)
        level = following
        depth += 1
    return value


def _template(*allowed: str) -> AfterValidator:
    """A text whose only replacement fields are ``allowed``, each at most once.

    ``{number}`` is required, so no two slides get the same heading, and so is
    ``{title}`` where it is allowed.

    The text is formatted with ``str.format``, so attribute access, conversions
    and format specifications are refused.
    """

    def check(value: str) -> str:
        fields = []
        for _, name, spec, conversion in string.Formatter().parse(value):
            if name is None:
                continue
            if name not in allowed or spec or conversion:
                raise ValueError("unsupported replacement field")
            fields.append(name)
        if len(fields) != len(set(fields)):
            raise ValueError("repeated replacement field")
        if "number" not in fields:
            raise ValueError("the template must carry the slide number")
        if "title" in allowed and "title" not in fields:
            raise ValueError("the template must carry the title")
        return value

    return AfterValidator(check)


# -- Request ------------------------------------------------------------------


class SourceElement(EnvelopeDTO):
    """An extracted element; its id may still be missing or empty."""

    id: str | None = None
    type: ElementType
    raw_label: str = Field(min_length=1)
    reading_order: int = Field(ge=1)
    hierarchy_level: int = Field(ge=0)
    text: str | None = None
    source_ref: str | None = None
    parent_ref: str | None = None
    parent_id: str | None = None
    page_number: PageNumber | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    provenance: list[Provenance] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceStructure(EnvelopeDTO):
    pages: Annotated[tuple[PageDescriptor, ...], array(MAX_PAGES), Field(max_length=MAX_PAGES)]
    elements: Annotated[
        tuple[SourceElement, ...], array(MAX_ELEMENTS), Field(max_length=MAX_ELEMENTS)
    ]


class PageEvidence(EnvelopeDTO):
    """One page of ``fusion_evidence``; ``stats.route`` carries the decision."""

    page_number: PageNumber
    stats: dict[str, Any]


class PageRoutingRequest(EnvelopeDTO):
    """The caller asks for routing; the evidence already names each page's provider."""

    secondary_provider: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
    secondary: SourceStructure
    page_evidence: Annotated[
        tuple[PageEvidence, ...], array(MAX_PAGES), Field(max_length=MAX_PAGES)
    ]


class SlideTexts(EnvelopeDTO):
    """Slide headings, already translated by the caller."""

    heading: Annotated[
        str, Field(min_length=1, max_length=MAX_TEMPLATE_LENGTH), _template("number", "total")
    ]
    heading_with_title: Annotated[
        str,
        Field(min_length=1, max_length=MAX_TEMPLATE_LENGTH),
        _template("number", "total", "title"),
    ]


class PresentationRequest(EnvelopeDTO):
    #: Share of the slide its pictures must cover for it to become one picture.
    visual_coverage: float = Field(gt=0, le=1)
    #: Whether labels on and around a picture are folded into it.
    fold_figure_labels: bool
    #: The file name without its extension: the deck's title when slide 1 has none,
    #: so it cannot be blank.
    file_stem: str = Field(min_length=1, max_length=MAX_FALLBACK_TITLE_LENGTH, pattern=r"\S")
    texts: SlideTexts


class StructureArrangeRequest(EnvelopeDTO):
    contract: Literal["structure-arrange@1"]
    structure: SourceStructure
    page_routing: PageRoutingRequest | None
    refine_reading_order: bool
    presentation: PresentationRequest | None

    @model_validator(mode="after")
    def appendable_metadata(self) -> StructureArrangeRequest:
        if self.presentation is not None:
            sources = [self.structure]
            if self.page_routing is not None:
                sources.append(self.page_routing.secondary)
            for source in sources:
                for element in source.elements:
                    if any(
                        not isinstance(element.metadata.get(key, []), list)
                        for key in _APPENDED_METADATA
                    ):
                        raise ValueError("figure label metadata must be a list")
        return self


StructureArrangeRequestAdapter: TypeAdapter[StructureArrangeRequest] = TypeAdapter(
    Annotated[StructureArrangeRequest, BeforeValidator(_bounded_depth)]
)


# -- Result -------------------------------------------------------------------


class ArrangeVersions(EnvelopeDTO):
    composition: str
    provider: str
    docstruct: str


class ArrangeBinding(EnvelopeDTO):
    request_fingerprint: Digest
    #: Digest of the request without ``contract``, exactly as received.
    input_digest: Digest
    #: Digest of ``document``.
    document_digest: Digest
    versions: ArrangeVersions


class ArrangedDocument(EnvelopeDTO):
    pages: list[PageDescriptor]
    elements: list[ManifestElement]


class Counts(EnvelopeDTO):
    page_count: int = Field(ge=0)
    element_count: int = Field(ge=0)
    element_types: dict[str, int]


class HeadingGap(EnvelopeDTO):
    element_id: Id
    previous_level: int = Field(ge=0)
    current_level: int = Field(ge=0)


class ArrangeFacts(EnvelopeDTO):
    """What holds of ``document``, after every step."""

    #: Every element id, in reading order.
    reading_order: list[str]
    heading_gaps: list[HeadingGap]


class ReplacedPage(EnvelopeDTO):
    page_number: PageNumber
    #: The primary provider's elements of the page, as received.
    elements: list[dict[str, Any]]


class PageRoutingResult(EnvelopeDTO):
    secondary_provider: str
    #: Pages now holding the secondary provider's elements.
    routed_pages: list[PageNumber]
    #: Pages routed to the secondary provider, which has no element on them.
    missing_pages: list[PageNumber]
    replaced_primary_pages: list[ReplacedPage]
    #: The received evidence, with ``stats.applied`` on each routed page.
    page_evidence: list[PageEvidence]


class StructureArrangeResult(EnvelopeDTO):
    contract: Literal["structure-arrange@1"]
    binding: ArrangeBinding
    document: ArrangedDocument
    counts: Counts
    facts: ArrangeFacts
    page_routing: PageRoutingResult | None


StructureArrangeResultAdapter: TypeAdapter[StructureArrangeResult] = TypeAdapter(
    StructureArrangeResult
)


# -- Composition --------------------------------------------------------------


def separate_equation_number(element: ManifestElement) -> None:
    """Move a formula's trailing equation label into ``metadata.equation_number``.

    A label written as LaTeX (``x=y\\tag{1}``) proves the extractor already
    delivered LaTeX, even when nothing else in the expression is a command:
    ``metadata.latex_markup`` keeps that once the label is gone.
    """
    if element.type != "formula" or not element.text:
        return
    original = element.text
    element.text = preserve_equation_number(original, element.metadata)
    if (
        element.text != original
        and has_latex_markup(original)
        and not has_latex_markup(element.text)
    ):
        element.metadata["latex_markup"] = True


def _route(
    structure: dict[str, Any], routing: Mapping[str, Any]
) -> tuple[dict[str, Any], PageRoutingResult]:
    provider = routing["secondary_provider"]
    routed = route_pages(
        {"document": structure},
        {"document": routing["secondary"]},
        routing["page_evidence"],
        secondary_provider=provider,
    )
    return routed.payload["document"], PageRoutingResult(
        secondary_provider=provider,
        routed_pages=list(routed.routed_pages),
        missing_pages=sorted(routed.missing_pages),
        replaced_primary_pages=[
            ReplacedPage(page_number=number, elements=elements)
            for number, elements in sorted(routed.replaced.items())
        ],
        page_evidence=[PageEvidence.model_validate(entry) for entry in routed.page_evidence],
    )


def _checked(pages: list[PageDescriptor], elements: list[ManifestElement]) -> str | None:
    """The first broken document invariant, described without document values."""
    findings = document_invariant_findings(pages, elements)
    return findings[0][0] if findings else None


def arrange_structure(
    request: StructureArrangeRequest,
    raw: Mapping[str, Any],
    check_deadline: Callable[[], None],
) -> StructureArrangeResult:
    """Arrange one extracted structure. ``raw`` is the request as received."""
    binding = binding_values(raw, COMPOSITION)
    structure: dict[str, Any] = raw["structure"]
    routing = None
    if request.page_routing is not None:
        structure, routing = _route(structure, raw["page_routing"])
        check_deadline()

    structure = normalize_element_ids(structure)
    pages = [PageDescriptor.model_validate(page) for page in structure["pages"]]
    elements = [ManifestElement.model_validate(item) for item in structure["elements"]]
    if broken := _checked(pages, elements):
        raise InvalidInputError("invalid document structure", reason=broken)
    check_deadline()

    for element in elements:
        check_deadline()
        separate_equation_number(element)
    if request.presentation is not None:
        elements = split_across_slides(pages, elements)
    check_deadline()
    if request.refine_reading_order:
        by_id = {element.id: element for element in elements}
        elements = [by_id[key] for key in refined_order(elements)]
        for index, element in enumerate(elements, start=1):
            element.reading_order = index
        sync_page_element_ids(pages, elements)
        check_deadline()
    if request.presentation is not None:
        slides = {page.page_number for page in pages}
        # Elements without a page belong to no slide and are kept as they are.
        by_slide = Counter(e.page_number for e in elements if e.page_number in slides)
        if max(by_slide.values(), default=0) > MAX_SLIDE_ELEMENTS:
            raise InvalidInputError(
                f"a slide exceeds {MAX_SLIDE_ELEMENTS} elements", reason="slide_too_large"
            )
        elements = structure_as_slides(
            pages,
            elements,
            SlideOptions(
                visual_coverage=request.presentation.visual_coverage,
                fold_figure_labels=request.presentation.fold_figure_labels,
                fallback_title=request.presentation.file_stem,
                heading=request.presentation.texts.heading,
                heading_with_title=request.presentation.texts.heading_with_title,
            ),
            check_deadline=check_deadline,
        )
    if len({element.id for element in elements}) != len(elements):
        # The input was valid, so it already used an id a step above assigns.
        raise InvalidInputError(
            "the document uses an element id reserved for slides", reason="reserved_element_id"
        )
    if broken := _checked(pages, elements):
        raise ProviderOutputInvalidError("arranged structure is inconsistent", reason=broken)

    document = ArrangedDocument(pages=pages, elements=elements)
    return StructureArrangeResult(
        contract=CONTRACT,
        binding=ArrangeBinding.model_validate(
            {**binding, "document_digest": digest(document.model_dump(mode="json"))}
        ),
        document=document,
        counts=Counts(
            page_count=len(pages),
            element_count=len(elements),
            element_types=dict(Counter(element.type for element in elements)),
        ),
        facts=ArrangeFacts(
            reading_order=[e.id for e in sorted(elements, key=lambda e: e.reading_order)],
            heading_gaps=[HeadingGap.model_validate(gap) for gap in heading_gap_facts(elements)],
        ),
        page_routing=routing,
    )


__all__ = [
    "COMPOSITION",
    "CONTRACT",
    "MAX_REQUEST_BYTES",
    "MAX_SLIDE_ELEMENTS",
    "StructureArrangeRequest",
    "StructureArrangeRequestAdapter",
    "StructureArrangeResult",
    "StructureArrangeResultAdapter",
    "arrange_structure",
]
