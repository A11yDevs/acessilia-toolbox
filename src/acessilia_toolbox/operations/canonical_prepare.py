"""Version-1 contract of ``document.canonical.prepare@1``.

Task 12B of the migration in A11yDevs/acessilia#804 (AEP-0002): one call turns
the accepted elements of a document into its pages and its canonical document.
The composition is deterministic, uses no model and calls no other capability.

The caller owns the rest: which elements enter, whether a formula conversion
still holds, the conversions themselves, the localized texts, the image bytes
and every metadata key this composition does not read. The request is closed:
an unknown key is refused, so a key the caller did not mean to send cannot
travel. See ``docs/canonical-prepare.md``.
"""

from __future__ import annotations

import string
from collections.abc import Hashable, Iterable
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BeforeValidator, Field, TypeAdapter, model_validator
from pydantic.json_schema import SkipJsonSchema

from acessilia_toolbox.core.normalization.models import ElementType, PageDescriptor, Provenance
from acessilia_toolbox.operations.docstruct_envelope import (
    Digest,
    EnvelopeDTO,
    Id,
    OmittableDTO,
    PageNumber,
    array,
    omitted,
)

COMPOSITION = "canonical-prepare/1.0.0"
CONTRACT: Literal["canonical-prepare@1"] = "canonical-prepare@1"

MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_PAGES = 2_000
MAX_ELEMENTS = 20_000
#: Display formulas and inline spans; a table can hold one span per cell.
MAX_EXPRESSIONS = 50_000
MAX_DEPTH = 32
MAX_TEXT_LENGTH = 1_024
MAX_NAME_LENGTH = 1_024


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


def _unique(keys: Iterable[Hashable], what: str) -> None:
    seen: set[Hashable] = set()
    for key in keys:
        if key in seen:
            raise ValueError(f"repeated {what}")
        seen.add(key)


def _template(field: str) -> AfterValidator:
    """A text with ``{field}`` exactly once and no other replacement field.

    It is formatted with ``str.format``, so attribute access, conversions and
    format specifications are refused.
    """

    def check(value: str) -> str:
        found = [
            (name, spec, conversion)
            for _, name, spec, conversion in string.Formatter().parse(value)
            if name is not None
        ]
        if found != [(field, "", None)]:
            raise ValueError(f"the text must carry {{{field}}} once and no other field")
        return value

    return AfterValidator(check)


# -- Metadata -----------------------------------------------------------------


class MediaInspectionFacts(EnvelopeDTO):
    artifact_nature: str | None


class TextOwnershipRecord(OmittableDTO):
    """Who owns a text read off an image, as ``document.visual.context@1`` decided."""

    role: str
    owner_id: str | None = None
    confidence: float | SkipJsonSchema[None] = omitted()
    reason: str | SkipJsonSchema[None] = omitted()


class InlineMathEntry(OmittableDTO):
    #: The span's LaTeX as written in the text; exporters look it up by it.
    source: str = Field(min_length=1)
    latex: str
    mathml: str | SkipJsonSchema[None] = omitted()
    speech: str | SkipJsonSchema[None] = omitted()


class ElementMetadata(EnvelopeDTO):
    """The closed list of element metadata the composition reads.

    An absent key is left out. ``null`` is accepted only where the extractor
    writes it, and comes back as received. The keys under "Reduced" travel in a
    reduced form: the caller keeps the original and puts it back.
    """

    # Page and image content.
    artifact_nature: str | None = None
    content_layer: str | None = None
    content_type: str | None = None
    role: str | None = None
    slide_role: str | None = None
    injected_picture: bool = False
    figure_labels: list[str] = Field(default_factory=list)
    replaced_text: str | None = None
    surrounding_text: list[str] = Field(default_factory=list)
    visual_text_ownership: TextOwnershipRecord | None = None
    vision_description_complete: bool = False
    vision_elements: list[str] = Field(default_factory=list)
    vision_failure_reason: str | None = None
    vision_institutional_logo: bool | None = None
    # Lists, callouts, headings and tables.
    enumerated: bool | None = None
    marker: str | None = None
    callout_id: str | None = None
    callout_role: str | None = None
    callout_title: str | None = None
    callout_type: str | None = None
    #: Kept when a heading's level changes here too, so it is read, not only written.
    original_heading_level: int | None = None
    table_ast: dict[str, Any] | None = None
    # Formulas.
    equation_number: str | int | None = None
    mathml: str | None = None
    verbalization: str | None = None
    inline_math: list[InlineMathEntry] = Field(default_factory=list)
    # Marks of an element that becomes no block.
    blank_page: bool = False
    unstructured_page: bool = False
    # Reduced.
    negation_overlay: bool = False
    media_inspection: MediaInspectionFacts | None = None
    #: An opaque reference to the image, never its bytes or a location.
    src: Annotated[str, Field(pattern=r"^image:sha256:[0-9a-f]{64}$")] | None = None


class BlockMetadata(ElementMetadata):
    """What a block carries: the received keys and the ones the composition writes."""

    # The element the block came from.
    manifest_element_id: str | None = None
    raw_label: str | None = None
    source_ref: str | None = None
    parent_id: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    # What the composition did.
    letterhead_members: list[str] = Field(default_factory=list)
    kept_from_undescribed_picture: str | None = None
    inline_math_promoted: bool = False


