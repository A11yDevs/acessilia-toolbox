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
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from typing import Annotated, Any, Literal

import jsonschema
from docstruct.canonical import (
    MathEnricher,
    build_canonical_document,
    payload_math_variables,
)
from docstruct.export.page_text import pages_text
from docstruct.manifest import document_invariant_findings
from docstruct.text.implicit_products import mark_implicit_products
from docstruct.text.latex import bare_latex
from docstruct.text.math_spans import block_prose, inline_math_entries, inline_math_sources
from docstruct.text.paragraphs import merge_broken_paragraphs
from docstruct.validation import validate_against_schema
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from acessilia_toolbox.core.errors import InvalidInputError, ProviderOutputInvalidError
from acessilia_toolbox.core.normalization.models import (
    ElementType,
    ManifestElement,
    PageDescriptor,
    Provenance,
)
from acessilia_toolbox.operations.canonical_pages import (
    AssembledDocument,
    AssemblyTexts,
    LostElementError,
    PageTooDenseError,
    assemble_pages,
)
from acessilia_toolbox.operations.docstruct_envelope import (
    Digest,
    EnvelopeDTO,
    Id,
    OmittableDTO,
    PageNumber,
    array,
    binding_values,
    digest,
    omitted,
)
from acessilia_toolbox.operations.table_normalize import OutputTableAst

COMPOSITION = "canonical-prepare/1.1.0"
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

#: Where the extractor found the element inside its own result: a JSON pointer
#: to one of the collections the Toolbox's providers write, never a location
#: outside the document. A block carries it without the leading ``#``.
SourceRef = Annotated[
    str,
    Field(
        pattern=(
            r"^#?/(?:body|furniture|(?:texts|groups|pictures|tables|key_value_items|form_items"
            r"|field_regions|field_items|tracks|elements|teleocr)/[0-9]{1,9})$"
        )
    ),
]
#: A fixed name such as ``model_failed``, never a sentence or an error message.
Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class MediaInspectionFacts(EnvelopeDTO):
    artifact_nature: str | None


class AsReceivedDTO(EnvelopeDTO):
    """A DTO that is written back with the properties it was given, and no default."""

    @model_serializer(mode="wrap")
    def only_what_was_set(self, handler: SerializerFunctionWrapHandler) -> Any:
        return {key: item for key, item in handler(self).items() if key in self.model_fields_set}


class TextOwnershipRecord(AsReceivedDTO):
    """Who owns a text read off an image, as ``document.visual.context@1`` decided."""

    role: Code
    owner_id: str | None = None
    confidence: float = 1.0
    reason: Code | Literal[""] = ""


class InlineMathEntry(OmittableDTO):
    #: The span's LaTeX as written in the text; exporters look it up by it.
    source: str = Field(min_length=1)
    latex: str
    mathml: str | SkipJsonSchema[None] = omitted()
    speech: str | SkipJsonSchema[None] = omitted()


class SharedMetadata(AsReceivedDTO):
    """The keys an element and its block share: read here and returned as received."""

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
    vision_failure_reason: Code | None = None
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
    #: The table tree ``document.table.normalize@1`` answers with, closed at every level.
    table_ast: OutputTableAst | None = None
    # Formulas.
    equation_number: str | int | None = None
    mathml: str | None = None
    verbalization: str | None = None
    inline_math: list[InlineMathEntry] = Field(default_factory=list)
    # Marks of a page the extractor left without structure.
    blank_page: bool = False
    unstructured_page: bool = False


class ElementMetadata(SharedMetadata):
    """The closed list of element metadata the composition reads.

    An absent key is left out. The two keys here travel reduced to the fact the
    composition reads and never come back: the caller keeps the original.
    """

    negation_overlay: bool = False
    media_inspection: MediaInspectionFacts | None = None


class BlockMetadata(SharedMetadata):
    """What a block carries: the received keys and the ones the composition writes."""

    # The element the block came from.
    manifest_element_id: str | None = None
    raw_label: str | None = None
    source_ref: SourceRef | None = None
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
    source_ref: SourceRef | None
    parent_id: str | None
    page_number: PageNumber | None
    confidence: float | None = Field(ge=0, le=1)
    provenance: list[Provenance]
    metadata: ElementMetadata


