"""``document.export.canonical@1``: TXT and HTML through the real executor and REST.

The gate itself is covered by ``test_canonical_export.py``. This module covers what
publishing it adds: labels, limits, references, cache identity and refusals.
"""

from __future__ import annotations

import importlib.util
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.doubtful_tables import DOUBTFUL_TABLES, width_warnings

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    PayloadTooLargeError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import canonical_export as export
from acessilia_toolbox.providers import create_adapter, docstruct_export
from acessilia_toolbox.providers.docstruct_export import CAPABILITY, DocstructExportProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "canonical_export" / "v1"
NEGATIVE = sorted((FIXTURES / "negative").glob("*.json"))
CAPABILITIES = CapabilityRegistry.from_directory(ROOT / "capabilities")
PROVIDERS = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
PT_LABELS = {
    "table_of_contents": "Sumário",
    "image_description": "Descrição da imagem",
    "table_region": "Tabela {number}",
}


class MemoryCache:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.entries[key] = value


def request_for(
    output_format: str = "txt", *, labels: object = None, name: str = "varied-request"
) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((FIXTURES / f"positive/{name}.json").read_text())
    value["format"] = value["authorization"]["profile"] = output_format
    if labels is not None:
        value["authorization"]["options"]["labels"] = labels
    return value


def body(value: dict[str, Any]) -> bytes:
    value["source"]["digest"] = export.digest(value["document"])
    return export.encode(value)


def executor(store: FilesystemArtifactStore | None, **kwargs: Any) -> CapabilityExecutor:
    return CapabilityExecutor(CAPABILITIES, PROVIDERS, create_adapter, store=store, **kwargs)


def run(runner: CapabilityExecutor, payload: bytes, **kwargs: Any):
    kwargs = {"filename": "apostila.json", "media_type": "application/json", **kwargs}
    return runner.execute(CAPABILITY, payload, **kwargs)


@pytest.fixture
def store(tmp_path: Path) -> FilesystemArtifactStore:
    return FilesystemArtifactStore(tmp_path / "store")


def stored_files(tmp_path: Path) -> list[Path]:
    return [path for path in (tmp_path / "store").rglob("*") if path.is_file()]


# --- Contract --------------------------------------------------------------------


def test_published_schemas_are_generated_and_describe_real_results(store):
    script = ROOT / "scripts" / "export_canonical_export_schemas.py"
    spec = importlib.util.spec_from_file_location("export_canonical_export_schemas", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content, f"{path} is stale"

    def schema(name: str) -> dict[str, Any]:
        value: dict[str, Any] = json.loads((ROOT / f"schemas/{name}@1.json").read_text())
        jsonschema.Draft202012Validator.check_schema(value)
        return value

    value = request_for("html", labels=PT_LABELS)
    result = run(executor(store), body(value)).document
    receipt = json.loads(store.get(result["receipt"]["artifact_id"]))
    jsonschema.validate(value, schema("canonical-export-request"))
    jsonschema.validate(receipt, schema("canonical-export-receipt"))
    jsonschema.validate(result, schema("canonical-export-result"))
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**result, "format": "txt"}, schema("canonical-export-result"))


# --- Results ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "output_format,media_type", [("txt", "text/plain"), ("html", "text/html")]
)
def test_file_and_receipt_are_stored_and_bound_to_the_request(store, output_format, media_type):
    value = request_for(output_format)
    payload = body(value)

    result = run(executor(store), payload)

    document = result.document
    assert document["source"] == value["source"]
    assert document["format"] == document["profile"] == output_format
    rendered = store.get(document["artifact"]["artifact_id"])
    receipt = store.get(document["receipt"]["artifact_id"])
    export.verify_composition(
        payload, receipt, rendered, expected_evidence_digest=document["receipt"]["artifact_id"]
    )
    assert document["artifact"]["media_type"] == media_type
    assert document["artifact"]["size_bytes"] == len(rendered)
    assert document["receipt"]["size_bytes"] == len(receipt)
    names = {ref.artifact_id: ref.filename for ref in result.artifacts}
    assert names[document["artifact"]["artifact_id"]] == f"apostila.{output_format}"
    assert names[document["receipt"]["artifact_id"]] == "apostila.receipt.json"


