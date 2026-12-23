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
from typing import Any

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


EXPECTED_RESULT_DOCUMENT_KEYS: frozenset[str] = frozenset(
    {"contract", "binding", "mode", "sources", "candidate"}
)
EXPECTED_CANDIDATE_KEYS: frozenset[str] = frozenset(
    {"status", "document", "fusion_stats", "fusion_evidence"}
)
OPEN_RESULT_OBJECT_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ManifestElement", "properties", "metadata"),
        ("EvidencePage", "properties", "stats"),
        ("DualCandidate", "properties", "fusion_stats"),
    }
)
ADOPTION_PROPERTY_TOKENS: tuple[str, ...] = (
    "adopt",
    "appli",
    "apply",
    "promot",
    "accept",
    "commit",
    "substitut",
    "replac",
    "activat",
    "authoritative",
    "selected",
    "decid",
    "decision",
    "choos",
    "chosen",
    "winner",
    "prefer",
    "canonical",
)
EXPECTED_CLOSED_OBJECT_PROPERTIES: dict[tuple[str, ...], frozenset[str]] = {
    ("BoundingBox",): frozenset({"left", "top", "right", "bottom", "coord_origin"}),
    ("Provenance",): frozenset({"page_number", "bbox", "char_start", "char_end"}),
    ("PageDescriptor",): frozenset({"page_number", "width", "height", "element_ids"}),
    ("ManifestElement",): frozenset(
        {
            "id",
            "type",
            "raw_label",
            "reading_order",
            "hierarchy_level",
            "text",
            "source_ref",
            "parent_ref",
            "parent_id",
            "page_number",
            "confidence",
            "provenance",
            "metadata",
        }
    ),
    ("SourceRef",): frozenset({"provider", "digest"}),
    ("Binding",): frozenset(
        {"request_fingerprint", "sources_digest", "candidate_digest", "versions"}
    ),
    ("Binding", "properties", "versions"): frozenset({"composition", "docstruct"}),
    ("Sources",): frozenset({"primary", "secondary"}),
    ("MonoDocument",): frozenset({"pages", "elements"}),
    ("FusedElement",): frozenset({"type", "text", "reading_order", "page", "page_number"}),
    ("FusedDocument",): frozenset({"elements"}),
    ("EvidencePage",): frozenset({"page_number", "stats"}),
    ("MonoCandidate",): EXPECTED_CANDIDATE_KEYS,
    ("MonoCandidate", "properties", "fusion_evidence"): frozenset({"pages"}),
    ("DualCandidate",): EXPECTED_CANDIDATE_KEYS,
    ("DualCandidate", "properties", "fusion_evidence"): frozenset({"pages"}),
    ("MonoResult",): EXPECTED_RESULT_DOCUMENT_KEYS,
    ("DualResult",): EXPECTED_RESULT_DOCUMENT_KEYS,
}