class ElementsStructure(EnvelopeDTO):
    """The accepted elements: the normal path."""

    representation: Literal["elements"]
    pages: Annotated[tuple[PageDescriptor, ...], Field(max_length=MAX_PAGES), array(MAX_PAGES)]
    elements: Annotated[
        tuple[PreparedElement, ...], Field(max_length=MAX_ELEMENTS), array(MAX_ELEMENTS)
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
    table_ast: OutputTableAst | SkipJsonSchema[None] = omitted()


class AssembledPage(EnvelopeDTO):
    page_number: PageNumber
    text: str
    blocks: Annotated[tuple[PageBlock, ...], Field(max_length=MAX_ELEMENTS), array(MAX_ELEMENTS)]


AssembledPages = Annotated[tuple[AssembledPage, ...], Field(max_length=MAX_PAGES), array(MAX_PAGES)]


class PagesStructure(EnvelopeDTO):
    """Pages an earlier call assembled, from the caller's cache."""

    representation: Literal["pages"]
    #: The whole text the pages were delivered with.
    text: str
    pages: AssembledPages


class TextStructure(EnvelopeDTO):
    """Plain text without structure."""

    representation: Literal["text"]
    text: str = Field(pattern=r"\S")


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
        tuple[Conversion, ...], Field(max_length=MAX_EXPRESSIONS), array(MAX_EXPRESSIONS)
    ]
    recorded_conversions: Annotated[
        tuple[RecordedConversion, ...],
        Field(max_length=2 * MAX_ELEMENTS),
        array(2 * MAX_ELEMENTS),
    ]

    @model_validator(mode="after")
    def consistent_conversions(self) -> CanonicalPrepareRequest:
        _unique(((item.display, item.latex) for item in self.conversions), "conversion")
        # ``math.convert`` does not know whether a formula is displayed.
        by_latex: dict[str, str] = {}
        for item in self.conversions:
            if (
                item.mathml is not None
                and by_latex.setdefault(item.latex, item.mathml) != item.mathml
            ):
                raise ValueError("one LaTeX has two different MathML conversions")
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
        "table_caption",
        "not_on_a_page",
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


class _ResultContent(EnvelopeDTO):
    """Everything ``binding.result_digest`` covers."""

    contract: Literal["canonical-prepare@1"]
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


class CanonicalPrepareResult(_ResultContent):
    binding: PrepareBinding


CanonicalPrepareResultAdapter: TypeAdapter[CanonicalPrepareResult] = TypeAdapter(
    CanonicalPrepareResult
)


# -- Composition --------------------------------------------------------------


class _Conversions(MathEnricher):
    """The conversions the caller obtained, handed to Docstruct's enrichment.

    A LaTeX without a conversion answers with nothing, as an unavailable
    provider does: the formula keeps its LaTeX.
    """

    handles_wire_preparation = True

    def __init__(self, conversions: Iterable[Conversion]) -> None:
        self._mathml: dict[str, str] = {}
        self._speech: dict[tuple[bool, str], str] = {}
        for item in conversions:
            if item.mathml is not None:
                self._mathml[item.latex] = item.mathml
            if item.speech is not None:
                self._speech[item.display, item.latex] = item.speech

    def normalize(self, latex: str) -> str:
        return bare_latex(latex)

    def to_mathml(self, latex: str) -> str:
        return self._mathml.get(latex, "")

    def verbalize(self, latex: str) -> str:
        return self._speech.get((True, latex), "")

    def verbalize_inline(self, latex: str) -> str:
        return self._speech.get((False, latex), "")

    def missing(self, display: bool, latex: str) -> set[ConversionKind]:
        lacking: set[ConversionKind] = set()
        if latex not in self._mathml:
            lacking.add("mathml")
        if (display, latex) not in self._speech:
            lacking.add("speech")
        return lacking