def test_txt_is_the_pinned_byte_oracle(store):
    document = run(executor(store), body(request_for("txt"))).document
    expected = (FIXTURES / "positive/varied-artifact.txt").read_bytes()
    assert store.get(document["artifact"]["artifact_id"]) == expected


@pytest.mark.parametrize("caption", ["Tabela 1. Chuva", "Tabela:Chuva"])
@pytest.mark.parametrize("language,row", [("pt-BR", "Linha 1"), ("en-US", "Row 1")])
def test_the_table_labels_of_a_txt_follow_the_language(store, language, row, caption):
    """The MP3 reads this text aloud (A11yDevs/acessilia#1310)."""
    value = request_for("txt")
    value["document"]["language"] = value["authorization"]["options"]["lang"] = language
    value["document"]["sections"][0]["blocks"] = [
        {
            "id": "rain",
            "type": "table",
            "table_ast": {
                "caption": caption,
                "header": [{"cells": [{"text": "Mês", "header": True}]}],
                "body": [{"cells": [{"text": "Janeiro"}]}],
            },
        }
    ]

    document = run(executor(store), body(value)).document

    lines = store.get(document["artifact"]["artifact_id"]).decode().splitlines()
    # The caption names itself, so it gets no second label.
    assert caption in lines
    assert f"{row}: Mês: Janeiro" in lines


def test_rest_accepts_the_request_inline_or_as_a_stored_artifact(store, monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "canonical-export-key")
    client = TestClient(
        create_app(CAPABILITIES, PROVIDERS, store=store),
        headers={"Authorization": "Bearer canonical-export-key"},
    )
    payload = body(request_for("html", labels=PT_LABELS))
    reference = store.put(payload, media_type="application/json", filename="r.json")
    url = f"/v1/capabilities/{CAPABILITY}:execute"

    inline = client.post(url, files={"file": ("r.json", payload, "application/json")})
    stored = client.post(url, data={"artifact_id": reference.artifact_id})

    assert inline.status_code == stored.status_code == 200, (inline.text, stored.text)
    assert inline.json()["document"] == stored.json()["document"]
    artifact_id = inline.json()["document"]["artifact"]["artifact_id"]
    download = client.get(f"/v1/artifacts/{artifact_id}")
    assert "Sumário" in download.content.decode("utf-8")


@pytest.mark.parametrize("block_type", ["note", "warning"])
def test_code_inside_a_callout_keeps_its_whitespace_and_dollars(store, block_type):
    code = "\tif a:\n\t\tb = '$x$  y'"
    documents = {}
    for output_format in ("txt", "html"):
        value = request_for(output_format)
        value["document"]["sections"][0]["blocks"].append(
            {
                "id": "callout-code",
                "type": block_type,
                "text": code,
                "metadata": {"content_type": "code"},
            }
        )
        document = run(executor(store), body(value)).document
        documents[output_format] = store.get(document["artifact"]["artifact_id"]).decode("utf-8")
    assert code in documents["txt"]
    escaped = code.replace("'", "&#x27;")
    assert f"<pre><code>{escaped}</code></pre></aside>" in documents["html"]


UNEVEN = {
    "id": "uneven",
    "type": "table",
    "table_ast": {
        "header": [{"cells": [{"text": "Product"}, {"text": "Price"}, {"text": "Amount"}]}],
        "body": [
            {"cells": [{"text": "pen"}, {"text": "10"}]},
            {"cells": [{"text": "ink"}, {"text": "20"}, {"text": "4"}, {"text": "extra"}]},
        ],
    },
}
FLAT_CODE = {"id": "flat", "type": "code", "text": "import os\nimport sys\nimport json"}


