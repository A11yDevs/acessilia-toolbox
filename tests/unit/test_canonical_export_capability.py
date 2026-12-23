"""``document.export.canonical@1``: TXT and HTML through the real executor and REST.

The gate itself is covered by ``test_canonical_export.py``. This module covers what
publishing it adds: labels, limits, references, cache identity and refusals.
"""

from __future__ import annotations

import importlib.util
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient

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


def test_large_exports_take_turns(store, monkeypatch):
    monkeypatch.setattr(docstruct_export, "LARGE_REQUEST_BYTES", 0)
    compose, guard, running, seen = export.compose_request, threading.Lock(), [0], []
    overlap = threading.Event()

    def recorded(request, **kwargs):
        with guard:
            running[0] += 1
            seen.append(running[0])
            if running[0] > 1:
                overlap.set()
        overlap.wait(0.05)
        try:
            return compose(request, **kwargs)
        finally:
            with guard:
                running[0] -= 1

    monkeypatch.setattr(docstruct_export, "compose_request", recorded)
    runner, payload = executor(store), body(request_for())
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: run(runner, payload), range(4)))
    assert seen == [1, 1, 1, 1]
    assert len({result.document["artifact"]["artifact_id"] for result in results}) == 1


def test_a_large_export_that_gets_no_turn_is_refused_and_a_small_one_runs(store, monkeypatch):
    descriptor = PROVIDERS.get("docstruct-export").model_copy(update={"timeout_seconds": 0.01})
    adapter = DocstructExportProvider(descriptor)
    payload = body(request_for())

    def validate():
        return adapter.validate_request(CAPABILITY, 1, payload, media_type="application/json")

    with docstruct_export._LARGE_TURN:
        validate()
        monkeypatch.setattr(docstruct_export, "LARGE_REQUEST_BYTES", 0)
        with pytest.raises(ProviderUnavailableError, match="retry later"):
            validate()
    # The wait before parsing is taken from the wait before rendering.
    with adapter._turn(1, 5.0) as remaining:
        assert 4.0 < remaining <= 5.0
        with pytest.raises(ProviderUnavailableError), adapter._turn(1, 0.0):
            pytest.fail("two large exports ran together")
    # A refusal inside the turn gives it back.
    with pytest.raises(export.CanonicalExportError):
        adapter.validate_request(CAPABILITY, 1, b"{}", media_type="application/json")
    assert not docstruct_export._LARGE_TURN.locked()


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