def _assert_no_adoption_result_schema(result_schema: dict[str, Any]) -> None:
    assert "properties" not in result_schema
    assert result_schema.get("oneOf") == [
        {"$ref": "#/$defs/MonoResult"},
        {"$ref": "#/$defs/DualResult"},
    ]

    defs = result_schema["$defs"]
    for name in ("MonoResult", "DualResult"):
        definition = defs[name]
        assert definition["additionalProperties"] is False
        assert set(definition["required"]) == EXPECTED_RESULT_DOCUMENT_KEYS
        assert set(definition["properties"]) == EXPECTED_RESULT_DOCUMENT_KEYS
    for name in ("MonoCandidate", "DualCandidate"):
        definition = defs[name]
        assert definition["additionalProperties"] is False
        assert set(definition["required"]) == EXPECTED_CANDIDATE_KEYS
        assert set(definition["properties"]) == EXPECTED_CANDIDATE_KEYS

    seen_open_paths: set[tuple[str, ...]] = set()
    seen_closed_paths: set[tuple[str, ...]] = set()

    def _is_adoption_shaped(prop_name: str) -> bool:
        lowered = prop_name.lower()
        return any(token in lowered for token in ADOPTION_PROPERTY_TOKENS)

    def _walk(node: object, path: tuple[str, ...]) -> None:
        if isinstance(node, dict):
            node_type = node.get("type")
            is_object = node_type == "object" or (
                isinstance(node_type, list) and "object" in node_type
            )
            if is_object:
                if path in OPEN_RESULT_OBJECT_PATHS:
                    seen_open_paths.add(path)
                else:
                    assert node.get("additionalProperties") is False, (
                        f"{'.'.join(path)} must set additionalProperties: false"
                    )
                    assert "patternProperties" not in node, (
                        f"{'.'.join(path)} must not declare patternProperties"
                    )
                    assert node.get("unevaluatedProperties") is not True, (
                        f"{'.'.join(path)} must not open unevaluatedProperties"
                    )
                    assert path in EXPECTED_CLOSED_OBJECT_PROPERTIES, (
                        f"unexpected closed object schema at {'.'.join(path)}"
                    )
                    props = node.get("properties")
                    assert isinstance(props, dict), (
                        f"{'.'.join(path)} must declare explicit properties"
                    )
                    assert set(props) == EXPECTED_CLOSED_OBJECT_PROPERTIES[path], (
                        f"{'.'.join(path)} properties drifted from allowlist"
                    )
                    seen_closed_paths.add(path)

            properties = node.get("properties")
            if isinstance(properties, dict):
                for prop_name, prop_schema in properties.items():
                    assert not _is_adoption_shaped(prop_name), (
                        f"adoption-shaped property {prop_name!r} at {'.'.join(path)}"
                    )
                    _walk(prop_schema, (*path, "properties", prop_name))

            required = node.get("required")
            if isinstance(required, list):
                for prop_name in required:
                    if isinstance(prop_name, str):
                        assert not _is_adoption_shaped(prop_name), (
                            f"adoption-shaped required property {prop_name!r} at {'.'.join(path)}"
                        )

            for keyword in ("allOf", "anyOf", "oneOf"):
                branches = node.get(keyword)
                if isinstance(branches, list):
                    for index, branch in enumerate(branches):
                        _walk(branch, (*path, f"{keyword}[{index}]"))

            for keyword in ("items", "additionalProperties", "not", "if", "then", "else"):
                sub = node.get(keyword)
                if isinstance(sub, dict):
                    _walk(sub, (*path, keyword))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                _walk(item, (*path, f"[{index}]"))

    for def_name, definition in defs.items():
        _walk(definition, (def_name,))

    assert seen_open_paths == OPEN_RESULT_OBJECT_PATHS
    assert seen_closed_paths == set(EXPECTED_CLOSED_OBJECT_PROPERTIES)


def test_output_schema_leaves_no_room_for_an_adoption_field():
    """A protective, not just descriptive, test: every closed ``$defs`` object
    schema sets ``additionalProperties: false`` and declares no optional or
    required adoption-shaped property, so an adoption field could never pass
    validation or ship unnoticed."""
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())
    _assert_no_adoption_result_schema(result_schema)

    for case_name in ("mono-single-source", "dual-two-page-auto-pick"):
        case = next(c for c in POSITIVE if c["name"] == case_name)
        valid = json.loads(fcand.compose_fusion_candidate(payload_for(case)))
        jsonschema.validate(valid, result_schema)
        for target_path in (
            (),
            ("binding",),
            ("sources",),
            ("candidate",),
            ("candidate", "document"),
        ):
            mutated = copy.deepcopy(valid)
            cursor = mutated
            for segment in target_path:
                cursor = cursor[segment]
            cursor["adopted"] = True
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(mutated, result_schema)


@pytest.mark.parametrize(
    "def_name",
    ["MonoResult", "DualResult", "Binding", "Sources", "MonoDocument", "FusedDocument"],
)
def test_no_adoption_schema_guard_rejects_optional_adoption_properties(def_name: str):
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())
    mutated = copy.deepcopy(result_schema)
    mutated["$defs"][def_name]["properties"]["adopted"] = {"type": "boolean"}
    with pytest.raises(AssertionError):
        _assert_no_adoption_result_schema(mutated)


@pytest.mark.parametrize(
    "prop_name",
    ["decision", "chosen", "winner", "preferred", "canonical", "unlisted_extra"],
)
def test_no_adoption_schema_guard_rejects_adoption_synonyms_and_unlisted_fields(prop_name: str):
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())
    mutated = copy.deepcopy(result_schema)
    mutated["$defs"]["Binding"]["properties"][prop_name] = {"type": "string"}
    with pytest.raises(AssertionError):
        _assert_no_adoption_result_schema(mutated)