def _payload(
    request: CanonicalPrepareRequest,
    raw: Mapping[str, Any],
    check_deadline: Callable[[], None],
) -> tuple[dict[str, Any], AssembledDocument | None]:
    """What Docstruct builds the document from, and the assembly when it ran here."""
    structure = request.structure
    if isinstance(structure, TextStructure):
        return {"text": merge_broken_paragraphs(structure.text)}, None
    if isinstance(structure, PagesStructure):
        return {"text": structure.text, "pages": raw["structure"]["pages"]}, None
    # The elements are read as received: the DTO only decided they are valid.
    pages = [PageDescriptor.model_validate(page) for page in raw["structure"]["pages"]]
    elements = [ManifestElement.model_validate(item) for item in raw["structure"]["elements"]]
    if findings := document_invariant_findings(pages, elements):
        raise InvalidInputError("invalid document structure", reason=findings[0][0])
    check_deadline()
    texts = request.texts
    try:
        assembled = assemble_pages(
            pages,
            elements,
            AssemblyTexts(
                letterhead=texts.letterhead,
                scene_text=texts.scene_text,
                undescribed_picture_with_text=texts.undescribed_picture_with_text,
                undescribed_picture=texts.undescribed_picture,
                image_in_page_text=texts.image_in_page_text,
                table_detected=texts.table_detected,
                formula_detected=texts.formula_detected,
            ),
            check_deadline,
        )
    except PageTooDenseError as exc:
        raise InvalidInputError(
            "a page has too many pictures and elements", reason="page_too_dense"
        ) from exc
    except LostElementError as exc:
        raise ProviderOutputInvalidError(
            "the assembly lost an element", reason="element_not_covered"
        ) from exc
    return {"text": pages_text(assembled.pages), "pages": assembled.pages}, assembled


def _build(
    request: CanonicalPrepareRequest, payload: dict[str, Any], enricher: MathEnricher | None
) -> dict[str, Any]:
    options = request.document
    return build_canonical_document(
        payload,
        title=options.default_title,
        language=options.language,
        verbosity=options.verbosity,
        audience=list(options.audience),
        source_name=options.source_name,
        math_enricher=enricher,
        id_factory=lambda: request.source.document_id,
    )