@pytest.mark.parametrize("output_format", ["txt", "html"])
@pytest.mark.parametrize(
    ("block", "finding", "words"),
    [
        (
            UNEVEN,
            "table_ast.{section_name} with inconsistent width in {block_id} (row {row_index})",
            ["Product", "Price", "Amount", "pen", "10", "ink", "20", "4", "extra"],
        ),
        (
            FLAT_CODE,
            "Inconsistent code indentation in {block_id}",
            ["import os", "import sys", "import json"],
        ),
    ],
    ids=["uneven-table", "flat-code"],
)
def test_content_that_looks_misread_is_exported_and_named_in_the_receipt(
    store, output_format, block, finding, words
):
    value = request_for(output_format)
    value["document"]["sections"][0]["blocks"].append(block)

    document = run(executor(store), body(value)).document

    text = store.get(document["artifact"]["artifact_id"]).decode("utf-8")
    assert [word for word in words if word not in text] == []
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    found = [item for item in receipt["warnings"] if item["message_id"] == finding]
    assert found and {item["parameters"]["block_id"] for item in found} == {block["id"]}


@pytest.mark.parametrize("output_format", ["txt", "html"])
@pytest.mark.parametrize("block,place,words", DOUBTFUL_TABLES, ids=["inferred-header", "span"])
def test_a_table_doubtful_under_its_header_is_exported_and_named_in_the_receipt(
    store, output_format, block, place, words
):
    value = request_for(output_format)
    value["document"]["sections"][0]["blocks"].append(block)

    document = run(executor(store), body(value)).document

    text = store.get(document["artifact"]["artifact_id"]).decode("utf-8")
    assert [word for word in words if word not in text] == []
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert (block["id"], *place) in width_warnings(receipt)


@pytest.mark.parametrize("output_format", ["txt", "html"])
def test_a_file_made_under_another_docstruct_is_not_reused(store, monkeypatch, output_format):
    runner = executor(store, cache=MemoryCache())
    installed = docstruct_export.version
    with monkeypatch.context() as old:
        old.setattr(
            docstruct_export,
            "version",
            lambda name: "0.6.7" if name == "acessilia-docstruct" else installed(name),
        )
        previous = run(runner, body(request_for(output_format)))
        assert run(runner, body(request_for(output_format))).provenance.cache_hit

    current = run(runner, body(request_for(output_format)))

    assert previous.provenance.model_versions["docstruct"] == "0.6.7"
    assert current.provenance.model_versions["docstruct"] == installed("acessilia-docstruct")
    assert not current.provenance.cache_hit


# --- Labels ----------------------------------------------------------------------


def test_html_labels_are_localized_and_recorded_in_the_receipt(store):
    value = request_for("html", labels=PT_LABELS)
    value["document"]["sections"][0]["blocks"].append(
        {"id": "img9", "type": "image", "alt_text": "Curto", "long_description": "Longa."}
    )
    document = run(executor(store), body(value)).document
    html = store.get(document["artifact"]["artifact_id"]).decode("utf-8")

    assert '<nav class="toc" aria-label="Sumário">' in html
    assert 'aria-label="Tabela 1"' in html
    assert "Descrição da imagem" in html
    assert "Contents" not in html and "Image description" not in html
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["authorization"]["options"]["labels"] == PT_LABELS


def test_omitted_labels_keep_the_docstruct_defaults_and_leave_no_null_in_the_receipt():
    composed = export.compose(body(request_for("html")))
    assert b'aria-label="Contents"' in composed.artifact
    assert json.loads(composed.receipt)["authorization"]["options"] == {"lang": "en"}


def test_substituted_labels_do_not_verify():
    composed = export.compose(body(request_for("html", labels=PT_LABELS)))
    other = body(request_for("html", labels={**PT_LABELS, "table_of_contents": "Índice"}))
    with pytest.raises(export.CanonicalBindingError):
        export.verify_composition(
            other,
            composed.receipt,
            composed.artifact,
            expected_evidence_digest=composed.evidence_digest,
        )


def test_label_markup_is_escaped():
    labels = {**PT_LABELS, "table_of_contents": '"><script>x</script>'}
    composed = export.compose(body(request_for("html", labels=labels)))
    assert b"<script>" not in composed.artifact