def test_no_adoption_schema_guard_rejects_required_adoption_and_opened_objects():
    result_schema = json.loads((ROOT / "schemas/fusion-candidate-result@1.json").read_text())

    with_required_adoption = copy.deepcopy(result_schema)
    with_required_adoption["$defs"]["Binding"]["required"].append("applied")
    with pytest.raises(AssertionError):
        _assert_no_adoption_result_schema(with_required_adoption)

    with_open_binding = copy.deepcopy(result_schema)
    with_open_binding["$defs"]["Binding"]["additionalProperties"] = True
    with pytest.raises(AssertionError):
        _assert_no_adoption_result_schema(with_open_binding)

    with_open_nested = copy.deepcopy(result_schema)
    with_open_nested["$defs"]["Binding"]["properties"]["versions"]["additionalProperties"] = True
    with pytest.raises(AssertionError):
        _assert_no_adoption_result_schema(with_open_nested)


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


@pytest.mark.parametrize(
    ("case_name", "expected_mode", "expected_status"),
    [
        ("mono-single-source", "mono", "single-source"),
        ("dual-two-page-auto-pick", "dual", "fused"),
    ],
)
def test_rest_execution_round_trips_candidates_and_reports_no_adoption(
    monkeypatch, case_name: str, expected_mode: str, expected_status: str
):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "fusion-capability-test-key")
    case = next(c for c in POSITIVE if c["name"] == case_name)
    payload = fcand.encode(request_for(case))
    direct = json.loads(fcand.compose_fusion_candidate(payload))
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
        assert set(body["document"]) == EXPECTED_RESULT_DOCUMENT_KEYS
        assert set(body["document"]["candidate"]) == EXPECTED_CANDIDATE_KEYS
        assert body["document"]["mode"] == expected_mode
        assert body["document"]["candidate"]["status"] == expected_status
        assert body["document"] == direct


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
        docstruct_fusion, "compose_parsed_fusion_candidate",
        lambda *a, **k: algorithm_called.append(True) or b"{}",
    )
    with pytest.raises(InvalidInputError):
        execute(payload_for(case), parameters={"strategy_override": "aggressive"})
    assert not algorithm_called
    # The patched name is the one the adapter runs, so the guard above can fail.
    DocstructFusionProvider(descriptor()).execute(
        CAPABILITY, payload_for(case), filename="fusion.json", media_type="application/json"
    )
    assert algorithm_called == [True]


# --- Provider versions, provenance and cache identity (#275 / AR-01) -----


def test_unsupported_docstruct_keeps_the_request_error_and_its_code(monkeypatch):
    """Both outcomes are 422; only the code tells them apart (#305).

    Since #302 the runtime version is checked after ``parse_fusion_candidate``,
    so a request the validator refuses keeps the code of its own defect even on
    a deployment whose Docstruct is outside the pin. The status does not change,
    which is why the documented corner asks callers to branch on the code.
    """
    monkeypatch.setattr(fcand, "version", lambda _: "0.6.1")
    case = next(c for c in POSITIVE if c["name"] == "mono-single-source")

    unapproved = request_for(case)
    unapproved["context"]["strategy"] = "unapproved-strategy"
    with pytest.raises(fcand.FusionStrategyUnsupportedError) as strategy_error:
        execute(fcand.encode(unapproved))
    assert strategy_error.value.code == "fusion_candidate_strategy_unsupported"
    assert strategy_error.value.http_status == 422

    corrupt = request_for(case)
    corrupt["primary"]["structure"]["elements"].append({"id": "incomplete"})
    corrupt["context"]["input_digest"] = fcand.digest(
        {"primary": corrupt["primary"], "secondary": corrupt["secondary"]}
    )
    with pytest.raises(fcand.FusionSourceCorruptError) as source_error:
        execute(fcand.encode(corrupt))
    assert source_error.value.code == "fusion_candidate_source_corrupt"
    assert source_error.value.http_status == 422

    # A valid request does reach the runtime check; the status is the same.
    with pytest.raises(fcand.FusionError) as runtime_error:
        execute(payload_for(case))
    assert type(runtime_error.value) is fcand.FusionError
    assert runtime_error.value.code == "fusion_candidate_invalid"
    assert runtime_error.value.http_status == 422


