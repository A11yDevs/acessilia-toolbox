"""Contract, errors, binding and publication of the two C-10 capabilities (#1135)."""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import re
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import jsonschema
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.docstruct_envelope import (
    OPERATIONS,
    PROVIDERS,
    ROOT,
    TABLES,
    VISUAL,
    descriptor,
    execute_bytes,
    payload,
    run,
    sample,
    schema,
)

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    OperationCancelledError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.operations import docstruct_envelope, table_normalize, visual_context
from acessilia_toolbox.providers import (
    create_adapter,
    docstruct_envelope_provider,
    docstruct_tables,
    docstruct_visual,
)

ALL_OPERATIONS = list(OPERATIONS)
PROVIDER_VERSIONS = {VISUAL: "1.0.0", TABLES: "1.0.1"}
BOTH = [VISUAL, TABLES]
#: Properties that may be absent: the TableAst tree and the two normalize sources.
OPTIONAL = {"header", "scope", "rowspan", "colspan", "metadata", "caption", "body", "footer"}


def objects(node: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], dict]]:
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            yield from objects(value, (*path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from objects(value, (*path, index))


def at(body: Any, path: tuple[Any, ...]) -> Any:
    for step in path:
        body = body[step]
    return body


def in_table_tree(path: tuple[Any, ...]) -> bool:
    return any(step in ("table_ast", "misread_ast") for step in path)


def assert_rejected(body: dict[str, Any], capability: str, *, by_schema: bool = True) -> None:
    with pytest.raises(InvalidInputError):
        execute_bytes(capability, payload(body))
    if by_schema:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(body, schema(capability, "request"))


# -- strict envelopes ---------------------------------------------------------


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_valid_round_trip_publishes_exactly_the_declared_envelope(operation: str) -> None:
    body = sample(operation)

    result = run(body)

    capability = OPERATIONS[operation]
    branch = next(
        definition
        for definition in schema(capability, "result")["$defs"].values()
        if definition.get("properties", {}).get("operation", {}).get("const") == operation
    )
    assert set(result) == set(branch["properties"]) == set(branch["required"])
    assert result["operation"] == operation
    assert result["contract"] == body["contract"]
    if "id" in body:
        assert result["id"] == body["id"]


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_every_object_in_a_request_is_closed(operation: str) -> None:
    capability = OPERATIONS[operation]
    for path, _ in list(objects(sample(operation))):
        body = sample(operation)
        at(body, path)["unexpected"] = 1

        assert_rejected(body, capability)


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_every_property_is_required_outside_the_table_tree(operation: str) -> None:
    capability = OPERATIONS[operation]
    checked = 0
    for path, node in list(objects(sample(operation))):
        for key in node:
            if in_table_tree((*path, key)) and key in OPTIONAL:
                continue
            body = sample(operation)
            del at(body, path)[key]

            # misread_ast and table_ast themselves are required here.
            assert_rejected(body, capability)
            checked += 1
    assert checked >= 4


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_the_other_capability_contract_is_rejected(operation: str) -> None:
    capability = OPERATIONS[operation]
    other = TABLES if capability == VISUAL else VISUAL
    body = sample(operation)

    body["contract"] = (
        "table-normalize@1" if capability == VISUAL else "visual-context@1"
    )
    assert_rejected(body, capability)
    with pytest.raises(InvalidInputError):
        execute_bytes(other, payload(sample(operation)))


@pytest.mark.parametrize("capability", BOTH)
def test_published_schemas_are_closed_flat_and_discriminated(capability: str) -> None:
    for kind in ("request", "result"):
        published = schema(capability, kind)
        jsonschema.Draft202012Validator.check_schema(published)
        assert published["type"] == "object"
        branches = {ref["$ref"].rsplit("/", 1)[-1] for ref in published["oneOf"]}
        assert len(branches) == (3 if capability == VISUAL else 4)
        assert '"allOf"' not in json.dumps(published)
        for definition in published["$defs"].values():
            assert definition["type"] == "object"
            assert definition["additionalProperties"] is False


@pytest.mark.parametrize("kind", ["request", "result"])
def test_published_operations_are_exactly_the_approved_ones(kind: str) -> None:
    operations = {
        definition["properties"]["operation"]["const"]
        for capability in BOTH
        for definition in schema(capability, kind)["$defs"].values()
        if "operation" in definition.get("properties", {})
    }

    assert operations == set(ALL_OPERATIONS)


def test_result_schemas_reject_extra_and_missing_fields() -> None:
    for operation in ALL_OPERATIONS:
        result = run(sample(operation))
        published = schema(OPERATIONS[operation], "result")
        for path, node in list(objects(result)):
            extra = deepcopy(result)
            at(extra, path)["unexpected"] = 1
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(extra, published)
            for key in node:
                if in_table_tree((*path, key)) and key in OPTIONAL:
                    continue
                missing = deepcopy(result)
                del at(missing, path)[key]
                with pytest.raises(jsonschema.ValidationError):
                    jsonschema.validate(missing, published)


def test_schemas_are_generated_from_the_operational_dtos() -> None:
    script = ROOT / "scripts/export_visual_table_schemas.py"
    spec = importlib.util.spec_from_file_location("export_visual_table", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    outputs = module.outputs()
    assert len(outputs) == 6
    for path, content in outputs.items():
        assert path.read_text(encoding="utf-8") == content


# -- binding ------------------------------------------------------------------


def canonical_digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_binding_is_recomputable_from_the_request_as_sent(operation: str) -> None:
    body = sample(operation)

    binding = run(body)["binding"]

    versions = {
        "composition": (
            "visual-context/1.0.0"
            if OPERATIONS[operation] == VISUAL
            else "table-normalize/1.0.0"
        ),
        "provider": PROVIDER_VERSIONS[OPERATIONS[operation]],
        "docstruct": "0.6.8",
    }
    content = {k: v for k, v in body.items() if k not in ("contract", "operation")}
    assert binding == {
        "input_digest": canonical_digest(content),
        "request_fingerprint": canonical_digest({"request": body, "versions": versions}),
        "versions": versions,
    }


def test_digest_uses_numbers_as_received_not_coerced() -> None:
    integer = sample("analyze_ownership")
    floating = sample("analyze_ownership")
    floating["pages"][0]["width"] = 100.0

    assert run(integer)["binding"]["input_digest"] != run(floating)["binding"]["input_digest"]


@pytest.mark.parametrize("operation", ALL_OPERATIONS)
def test_identical_requests_publish_identical_bytes(operation: str) -> None:
    capability = OPERATIONS[operation]
    data = payload(sample(operation))

    first = execute_bytes(capability, data).document
    second = execute_bytes(capability, data).document

    assert canonical_digest(first) == canonical_digest(second)


# -- typed errors -------------------------------------------------------------


@pytest.mark.parametrize("capability", BOTH)
@pytest.mark.parametrize(
    "data",
    [
        b"{",
        b"[]",
        b"{}",
        b"\xff",
        b'{"contract":"visual-context@1","contract":"visual-context@1"}',
        b'{"value": NaN}',
        b'{"value": 1e999}',
        b"[" * 100_000,
    ],
    ids=["truncated", "array", "empty", "not-utf8", "duplicate-key", "nan", "overflow", "deep"],
)
def test_undecodable_requests_are_invalid_input(capability: str, data: bytes) -> None:
    with pytest.raises(InvalidInputError):
        execute_bytes(capability, data)


@pytest.mark.parametrize("operation", ["deduplicate_description", "backfill_from_text"])
def test_lone_surrogates_are_invalid_input(operation: str) -> None:
    field = "description" if operation == "deduplicate_description" else "text"
    body = sample(operation)
    body[field] = "SURROGATE"
    data = payload(body).replace(b"SURROGATE", b"\\ud800")

    with pytest.raises(InvalidInputError):
        execute_bytes(OPERATIONS[operation], data)


@pytest.mark.parametrize("capability", BOTH)
def test_size_media_type_parameters_and_capability_errors(capability: str) -> None:
    with pytest.raises(UploadTooLargeError) as too_large:
        execute_bytes(capability, b" " * (8 * 1024 * 1024 + 1))
    assert too_large.value.http_status == 413
    with pytest.raises(UnsupportedMediaTypeError):
        execute_bytes(capability, b"{}", media_type="text/plain")
    with pytest.raises(InvalidInputError):
        execute_bytes(capability, b"{}", parameters={"strategy": "x"})
    # Version 2 of the tables capability is published; version 1 is the last
    # one of the visual-context capability. Both adapters refuse an unserved one.
    unsupported = 2 if capability == VISUAL else 3
    with pytest.raises(ProviderExecutionError):
        execute_bytes(capability, b"{}", capability_version=unsupported)


OPERATION_MODULES = [
    (VISUAL, "analyze_ownership", docstruct_visual, "run_visual_context", visual_context),
    (TABLES, "compare_reread", docstruct_tables, "run_table_normalize", table_normalize),
]


@pytest.mark.parametrize(("capability", "operation", "module", "name", "_"), OPERATION_MODULES)
def test_unexpected_failure_and_invalid_result_are_typed(
    capability: str, operation: str, module: Any, name: str, _: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = payload(sample(operation))
    monkeypatch.setattr(module, name, Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(ProviderExecutionError):
        execute_bytes(capability, data)

    def violate(*args: Any) -> Any:
        return visual_context.Ownership(
            element_id="a", role="nope", owner_picture_id=None, confidence=1.0,
            reason="independent_content",
        )

    monkeypatch.setattr(module, name, violate)
    with pytest.raises(ProviderOutputInvalidError):
        execute_bytes(capability, data)


@pytest.mark.parametrize("capability", BOTH)
def test_docstruct_off_the_pin_makes_the_provider_unavailable(
    capability: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation = next(op for op, cap in OPERATIONS.items() if cap == capability)
    valid = payload(sample(operation))
    adapter = create_adapter(descriptor(capability))
    assert adapter.health().healthy is True

    monkeypatch.setattr(docstruct_envelope, "DOCSTRUCT_VERSION", "9.9.9")

    assert adapter.health().healthy is False
    with pytest.raises(ProviderUnavailableError):
        execute_bytes(capability, valid)


@pytest.mark.parametrize("capability", BOTH)
def test_unpinned_docstruct_still_reports_an_invalid_request_as_the_request_error(
    capability: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request defect wins over the pin refusal (#308, the PR 304 ruling).

    ``validate_request`` decodes and validates the body with Toolbox code and
    never touches the Docstruct runtime, so the direct caller's ``execute``
    judges the request before it checks the deployment: an invalid body is
    400 ``invalid_input`` or 415 ``unsupported_media_type`` even when the
    installed Docstruct is outside the pin, and only a request that passes
    validation reports 503, both for the direct call and through the
    executor's ``validate_before_cache`` / ``execute_validated`` path.
    """
    monkeypatch.setattr(docstruct_envelope, "DOCSTRUCT_VERSION", "9.9.9")

    with pytest.raises(InvalidInputError) as malformed:
        execute_bytes(capability, b"{}")
    assert malformed.value.code == "invalid_input"
    assert malformed.value.http_status == 400

    with pytest.raises(UnsupportedMediaTypeError) as wrong_media:
        execute_bytes(capability, b"{}", media_type="text/plain")
    assert wrong_media.value.http_status == 415

    # The same deployment still refuses a valid request with the pin error,
    # for the direct caller and through the executor.
    operation = next(op for op, cap in OPERATIONS.items() if cap == capability)
    valid = payload(sample(operation))
    with pytest.raises(ProviderUnavailableError) as pinned:
        execute_bytes(capability, valid)
    assert pinned.value.http_status == 503

    with pytest.raises(ProviderUnavailableError) as pinned_via_executor:
        executor(capability).execute(
            capability,
            valid,
            filename="request.json",
            media_type="application/json",
            capability_version=1,
        )
    assert pinned_via_executor.value.http_status == 503


def test_the_pin_matches_the_declared_dependency() -> None:
    declared = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert f"docstruct-v{docstruct_envelope.PINNED_DOCSTRUCT_VERSION}/" in declared
    assert (
        importlib.metadata.version("acessilia-docstruct")
        == docstruct_envelope.PINNED_DOCSTRUCT_VERSION
    )


def test_every_pin_in_the_code_is_the_installed_version() -> None:
    """Each operation that refuses another Docstruct has its own literal; none may stay behind."""
    literal = re.compile(r'^((?:PINNED_)?DOCSTRUCT_(?:VERSION|PIN)) = "([^"]+)"', re.M)
    pins = {
        f"{path.name}:{name}": pinned
        for path in (ROOT / "src").rglob("*.py")
        for name, pinned in literal.findall(path.read_text(encoding="utf-8"))
    }

    assert len(pins) == 5
    assert set(pins.values()) == {importlib.metadata.version("acessilia-docstruct")}, pins


def stepping_clock(*values: float):
    steps = iter(values)
    last = values[-1]
    return lambda: next(steps, last)


@pytest.mark.parametrize("operation", ["analyze_ownership", "assess_garble"])
def test_budget_overrun_during_execution_publishes_nothing(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(docstruct_envelope_provider, "perf_counter", stepping_clock(0.0, 31.0))

    with pytest.raises(ProviderTimeoutError):
        execute_bytes(OPERATIONS[operation], payload(sample(operation)))


@pytest.mark.parametrize("operation", ["deduplicate_description", "backfill_from_text"])
def test_budget_is_thirty_seconds(operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    capability = OPERATIONS[operation]
    data = payload(sample(operation))
    monkeypatch.setattr(docstruct_envelope_provider, "perf_counter", stepping_clock(0.0, 29.9))
    execute_bytes(capability, data)
    monkeypatch.setattr(docstruct_envelope_provider, "perf_counter", stepping_clock(0.0, 30.1))
    with pytest.raises(ProviderTimeoutError):
        execute_bytes(capability, data)


# -- publication through the executor and REST --------------------------------


def executor(capability: str, **kwargs: Any) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor(capability)]),
        create_adapter,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("capability", "operation", "module", "name", "_"), OPERATION_MODULES
)
def test_cancellation_is_a_409_with_no_stored_or_cached_result(
    capability: str, operation: str, module: Any, name: str, _: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = Operation("c10-op", "task", None, capability)
    original = getattr(module, name)

    def cancel_after(*args: Any) -> Any:
        result = original(*args)
        pending.cancel_event.set()
        return result

    monkeypatch.setattr(module, name, cancel_after)
    cache, store = Mock(), Mock()
    cache.get.return_value = None

    with pytest.raises(OperationCancelledError) as cancelled:
        executor(capability, cache=cache, store=store).execute(
            capability,
            payload(sample(operation)),
            filename="request.json",
            media_type="application/json",
            capability_version=1,
            operation=pending,
        )

    assert cancelled.value.http_status == 409
    store.put.assert_not_called()
    cache.put.assert_not_called()


@pytest.mark.parametrize(
    ("capability", "operation", "module", "name", "operation_module"), OPERATION_MODULES
)
def test_cache_is_idempotent_and_invalidated_by_a_new_composition(
    capability: str, operation: str, module: Any, name: str, operation_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_executor import DictCache

    runtime = executor(capability, cache=DictCache())
    data = payload(sample(operation))

    def execute() -> Any:
        return runtime.execute(
            capability,
            data,
            filename="request.json",
            media_type="application/json",
            capability_version=1,
        )

    first, repeated = execute(), execute()
    assert (first.provenance.cache_hit, repeated.provenance.cache_hit) == (False, True)
    assert repeated.document == first.document
    assert first.provenance.provider_version == PROVIDER_VERSIONS[capability]
    assert first.provenance.model_versions["docstruct"] == "0.6.8"

    provider_class = create_adapter(descriptor(capability)).__class__
    monkeypatch.setattr(provider_class, "composition", "next/2.0.0")
    upgraded = execute()
    assert upgraded.provenance.cache_hit is False
    assert upgraded.provenance.cache_key != first.provenance.cache_key


@pytest.mark.parametrize("capability", BOTH)
def test_reported_versions_name_every_component(capability: str) -> None:
    reported = create_adapter(descriptor(capability)).versions()

    assert set(reported) == {"provider", "runtime", "docstruct", "composition"}
    assert reported["docstruct"] == "0.6.8"


@pytest.mark.parametrize(
    "config",
    sorted([ROOT / "providers-config.yaml", *(ROOT / "deploy").glob("providers-config*.yaml")]),
    ids=lambda p: p.name,
)
def test_every_deployment_registers_both_providers(config: Path) -> None:
    registry = ProviderRegistry.from_file(config)

    for capability, provider in PROVIDERS.items():
        entry = registry.resolve(capability, provider)
        assert (entry.version, entry.timeout_seconds) == (PROVIDER_VERSIONS[capability], 30)
        assert entry.media_types == ["application/json"]


def test_contract_publishes_both_capabilities_with_published_schemas() -> None:
    contract = json.loads((ROOT / "contract/toolbox-contract.json").read_text(encoding="utf-8"))
    refs = {entry["ref"]: entry["status"] for entry in contract["schema_refs"]}
    published = {(c["id"], c["version"]): c for c in contract["capabilities"]}

    for capability, provider in PROVIDERS.items():
        entry = published[(capability, 1)]
        assert entry["providers"] == [provider]
        assert entry["execution"]["deterministic"] is True
        assert refs[entry["input"]["schema"]] == refs[entry["output"]["schema"]] == "published"

    # The tables capability publishes version 2 next to version 1.
    version_2 = published[(TABLES, 2)]
    assert version_2["providers"] == [PROVIDERS[TABLES]]
    assert version_2["execution"]["pre_cache_validation"] is True
    for side in ("input", "output"):
        assert version_2[side]["schema"].endswith("@2")
        assert refs[version_2[side]["schema"]] == "published"


def test_authenticated_rest_dispatch_and_typed_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "c10-test-key")
    app = create_app(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor(VISUAL), descriptor(TABLES)]),
    )
    headers = {"Authorization": "Bearer c10-test-key"}
    with TestClient(app) as client:
        for operation, capability in OPERATIONS.items():
            files = {"file": ("request.json", payload(sample(operation)), "application/json")}
            endpoint = f"/v1/capabilities/{capability}:execute"
            assert client.post(endpoint, files=files).status_code == 401

            # Version 2 is the latest table-normalize contract, so a version-1
            # body is only served when the caller pins it (see test_table_normalize_v2).
            response = client.post(endpoint, files=files, headers=headers, data={"version": "1"})

            assert response.status_code == 200, response.text
            assert response.json()["capability"] == f"{capability}@1"
            assert response.json()["provider"] == PROVIDERS[capability]
            assert response.json()["document"]["operation"] == operation

        endpoint = f"/v1/capabilities/{TABLES}:execute"
        bad = client.post(
            endpoint, headers=headers, files={"file": ("bad.json", b"{}", "application/json")}
        )
        assert (bad.status_code, bad.json()["code"]) == (400, "invalid_input")
        wrong_media = client.post(
            endpoint, headers=headers, files={"file": ("bad.txt", b"{}", "text/plain")}
        )
        assert wrong_media.status_code == 415