@pytest.mark.parametrize(
    "labels",
    [
        {**PT_LABELS, "table_region": "{number.__class__}"},
        {**PT_LABELS, "table_region": "{0}"},
        {**PT_LABELS, "table_region": "{number} {number}"},
        {**PT_LABELS, "table_of_contents": "  "},
        {**PT_LABELS, "table_of_contents": "x" * 257},
        {**PT_LABELS, "default_title": "Documento"},
        {"table_of_contents": "Sumário"},
    ],
)
def test_invalid_labels_are_refused(labels):
    with pytest.raises(export.CanonicalExportError, match="Unsupported canonical request"):
        export.parse_request(body(request_for("html", labels=labels)))


def test_null_labels_and_labels_for_another_format_are_refused():
    value = request_for("html")
    value["authorization"]["options"]["labels"] = None
    with pytest.raises(export.CanonicalExportError, match="Unsupported canonical request"):
        export.parse_request(body(value))
    with pytest.raises(export.CanonicalExportError, match="Unsupported canonical request"):
        export.parse_request(body(request_for("txt", labels=PT_LABELS)))


# --- Object markers ---------------------------------------------------------------

PT_MARKERS = {"image": "imagem", "table": "tabela", "math": "fórmula"}


def marked_request(output_format: str = "txt", **kwargs: Any) -> dict[str, Any]:
    value = request_for(output_format, **kwargs)
    value["authorization"]["options"]["object_markers"] = PT_MARKERS
    return value


@pytest.mark.parametrize("output_format", ["txt", "html"])
def test_each_object_is_between_its_markers(store, output_format):
    value = marked_request(output_format)
    kinds = [b["type"] for s in value["document"]["sections"] for b in s["blocks"]]

    document = run(executor(store), body(value)).document

    text = store.get(document["artifact"]["artifact_id"]).decode("utf-8")
    for kind, word in PT_MARKERS.items():
        assert kinds.count(kind) > 0
        assert text.count(f"[{word}]") == text.count(f"[/{word}]") == kinds.count(kind)
        assert text.index(f"[{word}]") < text.index(f"[/{word}]")
    receipt = json.loads(store.get(document["receipt"]["artifact_id"]))
    assert receipt["authorization"]["options"]["object_markers"] == PT_MARKERS
    assert "marker" not in json.dumps(receipt["normalized_document"])
    filtered, marked = receipt["transformations"]
    assert marked["algorithm"].startswith("docstruct.export.markers.wrap_object_markers@")
    assert marked["input_digest"] == filtered["output_digest"]
    assert marked["output_digest"] == receipt["renderer"]["input_digest"]
    for name, instance in (("request", value), ("receipt", receipt)):
        schema = json.loads((ROOT / f"schemas/canonical-export-{name}@1.json").read_text())
        jsonschema.validate(instance, schema)


def test_each_marker_is_next_to_its_object_in_every_section():
    """Two objects in a row and one in a child section, in the order they are read."""
    value = marked_request()
    section = value["document"]["sections"][0]
    section["blocks"] = [
        {"id": "i1", "type": "image", "alt_text": "Um"},
        {"id": "i2", "type": "image", "alt_text": "Dois"},
        {"id": "p", "type": "paragraph", "text": "Texto"},
    ]
    section["children"] = [
        {
            "id": "s2",
            "title": "Parte",
            "level": 2,
            "blocks": [{"id": "m", "type": "math", "text": "x"}],
            "children": [],
        }
    ]

    profiled, _ = export.prepare(export.parse_request(body(value)))

    parent = profiled["sections"][0]
    assert [block["id"] for block in parent["blocks"]] == [
        "i1-marker-open", "i1", "i1-marker-close",
        "i2-marker-open", "i2", "i2-marker-close", "p",
    ]
    assert [block.get("text") for block in parent["children"][0]["blocks"]] == [
        "[fórmula]", "x", "[/fórmula]",
    ]