def test_versions_include_docstruct_and_runtime_and_invalidate_executor_cache(monkeypatch):
    from importlib.metadata import version as package_version

    from tests.unit.test_executor import DictCache

    from acessilia_toolbox import __version__ as toolbox_version
    from acessilia_toolbox.providers import docstruct_fusion

    installed_docstruct = package_version("acessilia-docstruct")
    adapter = DocstructFusionProvider(descriptor())
    # One provider now serves both capabilities, so the report also carries the
    # compare composition and its strategy revision (C-05, corrected contract
    # section 6). The candidate's schema and binding are unchanged; its cache is
    # invalidated once by the extra keys.
    assert adapter.versions() == {
        "provider": docstruct_fusion.VERSION,
        "runtime": toolbox_version,
        "docstruct": installed_docstruct,
        "composition": fcand.REVISION,
        "fusion_compare_composition": "fusion-compare/1.0.0",
        "fusion_compare_strategy": "default/1",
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
        "fusion_compare_composition": "fusion-compare/1.0.0",
        "fusion_compare_strategy": "default/1",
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
        "fusion_compare_composition": "fusion-compare/1.0.0",
        "fusion_compare_strategy": "default/1",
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


def test_publishing_the_992_guard_bumps_pin_and_revision_and_drops_the_old_cache(monkeypatch):
    """The #992 guard (docstruct 0.6.3) is published under ``@1``: the
    composition revision and the docstruct pin move, so a cache warmed by the
    previous guard (docstruct 0.6.0, ``fusion-candidate/1.0.0``) is not reused
    (#326, in the style of PR #277).
    """
    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.providers import docstruct_fusion

    assert fcand.REVISION == "fusion-candidate/1.0.1"
    assert fcand.DOCSTRUCT_VERSION == "0.6.4"
    assert DocstructFusionProvider(descriptor()).versions()["docstruct"] == "0.6.4"

    case = next(c for c in POSITIVE if c["name"] == "dual-two-page-auto-pick")
    payload = payload_for(case)
    cache = DictCache()
    runtime = executor(cache=cache)

    with monkeypatch.context() as old:
        old.setattr(fcand, "REVISION", "fusion-candidate/1.0.0")
        old.setattr(docstruct_fusion, "REVISION", "fusion-candidate/1.0.0")
        old.setattr(fcand, "DOCSTRUCT_VERSION", "0.6.0")
        old.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", "0.6.0")
        old.setattr(fcand, "version", lambda _: "0.6.0")
        warmed = runtime.execute(
            CAPABILITY, payload, filename="fusion.json", media_type="application/json"
        )
        assert warmed.provenance.cache_hit is False
        assert warmed.provenance.model_versions["composition"] == "fusion-candidate/1.0.0"
        assert warmed.provenance.model_versions["docstruct"] == "0.6.0"

    current = runtime.execute(
        CAPABILITY, payload, filename="fusion.json", media_type="application/json"
    )
    assert current.provenance.cache_hit is False
    assert current.provenance.cache_key != warmed.provenance.cache_key
    assert current.provenance.model_versions["composition"] == "fusion-candidate/1.0.1"
    assert current.provenance.model_versions["docstruct"] == "0.6.4"


def test_the_docstruct_version_alone_separates_the_cache(monkeypatch):
    """0.6.3 to 0.6.4 keeps the composition revision: only the Docstruct version moves."""
    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.providers import docstruct_fusion

    payload = payload_for(next(c for c in POSITIVE if c["name"] == "dual-two-page-auto-pick"))
    runtime = executor(cache=DictCache())

    def execute():
        return runtime.execute(
            CAPABILITY, payload, filename="fusion.json", media_type="application/json"
        )

    with monkeypatch.context() as old:
        old.setattr(fcand, "DOCSTRUCT_VERSION", "0.6.3")
        old.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", "0.6.3")
        old.setattr(fcand, "version", lambda _: "0.6.3")
        previous = execute()
        assert execute().provenance.cache_hit is True

    current, repeated = execute(), execute()
    assert current.provenance.cache_hit is False
    assert repeated.provenance.cache_hit is True
    assert current.document["binding"]["versions"]["docstruct"] == fcand.DOCSTRUCT_VERSION
    changed = {
        name
        for name, value in current.provenance.model_versions.items()
        if previous.provenance.model_versions[name] != value
    }
    assert changed == {"docstruct"}

    # A rollback finds its own entry again, never the newer one.
    with monkeypatch.context() as old:
        old.setattr(fcand, "DOCSTRUCT_VERSION", "0.6.3")
        old.setattr(docstruct_fusion, "DOCSTRUCT_VERSION", "0.6.3")
        old.setattr(fcand, "version", lambda _: "0.6.3")
        rolled_back = execute()
    assert rolled_back.provenance.cache_hit is True
    assert rolled_back.document == previous.document