# -- Structure ----------------------------------------------------------------


class PreparedElement(EnvelopeDTO):
    id: Id
    type: ElementType
    raw_label: str = Field(min_length=1)
    reading_order: int = Field(ge=1)
    hierarchy_level: int = Field(ge=0)
    text: str | None
    source_ref: str | None
    parent_id: str | None
    page_number: PageNumber | None
    confidence: float | None = Field(ge=0, le=1)
    provenance: list[Provenance]
    metadata: ElementMetadata


class ElementsStructure(EnvelopeDTO):
    """The accepted elements: the normal path."""

    representation: Literal["elements"]
    pages: Annotated[tuple[PageDescriptor, ...], array(MAX_PAGES), Field(max_length=MAX_PAGES)]
    elements: Annotated[
        tuple[PreparedElement, ...], array(MAX_ELEMENTS), Field(max_length=MAX_ELEMENTS)
    ]

    @model_validator(mode="after")
    def unique_ids(self) -> ElementsStructure:
        _unique((page.page_number for page in self.pages), "page number")
        _unique((element.id for element in self.elements), "element id")
        return self


class BlockBox(EnvelopeDTO):
    left: float
    top: float
    right: float
    bottom: float


class SourceLocation(OmittableDTO):
    page_number: PageNumber | SkipJsonSchema[None] = omitted()
    bbox: BlockBox | SkipJsonSchema[None] = omitted()


class PageBlock(OmittableDTO):
    """A block of an assembled page, before the canonical document is built."""

    id: Id
    type: Literal[
        "heading",
        "paragraph",
        "list",
        "table",
        "image",
        "code",
        "math",
        "note",
        "warning",
    ]
    source_location: SourceLocation
    metadata: BlockMetadata
    text: str | SkipJsonSchema[None] = omitted()
    level: Annotated[int, Field(ge=1)] | SkipJsonSchema[None] = omitted()
    title: str | SkipJsonSchema[None] = omitted()
    alt_text: str | SkipJsonSchema[None] = omitted()
    ordered: bool | SkipJsonSchema[None] = omitted()
    start: int | SkipJsonSchema[None] = omitted()
    numbering: str | SkipJsonSchema[None] = omitted()
    items: list[str] | SkipJsonSchema[None] = omitted()
    rows: list[list[str]] | SkipJsonSchema[None] = omitted()
    table_ast: dict[str, Any] | SkipJsonSchema[None] = omitted()


class AssembledPage(EnvelopeDTO):
    page_number: PageNumber
    text: str
    blocks: Annotated[tuple[PageBlock, ...], array(MAX_ELEMENTS), Field(max_length=MAX_ELEMENTS)]


AssembledPages = Annotated[tuple[AssembledPage, ...], array(MAX_PAGES), Field(max_length=MAX_PAGES)]


class PagesStructure(EnvelopeDTO):
    """Pages an earlier call assembled, from the caller's cache."""

    representation: Literal["pages"]
    #: The whole text the pages were delivered with.
    text: str
    pages: AssembledPages


class TextStructure(EnvelopeDTO):
    """Plain text without structure."""

    representation: Literal["text"]
    text: str


Structure = Annotated[
    ElementsStructure | PagesStructure | TextStructure, Field(discriminator="representation")
]


# -- Request ------------------------------------------------------------------


class PrepareSource(EnvelopeDTO):
    #: Becomes ``document.id``. A stable value keeps the call cacheable: the
    #: caller gives the delivered document its own id.
    document_id: Id
    revision: Id
    #: Digest of ``structure``, as sent.
    digest: Digest


class DocumentOptions(EnvelopeDTO):
    #: The title of a document without headings.
    default_title: str = Field(min_length=1, max_length=MAX_NAME_LENGTH, pattern=r"\S")
    language: str = Field(min_length=2, max_length=64)
    verbosity: Literal["basic", "detailed", "technical"]
    audience: list[Literal["reader", "maintainer", "auditor"]] = Field(min_length=1, max_length=3)
    #: The file's name. A path is refused.
    source_name: str = Field(max_length=MAX_NAME_LENGTH, pattern=r"^[^/\\]*$")


Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_LENGTH, pattern=r"\S")]


class PrepareTexts(EnvelopeDTO):
    """Every text the composition adds, already localized by the caller."""

    #: The paragraph in place of a logo and the header lines beside it.
    letterhead: Annotated[Text, _template("lines")]
    #: Added to a picture for the text read off it.
    scene_text: Annotated[Text, _template("fragments")]
    #: A picture without a description that gained the text read off it, in the
    #: document's language.
    undescribed_picture_with_text: Text
    #: Any other picture without a description, in the interface's language.
    undescribed_picture: Text
    #: What a page's plain text says for an image without alternative text.
    image_in_page_text: Text
    table_detected: Text
    formula_detected: Text
    #: The only paragraph of a document without any text.
    no_text_in_document: Text


ConversionKind = Literal["mathml", "speech"]