@pytest.mark.parametrize("output_format", ["txt", "docx", "pdf_ua"])
def test_what_the_filter_leaves_behind_is_accepted_with_markers_too(output_format):
    """A link to a hidden block and a hidden heading level are no fault of the markers."""
    value = marked_request(output_format)
    value["document"]["sections"][0]["blocks"] = [
        {"id": "h2", "type": "heading", "level": 2, "text": "Dois", "verbosity": "technical"},
        {"id": "h3", "type": "heading", "level": 3, "text": "Três"},
        {"id": "p", "type": "paragraph", "text": "Ver nota", "metadata": {"ref": "#note"}},
        {"id": "q", "type": "paragraph", "text": "Ver imagem", "metadata": {"ref": "#i"}},
        {"id": "i", "type": "image", "alt_text": "Visível"},
        {"id": "note", "type": "paragraph", "text": "Nota", "verbosity": "technical"},
    ]

    profiled, evidence = export.prepare(export.parse_request(body(value)))

    left = {item[0] for item in export.audit_canonical_document(profiled)["BLOCKER"]}
    assert len(left) == 2  # The document does exercise both faults.
    assert len(evidence["transformations"]) == 2


def test_an_object_the_profile_leaves_out_has_no_markers():
    value = marked_request()
    value["document"]["sections"][0]["blocks"].append(
        {"id": "hidden", "type": "image", "alt_text": "Oculta", "verbosity": "technical"}
    )

    composed = export.compose(body(value))

    assert b"Oculta" not in composed.artifact
    assert composed.artifact == export.compose(body(marked_request())).artifact


def test_omitted_markers_change_neither_the_file_nor_the_receipt():
    composed = export.compose(body(request_for()))
    assert composed.artifact == (FIXTURES / "positive/varied-artifact.txt").read_bytes()
    receipt = json.loads(composed.receipt)
    assert len(receipt["transformations"]) == 1
    assert "object_markers" not in receipt["authorization"]["options"]


def test_substituted_markers_do_not_verify():
    composed = export.compose(body(marked_request()))
    other = marked_request()
    other["authorization"]["options"]["object_markers"] = {**PT_MARKERS, "image": "figura"}
    with pytest.raises(export.CanonicalBindingError):
        export.verify_composition(
            body(other),
            composed.receipt,
            composed.artifact,
            expected_evidence_digest=composed.evidence_digest,
        )


def test_a_marker_that_would_repeat_an_id_is_refused():
    value = marked_request()
    blocks = value["document"]["sections"][0]["blocks"]
    image = next(block["id"] for block in blocks if block["type"] == "image")
    blocks.append({"id": f"{image}-marker-open", "type": "paragraph", "text": "[imagem]"})
    with pytest.raises(export.CanonicalAuditError):
        export.compose(body(value))


@pytest.mark.parametrize(
    "markers",
    [
        None,
        {"image": "imagem"},
        {**PT_MARKERS, "code": "código"},
        {**PT_MARKERS, "image": " "},
        {**PT_MARKERS, "image": "[imagem"},
    ],
)
def test_invalid_markers_are_refused(markers):
    assert not accepted(markers)


