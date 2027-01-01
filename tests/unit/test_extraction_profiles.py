"""What the published extraction profiles recognize (#352).

The Acessilia core extracts a document before its first plan, when content may be
obtained but not recognized. It sends no provider parameters, so what an
extraction does also depends on the options of the provider's descriptor, which
the core cannot see. These tests read every published provider configuration.

The guarantee differs by provider. Docling is asked not to recognize. MinerU's
``basic`` tier recognizes formulas and has no switch for it, so there only the
result is guaranteed: no LaTeX in a block-level formula. A formula inside a
sentence keeps its LaTeX (``docs/tools.md``).

A deployment can use a file of its own. What its extractions ran with is in the
extractor configuration of each result, which the last test checks.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from tests.unit import test_docling_provider, test_mineru_provider

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.docling import (
    _DOCLING_DISABLED_ENRICHMENTS,
    _FORWARDABLE_PARAMS,
    DoclingProvider,
)
from acessilia_toolbox.providers.docling_code_lines import CODE_LINES_VERSION
from acessilia_toolbox.providers.docling_symbol_fonts import SYMBOL_FONTS_VERSION
from acessilia_toolbox.providers.mineru import MineruProvider
from acessilia_toolbox.providers.mineru_document import (
    INLINE_MATH_NORMALIZATION_VERSION,
)

ROOT = Path(__file__).resolve().parents[2]
EXTRACT = "document.structure.extract"

#: An option that cannot add recognized content, whatever its value.
ANY = None

#: The options of each extraction provider, with the values that keep recognized
#: content out of the result, as far as the provider allows. A new option fails
#: until it is reviewed and added here. OCR of a scanned page is allowed: without
#: it there is no original text.
ACCEPTED: dict[type, dict[str, tuple[Any, ...] | None]] = {
    DoclingProvider: {
        "table_mode": ANY,
        "do_table_structure": ANY,
        "do_formula_enrichment": (False,),
        "images_scale": ANY,
        "pipeline": ("standard",),
        "vlm_engine": (),  # only the VLM pipeline has an engine
        **dict.fromkeys(_DOCLING_DISABLED_ENRICHMENTS, (False,)),
        # Reads the lines of a code listing in the PDF's own text; recognizes nothing.
        "code_lines": (CODE_LINES_VERSION,),
        # Names the characters of a symbol font by the PDF's own fonts; recognizes nothing.
        "symbol_fonts": (SYMBOL_FONTS_VERSION,),
    },
    MineruProvider: {
        "tier": ("basic",),  # the only one reviewed; it does recognize formulas
        "ocr_mode": ANY,
        "formula_enable": (False,),  # drops block-level LaTeX from the result
        "table_enable": ANY,
        "page_range": ANY,
        "start_page_id": ANY,
        "end_page_id": ANY,
        "inline_math_normalization": (INLINE_MATH_NORMALIZATION_VERSION,),
    },
}

#: Providers that transcribe the page with a model. The Toolbox publishes them,
#: and the core does not accept them before a plan (A11yDevs/acessilia#1262).
TRANSCRIBERS = {"nougat", "teleocr"}


def _published() -> dict[str, list[dict[str, Any]]]:
    """The provider entries of every published configuration, by file."""
    files = [*ROOT.glob("*.yaml"), *(ROOT / "deploy").rglob("*.yaml")]
    contents = {
        path.relative_to(ROOT).as_posix(): yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(files)
    }
    return {
        name: content["providers"]
        for name, content in contents.items()
        if isinstance(content, dict) and "providers" in content
    }


PUBLISHED = _published()
PROFILES = [
    pytest.param(entry, id=f"{name}:{entry['id']}")
    for name, entries in PUBLISHED.items()
    for entry in entries
    if EXTRACT in entry["capabilities"] and entry["id"] not in TRANSCRIBERS
]


def _refused(adapter: type, options: Mapping[str, Any]) -> list[str]:
    """What ``options`` sets that is not accepted before a plan."""
    accepted = ACCEPTED[adapter]
    return [
        f"{name}={value!r}"
        for name, value in options.items()
        if name not in accepted
        or (
            (values := accepted[name]) is not ANY
            and not any(type(value) is type(item) and value == item for item in values)
        )
    ]


def _adapter(entry: Mapping[str, Any], **config: Any) -> Any:
    merged = {**(entry.get("config") or {}), **config}
    return create_adapter(ProviderDescriptor.model_validate({**entry, "config": merged}))


def test_every_published_configuration_is_read() -> None:
    assert {
        "providers-config.yaml",
        "deploy/providers-config.default.yaml",
        "deploy/providers-config.music.yaml",
        "deploy/providers-config.nougat.yaml",
    } <= set(PUBLISHED)
    for name in ("providers-config.yaml", "deploy/providers-config.default.yaml"):
        extractors = {entry["id"] for entry in PUBLISHED[name] if EXTRACT in entry["capabilities"]}
        assert {"docling", "mineru"} <= extractors


@pytest.mark.parametrize("entry", PROFILES)
def test_a_published_extraction_profile_has_only_accepted_options(entry: dict[str, Any]) -> None:
    adapter = _adapter(entry)

    assert type(adapter) in ACCEPTED, "a new extraction provider: classify it here"
    assert _refused(type(adapter), entry.get("config") or {}) == []
    # With the adapter's defaults, which a request without parameters gets.
    assert _refused(type(adapter), adapter.effective_options()) == []


@pytest.mark.parametrize(
    ("adapter", "option", "value"),
    [
        (DoclingProvider, "do_formula_enrichment", True),
        (DoclingProvider, "do_formula_enrichment", "${FORMULAS:-false}"),
        (DoclingProvider, "pipeline", "vlm"),
        (DoclingProvider, "vlm_engine", "granitedocling"),
        (DoclingProvider, "do_picture_description", True),
        (DoclingProvider, "do_ocr", False),
        (MineruProvider, "formula_enable", True),
        (MineruProvider, "tier", "standard"),
        (MineruProvider, "backend", "hybrid-engine"),
    ],
)
def test_recognition_or_an_unclassified_option_is_refused(
    adapter: type, option: str, value: object
) -> None:
    assert _refused(adapter, {option: value}) == [f"{option}={value!r}"]


def test_every_option_docling_forwards_is_classified() -> None:
    assert set(ACCEPTED[DoclingProvider]) == {
        *_FORWARDABLE_PARAMS,
        *_DOCLING_DISABLED_ENRICHMENTS,
        "code_lines",  # the adapter's own step, not forwarded
        "symbol_fonts",  # idem
    }


def _published_adapter(provider: str, handler: Any) -> Any:
    entry = next(item for item in PUBLISHED["providers-config.yaml"] if item["id"] == provider)
    adapter = _adapter(entry)
    adapter._client = lambda timeout=None: httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://provider.test"
    )
    return adapter


def _extract(adapter: Any) -> Any:
    return adapter.execute(
        EXTRACT, b"%PDF-test", filename="sample.pdf", media_type="application/pdf"
    )


def test_docling_is_asked_not_to_recognize() -> None:
    """The options go in the request: the sidecar's own defaults decide nothing."""
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            bodies.append(request.read().decode("utf-8"))
        return test_docling_provider.convert_handler(request)

    configuration = _extract(_published_adapter("docling", handler)).configuration

    (body,) = bodies
    sent = dict(re.findall(r'name="(\w+)"\r\n\r\n(.*?)\r\n', body))
    assert sent["pipeline"] == "standard"
    for name in ("do_formula_enrichment", *_DOCLING_DISABLED_ENRICHMENTS):
        assert sent[name] == "false"
    # The result records what was sent.
    for name, value in sent.items():
        if name != "to_formats":
            recorded = configuration[name]
            assert value == (str(recorded).lower() if isinstance(recorded, bool) else recorded)