class Conversion(OmittableDTO):
    """What the caller obtained for one LaTeX the first answer listed.

    A conversion the provider refused, or that was unavailable, is left out.
    """

    display: bool
    latex: str = Field(min_length=1)
    mathml: Annotated[str, Field(min_length=1)] | SkipJsonSchema[None] = omitted()
    speech: Annotated[str, Field(min_length=1)] | SkipJsonSchema[None] = omitted()

    @model_validator(mode="after")
    def carries_a_result(self) -> Conversion:
        if self.mathml is None and self.speech is None:
            raise ValueError("a conversion carries mathml, speech or both")
        return self


class RecordedConversion(EnvelopeDTO):
    """The variables an existing conversion of an element was made under (ADR-0036)."""

    element_id: Id
    kind: ConversionKind
    variables: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(max_length=256)


class CanonicalPrepareRequest(EnvelopeDTO):
    contract: Literal["canonical-prepare@1"]
    source: PrepareSource
    structure: Structure
    document: DocumentOptions
    texts: PrepareTexts
    #: Empty in the first call.
    conversions: Annotated[
        tuple[Conversion, ...], array(MAX_EXPRESSIONS), Field(max_length=MAX_EXPRESSIONS)
    ]
    recorded_conversions: Annotated[
        tuple[RecordedConversion, ...],
        array(2 * MAX_ELEMENTS),
        Field(max_length=2 * MAX_ELEMENTS),
    ]

    @model_validator(mode="after")
    def consistent_conversions(self) -> CanonicalPrepareRequest:
        _unique(((item.display, item.latex) for item in self.conversions), "conversion")
        _unique(
            ((item.element_id, item.kind) for item in self.recorded_conversions),
            "recorded conversion",
        )
        formulas = (
            {element.id for element in self.structure.elements if element.type == "formula"}
            if isinstance(self.structure, ElementsStructure)
            else set()
        )
        if any(item.element_id not in formulas for item in self.recorded_conversions):
            raise ValueError("a recorded conversion names no formula of the request")
        return self


CanonicalPrepareRequestAdapter: TypeAdapter[CanonicalPrepareRequest] = TypeAdapter(
    Annotated[CanonicalPrepareRequest, BeforeValidator(_bounded_depth)]
)


# -- Result -------------------------------------------------------------------


class PrepareVersions(EnvelopeDTO):
    composition: str
    provider: str
    docstruct: str


class PrepareBinding(EnvelopeDTO):
    request_fingerprint: Digest
    #: Digest of the request without ``contract``, exactly as received.
    input_digest: Digest
    #: Digest of the result without ``binding``.
    result_digest: Digest
    versions: PrepareVersions


class MathExpression(EnvelopeDTO):
    """One displayed formula, or one inline span counted once per document."""

    display: bool
    #: The formula's block, or the first block that carries the span.
    block_id: Id
    #: What to send to ``math.convert`` and ``math.verbalize``; ``null`` when
    #: the formula is empty and nothing is to be converted.
    latex: Annotated[str, Field(min_length=1)] | None
    #: What the document still lacks for it, conversions of this request included.
    missing: list[ConversionKind]


class MathFacts(EnvelopeDTO):
    #: The letters the whole document uses as variables, sorted.
    variables: list[str]
    #: In document order.
    expressions: list[MathExpression]


class RecordedConversionFact(EnvelopeDTO):
    element_id: Id
    kind: ConversionKind
    #: Whether the document's variables change the LaTeX that was converted.
    affected: bool


class OmittedElement(EnvelopeDTO):
    """An element that has no block of its own."""

    element_id: Id
    reason: Literal[
        "blank_page",
        "uninspected_page",
        "negation_overlay",
        "page_number",
        "letterhead_member",
        "scene_text",
        "empty_list_item",
        "consumed_by_list",
    ]


class MergedList(EnvelopeDTO):
    """A list block made of several items; it keeps the first item's identity."""

    block_id: Id
    #: Every item, the first included, in order.
    element_ids: list[Id] = Field(min_length=2)


class PrepareCounts(EnvelopeDTO):
    page_count: int = Field(ge=0)
    #: Blocks before they are arranged in sections, headings included.
    block_count: int = Field(ge=0)


class CanonicalPrepareResult(EnvelopeDTO):
    contract: Literal["canonical-prepare@1"]
    binding: PrepareBinding
    source: PrepareSource
    #: Valid under Docstruct's canonical schema. Without ``metadata``,
    #: ``technical_warnings`` and ``audit``, and with only ``name`` in
    #: ``source``: the caller adds them.
    document: dict[str, Any]
    #: ``null`` when the request already carried the pages, or plain text.
    pages: list[AssembledPage] | None
    math: MathFacts
    #: One entry per ``recorded_conversions`` of the request, in its order.
    recorded_conversions: list[RecordedConversionFact]
    omitted: list[OmittedElement]
    merged_lists: list[MergedList]
    #: The document had no text and got one generated section. The caller warns.
    minimal_section: bool
    counts: PrepareCounts


CanonicalPrepareResultAdapter: TypeAdapter[CanonicalPrepareResult] = TypeAdapter(
    CanonicalPrepareResult
)
