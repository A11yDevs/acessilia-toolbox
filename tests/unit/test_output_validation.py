"""Published-document validation, privacy, rollout and fresh/cache boundaries."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from tests.unit.test_catalogue_consistency import providers as providers
from tests.unit.test_executor import DictCache
from tests.unit.test_executor import descriptor as descriptor
from tests.unit.test_executor import executor as executor
from tests.unit.test_executor import provider as provider
from tests.unit.test_executor import run as execute
from tests.unit.test_executor_characterization import executor_for, manifest_for

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    OperationCancelledError,
    ProviderOutputInvalidError,
    ToolboxError,
)
from acessilia_toolbox.core.normalization.extraction import BinaryOutput
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

ROOT = Path(__file__).resolve().parents[2]


def test_normalized_structural_document_passes_before_publication(executor):
    result = execute(executor)
    assert result.document["elements"]
    assert executor.output_validation.snapshot()["points"][0]["outcome"] == "valid"


@pytest.mark.parametrize("mode", ["observe", "enforce"])
@pytest.mark.parametrize("by_reference", [False, True])
def test_invalid_fresh_output_observes_or_refuses_before_any_publication(
    descriptor, provider, mode, by_reference, caplog, tmp_path,
):
    invalid = {"PRIVATE": "secret-provider-value"}
    original = provider.execute
    provider.execute = lambda *args, **kwargs: replace(
        original(*args, **kwargs), document=invalid,
        outputs=(BinaryOutput(b"supplement", "application/octet-stream", "supplement.bin"),),
    )
    store = Mock(wraps=FilesystemArtifactStore(tmp_path), spec=FilesystemArtifactStore)
    cache = DictCache()
    checker = OutputValidator(mode=mode)
    runtime = executor_for(
        manifest_for(output={"schema": "artifact/structured-document@1",
                             "by_reference": by_reference}),
        provider, descriptor=descriptor, store=store, cache=cache,
    )
    runtime.output_validation = checker
    if mode == "enforce":
        with pytest.raises(ProviderOutputInvalidError) as caught:
            execute(runtime)
        assert caught.value.http_status == 502
        assert caught.value.details["schema"] == "artifact/structured-document@1"
        assert caught.value.details["source"] == "fresh"
        assert "PRIVATE" not in str(caught.value.to_payload())
        store.put.assert_not_called()
        assert cache.data == {}
    else:
        assert execute(runtime).document == invalid
        assert store.put.call_count == 2
        assert len(cache.data) == 1
    assert "PRIVATE" not in caplog.text and "secret-provider-value" not in caplog.text
    [point] = checker.snapshot()["points"]
    assert point["outcome"] == "invalid" and point["count"] == 1


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_invalid_restored_document_is_checked_without_reexecution_or_cache_write(
    executor, provider, mode,
):
    cache = DictCache()
    executor._cache = cache
    result = execute(executor)
    entry = cache.data[result.provenance.cache_key]
    entry["document"] = {"PRIVATE": "secret"}
    before = deepcopy(cache.data)
    executor.output_validation = OutputValidator(mode=mode)
    if mode == "enforce":
        with pytest.raises(ProviderOutputInvalidError) as caught:
            execute(executor)
        assert caught.value.details["source"] == "cache"
    else:
        restored = execute(executor)
        assert restored.provenance.cache_hit and restored.document == entry["document"]
    assert cache.data == before
    assert len(provider.calls) == 1


@pytest.mark.parametrize("ref", ["artifact/binary@1", "artifact/pandoc-ast@1"])
def test_explicit_descriptor_external_exemptions_are_counted_without_claiming_validation(ref):
    checker = OutputValidator(mode="enforce")
    checker.check(manifest_for(output={"schema": ref}), "provider", {}, source="fresh")
    assert checker.snapshot()["points"][0]["outcome"] == "exempt"


@pytest.mark.parametrize("contents", [None, "not JSON", "[]", "{}",
    '{"$schema":123,"type":"object"}',
    '{"$schema":"https://json-schema.org/draft/2020-12/schema###"}',
    '{"$schema":"http://json-schema.org/draft-07/schema#","default":NaN}',
    '{"$schema":"http://json-schema.org/draft-07/schema#","type":"object","type":"array"}',
    '{"$schema":"unknown-private-draft","type":"object"}',
    '{"$schema":"http://json-schema.org/draft-07/schema#","type":123}'])
def test_missing_malformed_or_unknown_draft_schema_is_configuration_not_provider_failure(
    tmp_path, contents, provider,
):
    if contents is not None:
        (tmp_path / "test-output@1.json").write_text(contents)
    checker = OutputValidator(mode="observe", schemas_dir=tmp_path)
    runtime = executor_for(manifest_for(output={"schema": "artifact/test-output@1"}), provider)
    runtime.output_validation = checker
    with pytest.raises(ConfigurationError) as caught:
        execute(runtime)
    assert caught.value.details["schema"] == "artifact/test-output@1"
    assert not provider.calls
    assert checker.snapshot()["points"][0]["outcome"] == "schema_error"


@pytest.mark.parametrize("draft", ["http://json-schema.org/draft-07/schema#",
                                   "https://json-schema.org/draft/2020-12/schema"])
def test_declared_draft_and_local_references_are_used(tmp_path, draft):
    import json

    schema = {"$schema": draft, "type": "object", "definitions": {"value": {"const": 7}},
              "properties": {"x": {"$ref": "#/definitions/value"}}}
    (tmp_path / "test-output@1.json").write_text(json.dumps(schema))
    checker = OutputValidator(mode="enforce", schemas_dir=tmp_path)
    manifest = manifest_for(output={"schema": "artifact/test-output@1"})
    checker.check(manifest, "provider", {"x": 7}, source="fresh")
    with pytest.raises(ProviderOutputInvalidError):
        checker.check(manifest, "provider", {"x": 8}, source="fresh")


@pytest.mark.parametrize("reference", ["https://PRIVATE.invalid/schema", "#"])
def test_unresolvable_or_recursive_schema_is_configuration_not_provider_failure(
    tmp_path, reference,
):
    import json

    (tmp_path / "test-output@1.json").write_text(
        json.dumps({"$schema": "http://json-schema.org/draft-07/schema#", "$ref": reference}),
    )
    checker = OutputValidator(schemas_dir=tmp_path)
    with pytest.raises(ConfigurationError) as caught:
        checker.check(manifest_for(output={"schema": "artifact/test-output@1"}),
                      "provider", {}, source="fresh")
    assert "PRIVATE" not in str(caught.value.to_payload())


def test_all_shipped_output_schemas_are_prepared_or_explicitly_exempt():
    checker = OutputValidator(mode="enforce")
    for manifest in CapabilityRegistry.from_directory(ROOT / "capabilities").manifests():
        checker.prepare(manifest, "catalogue")


def test_observe_is_the_deployment_default_and_unknown_modes_fail(monkeypatch):
    monkeypatch.delenv("TOOLBOX_OUTPUT_VALIDATION")
    assert OutputValidator().mode == "observe"
    with pytest.raises(ConfigurationError):
        OutputValidator(mode="disabled")


@pytest.mark.parametrize("no_cache", [False, True])
def test_cached_normalization_counts_use_existing_dto_invariants(monkeypatch, no_cache):
    from tests.unit.test_text_normalization import executor as normalization_executor
    from tests.unit.test_text_normalization import payload

    from acessilia_toolbox.providers.docstruct_text import CAPABILITY, DocstructTextProvider

    calls = []
    # The executor runs a validating adapter through execute_validated.
    original = DocstructTextProvider.execute_validated

    def observe(self, request):
        calls.append(True)
        return original(self, request)

    monkeypatch.setattr(DocstructTextProvider, "execute_validated", observe)
    cache = DictCache()
    runtime = normalization_executor(cache=cache)
    request = {"filename": "batch.json", "media_type": "application/json"}
    first = runtime.execute(CAPABILITY, payload(), **request)
    entry = cache.data[first.provenance.cache_key]
    entry["document"]["processed_count"] = 2  # JSON Schema-valid, DTO-inconsistent.
    before = deepcopy(cache.data)
    if no_cache:
        result = runtime.execute(CAPABILITY, payload(), no_cache=True, **request)
        assert result.document["processed_count"] == 1
        assert len(calls) == 2
    else:
        with pytest.raises(ProviderOutputInvalidError) as caught:
            runtime.execute(CAPABILITY, payload(), **request)
        assert caught.value.details["source"] == "cache"
        assert caught.value.details["validator"] == "semantic"
        assert cache.data == before and len(calls) == 1


@pytest.mark.parametrize("mode", ["observe", "enforce"])
@pytest.mark.parametrize("unplaceable", [False, True])
def test_real_ocr_adapter_preserves_text_and_never_invents_coordinates(mode, unplaceable):
    import httpx
    from tests.unit.test_docling_ocr_provider import SAMPLE_RESPONSE, json_handler, provider_with

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.core.provider import ProviderRegistry

    response = deepcopy(SAMPLE_RESPONSE)
    if unplaceable:
        content = response["document"]["json_content"]
        content["pages"] = {}
        for item in content["texts"]:
            item["prov"] = []
    adapter = provider_with(json_handler(response))
    inner_handler = json_handler(response)

    def handler(request: httpx.Request) -> httpx.Response:
        # The capability manifest requires docling-ocr 1.37+; the shared
        # fixture's own /version mock (1.32.0) predates that constraint.
        if request.url.path == "/version":
            return httpx.Response(200, json={"docling-serve": "1.37.0"})
        return inner_handler(request)

    adapter._client = lambda timeout=None: httpx.Client(
        transport=httpx.MockTransport(handler), base_url=adapter.base_url,
    )
    runtime = CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([adapter.descriptor]), lambda _: adapter,
        output_validation=OutputValidator(mode=mode),
    )
    if mode == "enforce" and unplaceable:
        with pytest.raises(ProviderOutputInvalidError):
            runtime.execute("document.ocr", b"png", filename="page.png", media_type="image/png")
    else:
        result = runtime.execute(
            "document.ocr", b"png", filename="page.png", media_type="image/png",
        )
        assert result.document["items"][0]["text"] == "Este é um texto de teste em português."
        assert all(len(item["bbox"]) == (0 if unplaceable else 4)
                   for item in result.document["items"])


@pytest.mark.parametrize("mode", ["observe", "enforce"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), "\ud800", {1, 2}])
def test_unserializable_output_is_a_controlled_failure_even_in_observe(mode, value, caplog):
    checker = OutputValidator(mode=mode)
    expected = ProviderOutputInvalidError if mode == "enforce" else ToolboxError
    with pytest.raises(expected) as caught:
        checker.check(manifest_for(), "provider", {"PRIVATE": value}, source="fresh")
    assert caught.value.details["validator"] == "json"
    assert caught.value.http_status == (502 if mode == "enforce" else 500)
    assert "PRIVATE" not in str(caught.value.to_payload()) and "PRIVATE" not in caplog.text


@pytest.mark.parametrize("source", ["fresh", "cache"])
def test_cancellation_observed_during_validation_precedes_the_output_refusal(monkeypatch, source):
    operation = Operation("operation", "task", None, "document.structure.extract")
    checker = OutputValidator(mode="enforce")
    original = checker._record

    def cancel(*args):
        original(*args)
        operation.cancel_event.set()

    monkeypatch.setattr(checker, "_record", cancel)
    with pytest.raises(OperationCancelledError):
        checker.check(manifest_for(), "provider", {}, source=source, operation=operation)


@pytest.mark.parametrize("provider_id", ["rapid-latex-ocr", "pp-formulanet", "docling-math"])
def test_real_math_adapters_use_the_shared_catalogue_payloads_through_the_executor(
    providers, provider_id,
):
    import httpx
    from tests.fixtures.math_recognition import math_sidecar_payloads

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.core.provider import ProviderRegistry
    from acessilia_toolbox.providers import create_adapter

    # The published latex@1 contract: math.recognize@2 publishes its own result
    # schema and is bound to a single provider (#1131).
    manifest = CapabilityRegistry.from_directory(ROOT / "capabilities").get(
        "math.recognize", 1
    )
    descriptor = providers.get(provider_id)
    adapter = create_adapter(descriptor)
    data = math_sidecar_payloads()[provider_id]

    def handler(request):
        # Satisfies every provider's manifest constraint (0.1+, 1.32+, 1.0+).
        return httpx.Response(200, json={"version": "2.0.0"} if
                              request.url.path == "/version" else data)

    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(
        transport=transport, base_url=adapter.base_url,
    )
    runtime = CapabilityExecutor(
        CapabilityRegistry([manifest]), ProviderRegistry([descriptor]), lambda _: adapter,
    )
    result = runtime.execute(
        "math.recognize", b"png", filename="formula.png", media_type="image/png",
        capability_version=1,
    )
    assert result.document["latex"]
    assert runtime.output_validation.snapshot()["points"][0]["outcome"] == "valid"


def test_private_object_keys_are_redacted_in_public_failure_paths(tmp_path, caplog):
    (tmp_path / "custom@1.json").write_text(
        '{"$schema":"http://json-schema.org/draft-07/schema#","type":"object",'
        '"additionalProperties":{"type":"integer"}}',
    )
    checker = OutputValidator(mode="enforce", schemas_dir=tmp_path)
    with pytest.raises(ProviderOutputInvalidError) as caught:
        checker.check(manifest_for(output={"schema": "artifact/custom@1"}), "provider",
                      {"PRIVATE-key": "PRIVATE-value"}, source="cache")
    assert caught.value.details["path"] == "/*"
    assert "PRIVATE" not in str(caught.value.to_payload()) and "PRIVATE" not in caplog.text


def test_concurrent_checks_keep_exact_bounded_metric_counts():
    from concurrent.futures import ThreadPoolExecutor

    checker = OutputValidator(mode="enforce")
    manifest = manifest_for(output={"schema": "artifact/latex@1"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: checker.check(manifest, "provider", {"latex": "x"}, source="fresh"),
                      range(40)))
    [point] = checker.snapshot()["points"]
    assert point["outcome"] == "valid" and point["count"] == 40


def test_validation_returns_the_published_json_snapshot_without_mutating_the_provider(tmp_path):
    (tmp_path / "custom@1.json").write_text(
        '{"$schema":"http://json-schema.org/draft-07/schema#","type":"object",'
        '"properties":{"items":{"type":"array","items":{"type":"integer"}}}}',
    )
    document = {"items": (1, 2)}  # Its valid published JSON uses an array.
    checked = OutputValidator(mode="enforce", schemas_dir=tmp_path).check(
        manifest_for(output={"schema": "artifact/custom@1"}), "provider", document, source="fresh",
    )
    assert document == {"items": (1, 2)}
    assert checked.document == {"items": [1, 2]}
    assert checked.serialized == b'{"items": [1, 2]}'


def test_validated_snapshot_does_not_alias_provider_or_cache_documents():
    original = {"latex": "x", "bbox": [1, 2, 3, 4]}
    checker = OutputValidator(mode="enforce")
    checked = checker.check(manifest_for(output={"schema": "artifact/latex@1"}),
                            "provider", original, source="cache")
    original["bbox"].append(5)
    assert checked.document["bbox"] == [1, 2, 3, 4]


def test_ambiguous_keys_created_during_json_encoding_are_not_silently_accepted():
    with pytest.raises(ProviderOutputInvalidError):
        OutputValidator(mode="enforce").check(
            manifest_for(), "provider", {1: "one", "1": "another"}, source="fresh",
        )