def test_mineru_returns_no_block_formula_and_marks_the_inline_one() -> None:
    """The sidecar's inline math is marked for the structural prose contract."""
    result = _extract(_published_adapter("mineru", test_mineru_provider.parse_handler))
    document = result.document

    (formula,) = document.formulas
    assert (formula.latex, formula.text) == (None, "")
    texts = [item.text for item, _level in document.iterate_items()]
    assert r"Use \(x^2\) and print(x) linked text" in texts
    assert result.configuration["inline_math_normalization"] == INLINE_MATH_NORMALIZATION_VERSION
    assert not any("E = mc^2" in (text or "") for text in texts)


@pytest.mark.parametrize(
    ("provider", "handler", "config"),
    [
        ("docling", test_docling_provider.convert_handler, {"table_mode": "fast"}),
        ("mineru", test_mineru_provider.parse_handler, {"ocr_mode": "txt"}),
    ],
)
def test_the_result_records_the_effective_options(provider, handler, config) -> None:
    """The caller of an installation reads there what its extraction ran with."""
    entry = next(item for item in PUBLISHED["providers-config.yaml"] if item["id"] == provider)
    adapter = _adapter(entry, **config)
    adapter._client = lambda timeout=None: httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://provider.test"
    )
    executor = CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
    )

    result = executor.execute(
        EXTRACT, b"%PDF-test", filename="sample.pdf", media_type="application/pdf"
    )

    effective = adapter.effective_options()
    assert config.items() <= effective.items()
    recorded = result.model_dump(mode="json")["document"]["extractor"]["configuration"]
    assert effective.items() <= recorded.items()