def _document_blocks(sections: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Every block in the order the enrichment visits them."""
    for section in sections:
        yield from section["blocks"]
        yield from _document_blocks(section["children"])


def _expressions(
    sections: list[dict[str, Any]], variables: frozenset[str]
) -> list[tuple[bool, str, str, set[ConversionKind]]]:
    """``(display, block id, LaTeX to send, what the block lacks)`` of each expression.

    ``sections`` come from a build without an enricher, so each formula still
    has the text the enrichment starts from. An inline span is one expression
    for the whole document, listed where it first appears; a block that already
    carries its conversion is not converted again, whatever it carries.
    """
    found: list[tuple[bool, str, str, set[ConversionKind]]] = []
    spans: dict[str, set[ConversionKind]] = {}
    both: set[ConversionKind] = {"mathml", "speech"}

    def to_send(latex: str) -> str:
        return mark_implicit_products(latex.strip(), variables) if bare_latex(latex) else ""

    for block in _document_blocks(sections):
        carried = inline_math_entries(block)
        for text in block_prose(block):
            for source in inline_math_sources(text):
                latex = to_send(source)
                if source not in spans:
                    spans[source] = set()
                    found.append((False, block["id"], latex, spans[source]))
                if source not in carried and latex:
                    spans[source] |= both
        if block["type"] == "math":
            latex = to_send(block["text"])
            metadata = block.get("metadata") or {}
            lacking: set[ConversionKind] = set()
            if latex and not metadata.get("mathml"):
                lacking.add("mathml")
            if latex and not metadata.get("verbalization"):
                lacking.add("speech")
            found.append((True, block["id"], latex, lacking))
    return found


def _math_facts(
    request: CanonicalPrepareRequest,
    sections: list[dict[str, Any]],
    variables: frozenset[str],
    conversions: _Conversions,
) -> MathFacts:
    expressions = _expressions(sections, variables)
    if len(expressions) > MAX_EXPRESSIONS:
        raise InvalidInputError(
            f"the document exceeds {MAX_EXPRESSIONS} expressions", reason="too_many_expressions"
        )
    known = {(display, latex) for display, _, latex, _ in expressions}
    if any((item.display, item.latex) not in known for item in request.conversions):
        raise InvalidInputError(
            "a conversion matches no expression of the document", reason="unused_conversion"
        )
    return MathFacts(
        variables=sorted(variables),
        expressions=[
            MathExpression(
                display=display,
                block_id=block_id,
                latex=latex or None,
                missing=sorted(lacking & conversions.missing(display, latex)),
            )
            for display, block_id, latex, lacking in expressions
        ],
    )


def _recorded_facts(
    request: CanonicalPrepareRequest, variables: frozenset[str]
) -> list[RecordedConversionFact]:
    """Whether the final variables change the LaTeX each conversion was made from."""
    if not isinstance(request.structure, ElementsStructure):
        return []
    texts = {element.id: (element.text or "").strip() for element in request.structure.elements}
    return [
        RecordedConversionFact(
            element_id=item.element_id,
            kind=item.kind,
            affected=mark_implicit_products(texts[item.element_id], frozenset(item.variables))
            != mark_implicit_products(texts[item.element_id], variables),
        )
        for item in request.recorded_conversions
    ]


def _refuse(document: Any, schema: dict[str, Any]) -> None:
    try:
        jsonschema.validate(document, schema)
    except jsonschema.ValidationError as exc:
        raise ProviderOutputInvalidError(
            "the canonical document violates its schema", keyword=str(exc.validator)
        ) from None


def prepare_canonical(
    request: CanonicalPrepareRequest,
    raw: Mapping[str, Any],
    check_deadline: Callable[[], None],
) -> CanonicalPrepareResult:
    """Assemble one document. ``raw`` is the request as received."""
    if request.source.digest != digest(raw["structure"]):
        raise InvalidInputError(
            "the structure does not match its digest", reason="source_digest_mismatch"
        )
    payload, assembled = _payload(request, raw, check_deadline)
    check_deadline()
    variables = payload_math_variables(payload)
    conversions = _Conversions(request.conversions)
    plain = _build(request, payload, None)
    check_deadline()
    math = _math_facts(request, plain["sections"], variables, conversions)
    document = _build(request, payload, conversions)
    check_deadline()

    minimal = bool(document["technical_warnings"])
    if minimal:
        # Docstruct's one warning: it made up a section, in its own language.
        document["sections"][0]["blocks"][0]["text"] = request.texts.no_text_in_document
    counts = PrepareCounts(
        page_count=len(payload.get("pages", [])), block_count=document["audit"]["block_count"]
    )
    for key in ("metadata", "technical_warnings", "audit"):
        del document[key]
    document["source"] = {"name": document["source"]["name"]}
    validate_against_schema(document, _refuse)
    check_deadline()

    content: dict[str, Any] = {
        "contract": CONTRACT,
        "source": request.source,
        "document": document,
        "pages": None
        if assembled is None
        else [AssembledPage.model_validate(page) for page in assembled.pages],
        "math": math,
        "recorded_conversions": _recorded_facts(request, variables),
        "omitted": []
        if assembled is None
        else [
            OmittedElement.model_validate({"element_id": element_id, "reason": reason})
            for element_id, reason in assembled.omitted
        ],
        "merged_lists": []
        if assembled is None
        else [
            MergedList(block_id=block_id, element_ids=element_ids)
            for block_id, element_ids in assembled.merged_lists
        ],
        "minimal_section": minimal,
        "counts": counts,
    }
    wire = _ResultContent(**content).model_dump(mode="json")
    check_deadline()
    return CanonicalPrepareResult(
        **content,
        binding=PrepareBinding.model_validate(
            {**binding_values(raw, COMPOSITION), "result_digest": digest(wire)}
        ),
    )