def accepted(markers: object) -> bool:
    """Whether the markers are valid, once the four schemas and the DTO agree."""
    value = request_for()
    value["authorization"]["options"]["object_markers"] = markers
    answers = set()
    for path in sorted((ROOT / "schemas").glob("canonical-export-re[qc]*@?.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        definition = {"$ref": "#/$defs/ObjectMarkers", "$defs": schema["$defs"]}
        answers.add(jsonschema.Draft202012Validator(definition).is_valid(markers))
    try:
        export.parse_request(body(value))
        answers.add(True)
    except export.CanonicalExportError:
        answers.add(False)
    assert len(answers) == 1, "the schemas and the DTO disagree"
    return answers.pop()


@pytest.mark.parametrize(
    "word",
    [
        "", " ", "   ", "[imagem", "$x$", "R$", r"\(x\)", "ima\\gem", "x" * 65,
        "ima\x00gem", "ima\tgem", "ima\x85gem", "ima\xa0gem", "ima\u200bgem", "ima\u2028gem",
        "ima\u2029gem", "ima\u202egem", "ima\u3000gem", "\ufeffimagem", "ima\uffffgem",
        "imagem\n", "imagem\r", "imagem\r\n", "\nimagem", "ima\ngem",
    ],
)
def test_a_word_that_is_not_plain_text_is_refused(word):
    assert not accepted({**PT_MARKERS, "image": word})


@pytest.mark.parametrize(
    "word", ["imagem", "fórmula", "fo\u0301rmula", "image 1", "d'image", "図", "x" * 64]
)
def test_a_plain_word_is_accepted_and_printed_as_it_is(word):
    markers = {**PT_MARKERS, "image": word}
    assert accepted(markers)
    value = marked_request()
    value["authorization"]["options"]["object_markers"] = markers
    assert f"[{word}]" in export.compose(body(value)).artifact.decode("utf-8")


# --- Refusals leave nothing behind -----------------------------------------------


@pytest.mark.parametrize("output_format", ["txt", "html"])
@pytest.mark.parametrize("path", NEGATIVE, ids=lambda path: path.stem)
def test_an_invalid_document_is_refused_before_any_file(store, tmp_path, path, output_format):
    case = json.loads(path.read_text())
    value = case["request"]
    value["format"] = value["authorization"]["profile"] = output_format
    cache = MemoryCache()
    with pytest.raises(export.CanonicalExportError) as caught:
        run(executor(store, cache=cache), body(value))
    assert caught.value.code == case["error"]["code"]
    assert stored_files(tmp_path) == [] and cache.entries == {}


@pytest.mark.parametrize("output_format", ["docx", "pdf_ua"])
def test_binary_formats_are_not_served(store, tmp_path, output_format):
    with pytest.raises(InvalidInputError) as caught:
        run(executor(store), body(request_for(output_format)))
    assert caught.value.details["reason"] == "format_not_served"
    assert stored_files(tmp_path) == []


def test_transport_errors_are_typed(store):
    payload = body(request_for())
    with pytest.raises(InvalidInputError) as caught:
        run(executor(store), payload, parameters={"lang": "pt-BR"})
    assert caught.value.details["reason"] == "parameters_not_accepted"
    adapter = create_adapter(PROVIDERS.get("docstruct-export"))
    assert isinstance(adapter, DocstructExportProvider)
    with pytest.raises(UnsupportedMediaTypeError):
        adapter.execute(CAPABILITY, payload, filename="r.txt", media_type="text/plain")
    with pytest.raises(ProviderExecutionError):
        adapter.execute(
            CAPABILITY,
            payload,
            filename="r.json",
            media_type="application/json",
            capability_version=2,
        )


def test_the_capability_needs_an_artifact_store():
    with pytest.raises(ConfigurationError):
        run(executor(None), body(request_for()))


def test_cancellation_during_rendering_publishes_nothing(store, tmp_path, monkeypatch):
    class Operation:
        operation_id = "op-12a"
        cancel_requested = False

    operation = Operation()
    original = docstruct_export.compose_request

    def compose_then_cancel(request):
        operation.cancel_requested = True
        return original(request)

    monkeypatch.setattr(docstruct_export, "compose_request", compose_then_cancel)
    cache = MemoryCache()
    with pytest.raises(OperationCancelledError):
        run(executor(store, cache=cache), body(request_for()), operation=operation)
    assert stored_files(tmp_path) == [] and cache.entries == {}


def test_failure_and_overrun_are_typed_and_publish_nothing(store, tmp_path, monkeypatch):
    def broken(request):
        raise RuntimeError("PRIVATE_CANARY")

    with monkeypatch.context() as patch:
        patch.setattr(docstruct_export, "compose_request", broken)
        with pytest.raises(ProviderExecutionError) as caught:
            run(executor(store), body(request_for()))
    assert "PRIVATE_CANARY" not in str(caught.value.to_payload())

    descriptor = PROVIDERS.get("docstruct-export").model_copy(update={"timeout_seconds": 1e-9})
    slow = CapabilityExecutor(
        CAPABILITIES, ProviderRegistry([descriptor]), create_adapter, store=store
    )
    with pytest.raises(ProviderTimeoutError):
        run(slow, body(request_for()))
    assert stored_files(tmp_path) == []


@pytest.mark.parametrize(
    "stopped_by,written",
    [("storage", 0), ("storage", 1), ("storage", 2), ("cancel", 1), ("cancel", 2), ("cancel", 3)],
)
def test_an_interrupted_publication_delivers_and_caches_nothing(
    store, monkeypatch, stopped_by, written
):
    """Writes already made stay, unreferenced; a repeated request completes."""

    class Operation:
        operation_id = "op-12a"
        cancel_requested = False

    operation = Operation()
    original = store.put
    kept = []

    def put(payload, **kwargs):
        if stopped_by == "storage" and len(kept) == written:
            raise ProviderUnavailableError("storage is down")
        kept.append(original(payload, **kwargs))
        operation.cancel_requested = stopped_by == "cancel" and len(kept) == written
        return kept[-1]

    cache = MemoryCache()
    expected = ProviderUnavailableError if stopped_by == "storage" else OperationCancelledError
    with monkeypatch.context() as patch:
        patch.setattr(store, "put", put)
        with pytest.raises(expected):
            run(executor(store, cache=cache), body(request_for()), operation=operation)
    assert len(kept) == written and cache.entries == {}
    assert all(store.get(ref.artifact_id) for ref in kept)

    result = run(executor(store, cache=cache), body(request_for()))
    assert not result.provenance.cache_hit
    for name in ("artifact", "receipt"):
        assert store.get(result.document[name]["artifact_id"])


# --- Limits ----------------------------------------------------------------------


def test_a_document_with_embedded_pictures_over_the_old_limit_is_exported(store):
    value = request_for("html")
    source = "data:image/png;base64," + "A" * (5 * 1024 * 1024)
    value["document"]["sections"][0]["blocks"].append(
        {"id": "big", "type": "image", "alt_text": "Figura", "metadata": {"src": source}}
    )
    document = run(executor(store), body(value)).document
    assert source.encode() in store.get(document["artifact"]["artifact_id"])


def test_the_published_ceiling_is_the_composition_limit(store):
    assert DocstructExportProvider.pre_cache_input_ceiling == {(CAPABILITY, 1): export.MAX_BYTES}
    with pytest.raises(PayloadTooLargeError) as caught:
        run(executor(store), b" " * (export.MAX_BYTES + 1))
    assert caught.value.details["max_bytes"] == export.MAX_BYTES


def test_a_request_over_the_previous_ceiling_is_exported(store):
    """33 MiB: 50 clean scanned pages embedded as PNG take 58 MiB."""
    value = request_for("txt")
    source = "data:image/png;base64," + "A" * (33 * 1024 * 1024)
    value["document"]["sections"][0]["blocks"].append(
        {"id": "big", "type": "image", "alt_text": "Figura", "metadata": {"src": source}}
    )
    document = run(executor(store), body(value)).document
    assert document["receipt"]["size_bytes"] > 33 * 1024 * 1024


class SlowStore(FilesystemArtifactStore):
    """Counts the exports between the parse of their body and their last write."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.guard, self.inside, self.seen = threading.Lock(), 0, []

    def entered(self) -> None:
        with self.guard:
            self.inside += 1
            self.seen.append(self.inside)

    def put(self, payload: bytes, **kwargs: Any):
        # Long enough for another export to overlap if nothing held it back.
        threading.Event().wait(0.05)
        ref = super().put(payload, **kwargs)
        if kwargs.get("media_type") == "application/json":  # the receipt is the last one
            with self.guard:
                self.inside -= 1
        return ref


def large_requests(monkeypatch) -> None:
    monkeypatch.setattr(docstruct_export, "LARGE_REQUEST_BYTES", 0)


def distinct(number: int) -> bytes:
    value = request_for("html")
    value["document"]["title"] = f"Document {number}"
    return body(value)


@pytest.mark.parametrize("large", [True, False])
def test_a_large_export_keeps_its_turn_from_the_parse_until_it_is_stored(
    tmp_path, monkeypatch, large
):
    if large:
        large_requests(monkeypatch)
    store, parse = SlowStore(tmp_path / "store"), docstruct_export.parse_request

    def parsed(payload):
        store.entered()
        return parse(payload)

    monkeypatch.setattr(docstruct_export, "parse_request", parsed)
    runner = executor(store)
    with ThreadPoolExecutor(4) as pool:
        results = list(
            pool.map(lambda n: run(runner, distinct(n), no_cache=True), range(4))
        )
    assert len({result.document["artifact"]["artifact_id"] for result in results}) == 4
    # The small ones do overlap, so the count can tell the difference.
    assert (max(store.seen) == 1) is large


def test_the_turn_ends_on_a_cache_hit_and_on_every_failure(store, monkeypatch):
    large_requests(monkeypatch)
    turn = docstruct_export._LARGE_TURN
    cache = MemoryCache()
    runner = executor(store, cache=cache)
    assert not run(runner, distinct(1)).provenance.cache_hit
    assert not turn.locked()
    assert run(runner, distinct(1)).provenance.cache_hit
    assert not turn.locked()

    with pytest.raises(export.CanonicalExportError):
        run(runner, b"{}")
    assert not turn.locked()

    def broken(*_args, **_kwargs):
        assert turn.locked()
        raise OSError("disk full")

    monkeypatch.setattr(store, "put", broken)
    with pytest.raises(OSError, match="disk full"):
        run(runner, distinct(2))
    assert not turn.locked()


def test_a_large_export_that_gets_no_turn_is_refused_and_a_small_one_runs(store, monkeypatch):
    descriptor = PROVIDERS.get("docstruct-export").model_copy(update={"timeout_seconds": 0.01})
    runner = CapabilityExecutor(
        CAPABILITIES, PROVIDERS, lambda _: DocstructExportProvider(descriptor), store=store
    )
    monkeypatch.setattr(
        docstruct_export, "parse_request", lambda _: pytest.fail("parsed without a turn")
    )
    with docstruct_export._LARGE_TURN:
        with monkeypatch.context() as patch:
            large_requests(patch)
            with pytest.raises(ProviderUnavailableError, match="retry later"):
                run(runner, distinct(1))
        monkeypatch.undo()
        assert run(executor(store), distinct(1)).status == "succeeded"


def test_a_cancellation_ends_the_wait_for_a_turn(store, monkeypatch):
    large_requests(monkeypatch)
    operation = Operation("op", "task", None, CAPABILITY)
    with docstruct_export._LARGE_TURN, ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(run, executor(store), distinct(1), operation=operation)
        with pytest.raises(FutureTimeoutError):
            waiting.result(0.1)
        operation.cancel_event.set()
        with pytest.raises(OperationCancelledError):
            waiting.result(5)


def test_a_request_over_the_ceiling_is_refused_without_a_turn(store):
    with docstruct_export._LARGE_TURN, pytest.raises(PayloadTooLargeError):
        run(executor(store), b" " * (export.MAX_BYTES + 1))


# --- Cache identity --------------------------------------------------------------


def test_cache_hit_returns_the_same_references(store):
    runner = executor(store, cache=MemoryCache())
    payload = body(request_for("html", labels=PT_LABELS))
    first, second = run(runner, payload), run(runner, payload)
    assert not first.provenance.cache_hit and second.provenance.cache_hit
    assert second.document == first.document


@pytest.mark.parametrize("package", ["jsonschema", "acessilia-docstruct"])
def test_a_version_the_receipt_records_changes_the_cache_identity(monkeypatch, package):
    adapter = create_adapter(PROVIDERS.get("docstruct-export"))
    before = adapter.versions()
    original = docstruct_export.version
    monkeypatch.setattr(
        docstruct_export, "version", lambda name: "9.9" if name == package else original(name)
    )
    assert adapter.versions() != before
    assert adapter.health().healthy is (package == "jsonschema")
