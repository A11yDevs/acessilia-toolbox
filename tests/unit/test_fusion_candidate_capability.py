"""The fusion-candidate@1 composition, published as ``document.fusion.candidate@1``.

``acessilia_toolbox.operations.fusion_candidate`` (merged in
A11yDevs/acessilia-toolbox#266) is unchanged and already has its own direct
unit tests (``tests/unit/test_fusion_candidate.py``) against the
``tests/fixtures/fusion_candidate`` corpus. This module covers the new
capability/provider/contract registration this PR adds on top of it:
manifest validation, discovery, registration, successful composition through
the real executor, typed-error propagation, and the no-adoption contract
shape.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import jsonschema
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ToolboxError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations import fusion_candidate as fcand
from acessilia_toolbox.providers import ADAPTERS, create_adapter
from acessilia_toolbox.providers.docstruct_fusion import CAPABILITY, DocstructFusionProvider

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "fusion_candidate"
POSITIVE = json.loads((FIXTURES / "positive.json").read_text())["cases"]


def descriptor() -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        CAPABILITY, "docstruct-fusion"
    )


def request_for(case: dict) -> dict:
    bound = {"primary": case["primary"], "secondary": case["secondary"]}
    return {
        "contract": fcand.CONTRACT,
        "context": {
            "document_id": "fixture-document",
            "revision": "r1",
            "mode": case["mode"],
            "strategy": case["strategy"],
            "input_digest": fcand.digest(bound),
        },
        "primary": copy.deepcopy(case["primary"]),
        "secondary": copy.deepcopy(case["secondary"]),
    }


def payload_for(case: dict) -> bytes:
    return fcand.encode(request_for(case))


def execute(data: bytes, **kwargs):
    return DocstructFusionProvider(descriptor()).execute(
        CAPABILITY, data, filename="fusion.json", media_type="application/json", **kwargs
    )


def executor(*, provider=None, **kwargs) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([provider or descriptor()]),
        create_adapter,
        **kwargs,
    )


# --- Manifest -----------------------------------------------------------


def test_manifest_declares_the_minimal_json_contract_and_no_adoption_semantics():
    manifest = CapabilityRegistry.from_directory(ROOT / "capabilities").get(CAPABILITY)
    assert manifest.id == CAPABILITY
    assert manifest.version == 1
    assert manifest.input.schema_ref == "artifact/fusion-candidate-request@1"
    assert manifest.output.schema_ref == "artifact/fusion-candidate-result@1"
    assert manifest.input.media_types == ["application/json"]
    assert manifest.output.media_types == ["application/json"]
    assert manifest.output.by_reference is False
    assert (manifest.execution.deterministic, manifest.execution.idempotent,
            manifest.execution.cacheable) == (True, True, True)
    assert [b.id for b in manifest.providers] == ["docstruct-fusion"]
    assert "never adopted" in manifest.description.lower()


def test_schemas_are_generated_from_the_fusion_request_dto_and_validate_the_fixtures():
    script = ROOT / "scripts" / "export_fusion_candidate_schemas.py"
    spec = importlib.util.spec_from_file_location("export_fusion_candidate_schemas", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, content in module.outputs().items():
        assert path.read_text(encoding="utf-8") == content, f"{path} is stale"

    request_schema = json.loads((ROOT / "schemas/fusion-candidate-request@1.json").read_text())
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())
    for case in POSITIVE:
        request = request_for(case)
        jsonschema.validate(request, request_schema)
        result = json.loads(fcand.compose_fusion_candidate(fcand.encode(request)))
        jsonschema.validate(result, result_schema)


def test_published_schemas_have_no_dangling_refs_and_validate_mono_provenance():
    def collect_refs(node: object) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                found.add(ref)
            for value in node.values():
                found.update(collect_refs(value))
        elif isinstance(node, list):
            for item in node:
                found.update(collect_refs(item))
        return found

    for filename in ("fusion-candidate-request@1.json", "fusion-candidate-result@1.json"):
        schema = json.loads((ROOT / "schemas" / filename).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        defined = {f"#/$defs/{name}" for name in schema.get("$defs", {})}
        assert collect_refs(schema) <= defined, f"dangling $ref in {filename}"

    result_schema = json.loads(
        (ROOT / "schemas/fusion-candidate-result@1.json").read_text(encoding="utf-8")
    )
    case = copy.deepcopy(next(c for c in POSITIVE if c["name"] == "mono-single-source"))
    case["primary"]["structure"]["elements"][0]["provenance"] = [
        {
            "page_number": 1,
            "bbox": {
                "left": 10.0,
                "top": 20.0,
                "right": 100.0,
                "bottom": 40.0,
                "coord_origin": "TOPLEFT",
            },
        }
    ]
    result = json.loads(fcand.compose_fusion_candidate(fcand.encode(request_for(case))))
    jsonschema.validate(result, result_schema)

    bad = copy.deepcopy(result)
    bad["candidate"]["document"]["elements"][0]["provenance"][0]["bbox"]["coord_origin"] = "INVALID"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, result_schema)


def test_output_schema_leaves_no_room_for_an_adoption_field():
    """A protective, not just descriptive, test: the published schema's
    ``additionalProperties: false`` means an adoption-shaped field could never
    pass validation, so it could never ship unnoticed."""
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())
    for name in ("MonoResult", "DualResult"):
        definition = result_schema["$defs"][name]
        assert definition["additionalProperties"] is False
        assert set(definition["required"]) == {
            "contract", "binding", "mode", "sources", "candidate",
        }
    for name in ("MonoCandidate", "DualCandidate"):
        definition = result_schema["$defs"][name]
        assert definition["additionalProperties"] is False
        assert "adopted" not in definition["properties"]
        assert "applied" not in definition["properties"]


# --- Discovery and registration -----------------------------------------


def test_capability_is_discoverable_and_bound_to_its_in_process_provider():
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry.from_file(ROOT / "providers-config.yaml")

    assert CAPABILITY in capabilities.ids()
    bound = providers.resolve(CAPABILITY)
    assert bound.id == "docstruct-fusion"
    assert bound.transport == "in_process"
    assert bound.implements(CAPABILITY)


def test_registration_uses_the_existing_registry_without_a_new_transport():
    assert ADAPTERS["docstruct-fusion"] is DocstructFusionProvider
    adapter = create_adapter(descriptor())
    assert isinstance(adapter, DocstructFusionProvider)
    assert descriptor().transport == "in_process"


# --- Successful composition through the real executor -------------------


@pytest.mark.parametrize("case", POSITIVE, ids=lambda c: c["name"])
def test_executor_composition_matches_the_underlying_operation(case):
    request = request_for(case)
    payload = fcand.encode(request)
    direct = json.loads(fcand.compose_fusion_candidate(payload))

    result = executor().execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json",
    )
    assert result.document == direct
    assert result.document["candidate"] == case["expected_candidate"]


def test_rest_execution_round_trips_a_mono_candidate_and_reports_no_adoption(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "fusion-capability-test-key")
    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    payload = fcand.encode(request_for(case))
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        headers = {"Authorization": "Bearer fusion-capability-test-key"}
        files = {"file": ("fusion.json", payload, "application/json")}
        response = client.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-fusion"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["capability"] == f"{CAPABILITY}@1"
        assert body["document"]["mode"] == "mono"
        assert body["document"]["candidate"]["status"] == "single-source"


# --- Typed errors propagate unwrapped ------------------------------------


def test_the_composition_byte_limit_is_reachable_unchanged_through_the_provider():
    """The capability layer adds no limit of its own: the same ``MAX_BYTES``
    the composition already enforces (A11yDevs/acessilia-toolbox#266) is what
    the provider boundary actually sees."""
    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    request = request_for(case)
    oversized = fcand.encode(request) + b" " * fcand.MAX_BYTES
    with pytest.raises(fcand.FusionError) as caught:
        execute(oversized)
    assert caught.value.code == "fusion_candidate_invalid"
    assert caught.value.http_status == 422


def test_malformed_envelope_is_the_base_invalid_error():
    with pytest.raises(fcand.FusionError) as caught:
        execute(b"{}")
    assert caught.value.code == "fusion_candidate_invalid"
    assert caught.value.http_status == 422


def test_incompatible_sources_refuse_with_the_specific_typed_error():
    case = next(c for c in POSITIVE if c["name"] == "dual-two-page-auto-pick")
    request = request_for(case)
    request["secondary"]["provider"] = request["primary"]["provider"]
    # Rebind the digest to the mutated sources so the same-provider check,
    # not the (unrelated) binding check, is what is actually exercised.
    request["context"]["input_digest"] = fcand.digest(
        {"primary": request["primary"], "secondary": request["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceIncompatibleError) as caught:
        execute(fcand.encode(request))
    assert caught.value.code == "fusion_candidate_source_incompatible"
    assert caught.value.http_status == 422


def test_stale_binding_refuses_with_the_binding_mismatch_error_not_the_base_error():
    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    request = request_for(case)
    request["context"]["input_digest"] = fcand.digest({"primary": None, "secondary": None})
    with pytest.raises(fcand.FusionBindingError) as caught:
        execute(fcand.encode(request))
    assert caught.value.code == "fusion_candidate_binding_mismatch"
    assert caught.value.http_status == 409
    assert isinstance(caught.value, ToolboxError)


def test_typed_fusion_errors_reach_rest_clients_with_their_own_status_and_code(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "fusion-capability-test-key")
    case = next(c for c in POSITIVE if c["name"] == "dual-two-page-auto-pick")
    request = request_for(case)
    request["secondary"]["provider"] = request["primary"]["provider"]
    request["context"]["input_digest"] = fcand.digest(
        {"primary": request["primary"], "secondary": request["secondary"]}
    )
    payload = fcand.encode(request)
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        headers = {"Authorization": "Bearer fusion-capability-test-key"}
        files = {"file": ("fusion.json", payload, "application/json")}
        response = client.post(
            f"/v1/capabilities/{CAPABILITY}:execute",
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-fusion"},
        )
        assert response.status_code == 422
        assert response.json()["code"] == "fusion_candidate_source_incompatible"


# --- Provider-boundary validation (media type / parameters / capability id) --


def test_wrong_media_type_and_unsupported_capability_are_explicit_errors():
    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    payload = payload_for(case)
    provider = DocstructFusionProvider(descriptor())
    with pytest.raises(UnsupportedMediaTypeError):
        provider.execute(CAPABILITY, payload, filename="x.txt", media_type="text/plain")
    with pytest.raises(ProviderExecutionError):
        provider.execute(
            "text.postprocess", payload, filename="x.json", media_type="application/json"
        )


def test_unsupported_parameters_are_rejected_before_composition(monkeypatch):
    from acessilia_toolbox.providers import docstruct_fusion

    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    algorithm_called = []
    monkeypatch.setattr(
        docstruct_fusion, "compose_fusion_candidate",
        lambda *a, **k: algorithm_called.append(True) or b"{}",
    )
    with pytest.raises(InvalidInputError):
        execute(payload_for(case), parameters={"strategy_override": "aggressive"})
    assert not algorithm_called


# --- Provider versions, provenance and cache identity (#275 / AR-01) -----


def test_versions_include_docstruct_and_runtime_and_invalidate_executor_cache(monkeypatch):
    from importlib.metadata import version as package_version

    from tests.unit.test_executor import DictCache

    from acessilia_toolbox import __version__ as toolbox_version
    from acessilia_toolbox.providers import docstruct_fusion

    installed_docstruct = package_version("acessilia-docstruct")
    adapter = DocstructFusionProvider(descriptor())
    assert adapter.versions() == {
        "provider": docstruct_fusion.VERSION,
        "runtime": toolbox_version,
        "docstruct": installed_docstruct,
        "composition": fcand.REVISION,
    }

    case = next(c for c in POSITIVE if c["name"] == "dual-two-page-auto-pick")
    payload = payload_for(case)
    runtime = executor(cache=DictCache())

    first = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    repeated = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    assert first.provenance.cache_hit is False
    assert repeated.provenance.cache_hit is True
    assert repeated.provenance.cache_key == first.provenance.cache_key
    assert first.provenance.provider_version == docstruct_fusion.VERSION
    assert first.provenance.model_versions == {
        "runtime": toolbox_version,
        "docstruct": installed_docstruct,
        "composition": fcand.REVISION,
    }

    upgraded_docstruct = "9.9.9"
    monkeypatch.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", upgraded_docstruct)
    monkeypatch.setattr(fcand, "DOCSTRUCT_VERSION", upgraded_docstruct)
    monkeypatch.setattr(fcand, "version", lambda _: upgraded_docstruct)

    upgraded = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    assert upgraded.provenance.cache_hit is False
    assert upgraded.provenance.cache_key != first.provenance.cache_key
    assert upgraded.provenance.model_versions == {
        "runtime": toolbox_version,
        "docstruct": upgraded_docstruct,
        "composition": fcand.REVISION,
    }
    assert upgraded.document["binding"]["versions"]["docstruct"] == upgraded_docstruct

    bumped_runtime = "9.9.9-runtime"
    monkeypatch.setattr(docstruct_fusion, "toolbox_version", bumped_runtime)
    after_runtime = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    assert after_runtime.provenance.cache_hit is False
    assert after_runtime.provenance.cache_key != upgraded.provenance.cache_key
    assert after_runtime.provenance.model_versions["runtime"] == bumped_runtime


def test_docstruct_upgrade_without_composition_bump_bypasses_warm_cache_and_fails_closed(
    monkeypatch,
):
    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.providers import docstruct_fusion

    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")
    payload = payload_for(case)
    runtime = executor(cache=DictCache())

    warmed = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    assert warmed.provenance.cache_hit is False

    monkeypatch.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", "9.9.9")
    monkeypatch.setattr(fcand, "version", lambda _: "9.9.9")
    with pytest.raises(fcand.FusionError, match="runtime"):
        runtime.execute(
            CAPABILITY, payload, filename="fusion.json", media_type="application/json"
        )
