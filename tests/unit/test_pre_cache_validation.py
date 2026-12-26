"""Request contracts are validated before the execution cache is read (#302).

Every case runs the real executor, manifests, provider configuration and
adapters; only the cache is in memory. The depth-limit regression of the
original report is in ``test_unicode_repair.py``.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.docstruct_envelope import payload as envelope_payload
from tests.fixtures.docstruct_envelope import sample as envelope_sample
from tests.unit import test_canonical_prepare as prepare_cases
from tests.unit import test_fusion_candidate_capability as candidate_cases
from tests.unit import test_fusion_compare as compare_cases
from tests.unit import test_structure_arrange as arrange_cases
from tests.unit import test_text_normalization as normalize_cases
from tests.unit import test_text_repetition_guard as repetition_cases
from tests.unit import test_unicode_repair as unicode_cases

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.operation_identity import execution_binding, request_fingerprint
from acessilia_toolbox.catalogue import check_catalogue, validation_coverage_violations
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    ProviderExecutionError,
    ToolboxError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.pre_cache_validation import REJECTION_EVENT
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    ProviderRegistry,
    ValidatedRequest,
)
from acessilia_toolbox.operations import (
    canonical_prepare,
    docstruct_envelope,
    fusion_candidate,
    structure_arrange,
    visual_context,
)
from acessilia_toolbox.providers import (
    ADAPTERS,
    create_adapter,
    docstruct_fusion,
    docstruct_structure,
    docstruct_text,
)

ROOT = Path(__file__).resolve().parents[2]
CAPABILITIES = CapabilityRegistry.from_directory(ROOT / "capabilities")
PROVIDERS = ProviderRegistry.from_file(ROOT / "providers-config.yaml")

NORMALIZE = "document.text.normalize"
UNICODE = "document.text.repair_unicode"
REPETITION = "document.text.guard_repetition"
STRUCTURE = "document.structure.repair"
COMPARE = "document.fusion.compare"
CANDIDATE = "document.fusion.candidate"
TABLES = "document.table.normalize"
VISUAL = "document.visual.context"
ARRANGE = "document.structure.arrange"
PREPARE = "document.canonical.prepare"


class MemoryCache:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.writes: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.reads.append(key)
        return self.entries.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.writes.append(key)
        self.entries[key] = value


class Operation:
    operation_id = "op-302"

    def __init__(self, cancel_requested: bool = False) -> None:
        self.cancel_requested = cancel_requested


def _compare_payload() -> bytes:
    pages = [compare_cases.page(1, [compare_cases.element("a", "alpha")], [])]
    return compare_cases.payload(compare_cases.request_for("skeleton_order", pages))


def _structure_payload() -> bytes:
    return json.dumps(
        {
            "contract": "structure-repair@1",
            "operation": "repair_headings",
            "dry_run": False,
            "headings": [{"id": "t1", "type": "title", "hierarchy_level": 1}],
        }
    ).encode()


@dataclass(frozen=True)
class Case:
    capability: str
    payload: Callable[[], bytes]
    #: Makes the byte limit of this capability's contract smaller than any payload.
    shrink_limit: Callable[[pytest.MonkeyPatch], None]
    error: type[ToolboxError]
    status: int
    #: The published contract version the payload is written for.
    version: int = 1


def _shrink_batch_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = docstruct_text._parse_batch.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "max_bytes", 8)


def _shrink(module: object, name: str) -> Callable[[pytest.MonkeyPatch], None]:
    return lambda monkeypatch: monkeypatch.setattr(module, name, 8)


CASES = [
    Case(NORMALIZE, normalize_cases.payload, _shrink_batch_limit, UploadTooLargeError, 413),
    Case(REPETITION, repetition_cases.payload, _shrink_batch_limit, UploadTooLargeError, 413),
    Case(
        UNICODE,
        lambda: unicode_cases.payload([unicode_cases.prose("p1", "café")]),
        _shrink(docstruct_text, "UNICODE_REPAIR_MAX_BYTES"),
        UploadTooLargeError,
        413,
    ),
    Case(
        STRUCTURE,
        _structure_payload,
        _shrink(docstruct_structure, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    Case(
        COMPARE,
        _compare_payload,
        _shrink(docstruct_fusion, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    # The two strict-envelope C-10 capabilities share one byte limit (#1135),
    # and the tables capability publishes two versions of its contract.
    Case(
        TABLES,
        lambda: envelope_payload(envelope_sample("assess_garble")),
        _shrink(docstruct_envelope, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    Case(
        TABLES,
        lambda: envelope_payload(
            envelope_sample("assess_garble") | {"contract": "table-normalize@2"}
        ),
        _shrink(docstruct_envelope, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
        version=2,
    ),
    Case(
        VISUAL,
        lambda: envelope_payload(envelope_sample("analyze_ownership")),
        _shrink(docstruct_envelope, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    # A limit over several fields, which the request schema cannot state.
    Case(
        VISUAL,
        lambda: envelope_payload(
            envelope_sample("deduplicate_description")
            | {"collapse_repetition": True, "surrounding_text": ["A source text."]}
        ),
        _shrink(visual_context, "MAX_COLLAPSE_INPUT_CHARS"),
        InvalidInputError,
        400,
    ),
    Case(
        ARRANGE,
        lambda: envelope_payload(
            arrange_cases.request(arrange_cases.structure(arrange_cases.element("a")))
        ),
        _shrink(structure_arrange, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    Case(
        PREPARE,
        lambda: envelope_payload(
            prepare_cases.request(prepare_cases.elements(prepare_cases.element("a")))
        ),
        _shrink(canonical_prepare, "MAX_REQUEST_BYTES"),
        UploadTooLargeError,
        413,
    ),
    # fusion-candidate keeps its published typed errors.
    Case(
        CANDIDATE,
        lambda: candidate_cases.payload_for(candidate_cases.POSITIVE[0]),
        _shrink(fusion_candidate, "MAX_BYTES"),
        fusion_candidate.FusionError,
        422,
    ),
]

every_case = pytest.mark.parametrize(
    "case", CASES, ids=lambda case: f"{case.capability}@{case.version}"
)


def executor(cache: MemoryCache) -> CapabilityExecutor:
    return CapabilityExecutor(CAPABILITIES, PROVIDERS, create_adapter, cache=cache)


def run(cache: MemoryCache, capability: str, data: bytes | io.BytesIO, **kwargs: Any):
    return executor(cache).execute(
        capability, data, filename="request.json", media_type="application/json", **kwargs
    )


# --- cache ordering -------------------------------------------------------------


@every_case
@pytest.mark.parametrize("streamed", [False, True], ids=["bytes", "stream"])
def test_a_warm_entry_is_not_consumed_once_the_request_breaks_a_limit(
    monkeypatch, case: Case, streamed: bool
):
    data = case.payload()
    source = (lambda: io.BytesIO(data)) if streamed else (lambda: data)
    cache = MemoryCache()
    first = run(cache, case.capability, source(), capability_version=case.version)
    repeated = run(cache, case.capability, source(), capability_version=case.version)
    assert first.provenance.cache_hit is False
    assert repeated.provenance.cache_hit is True
    reads, writes = list(cache.reads), list(cache.writes)

    case.shrink_limit(monkeypatch)
    with pytest.raises(case.error) as rejected:
        run(cache, case.capability, source(), capability_version=case.version)

    assert rejected.value.http_status == case.status
    assert (cache.reads, cache.writes) == (reads, writes)


@every_case
def test_a_cold_rejection_reaches_neither_the_cache_nor_the_provider(monkeypatch, case: Case):
    probe = Mock(side_effect=AssertionError("provider versions queried"))
    monkeypatch.setattr(
        "acessilia_toolbox.core.execution_input.query_provider_versions", probe
    )
    case.shrink_limit(monkeypatch)
    cache = MemoryCache()

    with pytest.raises(case.error) as rejected:
        run(cache, case.capability, case.payload(), capability_version=case.version)

    assert rejected.value.http_status == case.status
    assert (cache.reads, cache.writes) == ([], [])
    probe.assert_not_called()


@every_case
def test_the_body_is_decoded_once_on_a_miss_and_once_on_a_hit(monkeypatch, case: Case):
    data = case.payload()
    text = data.decode("utf-8")
    decodes: list[str] = []
    real_loads = json.loads

    def counting_loads(value: Any, *args: Any, **kwargs: Any) -> Any:
        if value == text:
            decodes.append(value)
        return real_loads(value, *args, **kwargs)

    adapter_class = ADAPTERS[PROVIDERS.resolve(case.capability).id]
    parsed: list[ValidatedRequest] = []
    executed: list[ValidatedRequest] = []
    validate, execute_validated = adapter_class.validate_request, adapter_class.execute_validated

    def spy_validate(self: Any, *args: Any, **kwargs: Any) -> ValidatedRequest:
        parsed.append(validate(self, *args, **kwargs))
        return parsed[-1]

    def spy_execute(self: Any, request: ValidatedRequest) -> Any:
        executed.append(request)
        return execute_validated(self, request)

    unvalidated = Mock(side_effect=AssertionError("execute() would parse again"))
    monkeypatch.setattr(adapter_class, "validate_request", spy_validate)
    monkeypatch.setattr(adapter_class, "execute_validated", spy_execute)
    monkeypatch.setattr(adapter_class, "execute", unvalidated)
    monkeypatch.setattr(json, "loads", counting_loads)
    cache = MemoryCache()

    miss = run(cache, case.capability, data, capability_version=case.version)
    assert len(decodes) == 1
    assert len(executed) == 1
    assert executed[0] is parsed[0]

    hit = run(cache, case.capability, data, capability_version=case.version)
    assert hit.provenance.cache_hit is True
    assert hit.document == miss.document
    assert (len(decodes), len(parsed), len(executed)) == (2, 2, 1)


def test_bytes_and_streams_keep_one_cache_identity():
    data = normalize_cases.payload()
    cache = MemoryCache()
    run(cache, NORMALIZE, data)

    hit = run(cache, NORMALIZE, io.BytesIO(data))

    assert hit.provenance.cache_hit is True
    assert cache.reads[0] == cache.reads[1]


def test_a_stream_over_the_in_memory_limit_is_refused_before_the_cache(monkeypatch):
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "8")
    parser = Mock()
    monkeypatch.setattr(docstruct_text, "parse_request", parser)
    cache = MemoryCache()

    with pytest.raises(UploadTooLargeError):
        run(cache, NORMALIZE, io.BytesIO(normalize_cases.payload()))

    assert cache.reads == []
    parser.assert_not_called()


def test_no_cache_requests_are_validated_the_same_way():
    with pytest.raises(InvalidInputError):
        run(MemoryCache(), NORMALIZE, b"{}", no_cache=True)


def test_a_rejection_is_deterministic():
    payloads = []
    for _ in range(2):
        with pytest.raises(InvalidInputError) as rejected:
            run(MemoryCache(), NORMALIZE, b'{"targets": 1}')
        payloads.append((rejected.value.http_status, rejected.value.to_payload()))

    assert payloads[0] == payloads[1] == (
        400,
        {"code": "invalid_input", "message": "invalid text-normalization request"},
    )


# --- coverage cannot become optional --------------------------------------------

#: Every cacheable capability version, classified. A new one fails the test below
#: until someone decides whether its request body has a contract to enforce
#: before the cache.
VALIDATED_BEFORE_THE_CACHE = {
    f"{capability}@1"
    for capability in (
        CANDIDATE,
        COMPARE,
        STRUCTURE,
        ARRANGE,
        PREPARE,
        REPETITION,
        NORMALIZE,
        UNICODE,
        TABLES,
        VISUAL,
    )
} | {
    # A strict envelope whose digest and 32 MiB ceiling decide the request
    # (tests/unit/test_canonical_export_capability.py).
    "document.export.canonical@1",
    # The same envelope for DOCX and PDF/UA, whose version 1 takes a loose AST
    # (tests/unit/test_canonical_render_capability.py).
    "document.export.docx@2",
    "document.export.pdf_ua@2",
    # The version-2 table contract is cacheable and takes a strict request DTO.
    "document.table.normalize@2",
    # A binary body, but a closed parameter contract and the 32 MiB ceiling of
    # pdf.render@3 have to hold on a cache hit too (#1131).
    "pdf.render@3",
    # The same for document.math.mark_inline@1: the PDF travels by reference,
    # and its pages/policy/elements parameters plus the 12 MiB ceiling decide
    # the request before the cache (#1132, R6 section 5.2).
    "document.math.mark_inline@1",
}
#: No strict request DTO: media inputs, loose JSON read by the provider, or rules
#: that belong to the provider's configuration or runtime and are not promoted.
NOT_VALIDATED_BEFORE_THE_CACHE = {
    "accessibility.mark@1",
    "audio.synthesize@1",
    "chem.convert@1",
    "chem.recognize@1",
    "code.normalize@1",
    "document.adjudicate.page@1",
    "document.adjudicate.region@1",
    "document.export.docx@1",
    "document.export.pdf_ua@1",
    "document.layout.analyze@1",
    "document.ocr@1",
    "document.ocr.page@1",
    "document.structure.extract@1",
    "document.text.spans@1",
    "image.page.orient@1",
    "math.convert@1",
    "math.convert@2",
    "math.recognize@1",
    # A binary body with a closed parameter object, but no rule of its own that a
    # warm entry could outlive: the parameters are part of the cache key, so an
    # invalid set can only be a miss and the adapter refuses it there (#1131).
    "math.recognize@2",
    "math.verbalize@1",
    "math.verbalize@2",
    "media.inspect@1",
    "music.omr@1",
    "pdf.render@1",
    "pdf.render@2",
    "pdf.split@1",
    "pdf.validate.pdf_ua@1",
    "pdf.validate.pdf_ua@2",
    "table.recognize@1",
    "text.postprocess@1",
}


def test_every_cacheable_capability_is_classified():
    cacheable = [m for m in CAPABILITIES.manifests() if m.execution.cacheable]

    declared = {m.key for m in cacheable if m.execution.pre_cache_validation}
    undeclared = {m.key for m in cacheable if not m.execution.pre_cache_validation}

    assert declared == VALIDATED_BEFORE_THE_CACHE
    assert undeclared == NOT_VALIDATED_BEFORE_THE_CACHE


def test_declared_coverage_and_registered_validators_are_the_same_set():
    registered = {
        f"{capability}@{version}"
        for factory in ADAPTERS.values()
        for capability, version in getattr(factory, "pre_cache_validated", ())
    }
    declared = {m.key for m in CAPABILITIES.manifests() if m.execution.pre_cache_validation}

    assert registered == declared
    assert validation_coverage_violations(CAPABILITIES, PROVIDERS) == []


def test_a_declared_capability_without_a_validator_does_not_start(monkeypatch):
    monkeypatch.setattr(docstruct_text.DocstructTextProvider, "pre_cache_validated", frozenset())
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")

    for start in (check_catalogue, create_app):
        with pytest.raises(ConfigurationError, match="registers no validator"):
            start(CAPABILITIES, PROVIDERS)


def test_the_catalogue_accepts_the_two_c10_capabilities():
    """Cacheable strict contracts, so both declare the validation and deliver it."""
    for capability in (TABLES, VISUAL):
        assert CAPABILITIES.get(capability, 1).execution.pre_cache_validation is True

    check_catalogue(CAPABILITIES, PROVIDERS)
    assert validation_coverage_violations(CAPABILITIES, PROVIDERS) == []


@pytest.mark.parametrize("capability", [TABLES, VISUAL])
def test_an_invalid_c10_request_reaches_neither_the_cache_nor_the_provider(capability: str):
    cache = MemoryCache()

    with pytest.raises(InvalidInputError) as rejected:
        run(cache, capability, b'{"contract": "not-this-contract"}')

    assert rejected.value.http_status == 400
    assert (cache.reads, cache.writes) == ([], [])


@pytest.mark.parametrize("cacheable", [True, False])
def test_a_cacheable_strict_request_contract_must_declare_validation(cacheable: bool):
    manifest = CAPABILITIES.get(NORMALIZE, 1).model_copy(deep=True)
    manifest.execution.pre_cache_validation = False
    manifest.execution.cacheable = cacheable
    registry = CapabilityRegistry([manifest])

    if cacheable:
        with pytest.raises(ConfigurationError, match=r"must declare execution\.pre_cache"):
            check_catalogue(registry, PROVIDERS)
    else:
        check_catalogue(registry, PROVIDERS)


def test_the_manifest_flag_is_strict():
    data = CAPABILITIES.get(NORMALIZE, 1).model_dump(by_alias=True)
    data["execution"]["pre_cache_validation"] = "yes"

    with pytest.raises(ValueError, match="pre_cache_validation"):
        CapabilityManifest.model_validate(data)


# --- the interface, with stub providers -----------------------------------------


def _manifest(*, required: bool) -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            CapabilityManifest.model_validate(
                {
                    "id": "demo.echo",
                    "version": 1,
                    "description": "Echo.",
                    "input": {"schema": "artifact/binary@1"},
                    "output": {"schema": "artifact/binary@1"},
                    "execution": {"pre_cache_validation": required},
                }
            )
        ]
    )


class PlainAdapter:
    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor

    def execute(self, capability_id: str, payload: bytes, **kwargs: Any) -> Any:
        raise ProviderExecutionError("plain execute reached")

    def versions(self) -> dict[str, str]:
        return {"provider": "1"}

    def health(self) -> ProviderHealth:
        raise NotImplementedError


class ValidatingAdapter(PlainAdapter):
    pre_cache_validated = frozenset({("demo.echo", 1)})
    #: What each provider's own contract accepts.
    accepts: Mapping[str, bytes] = {"first": b"first", "second": b"second"}

    def validate_request(
        self, capability_id: str, capability_version: int, payload: bytes, **kwargs: Any
    ) -> ValidatedRequest | None:
        if payload != self.accepts[self.descriptor.id]:
            raise InvalidInputError("invalid demo request", reason="not accepted: " + str(payload))
        return ValidatedRequest(capability_id, capability_version, payload)

    def execute_validated(self, request: ValidatedRequest) -> Any:
        raise ProviderExecutionError("validated execution reached")


def _stub_executor(
    adapter: type[PlainAdapter], cache: MemoryCache, *, required: bool = True
) -> CapabilityExecutor:
    providers = ProviderRegistry(
        [
            ProviderDescriptor(id=name, version="1", capabilities=["demo.echo"])
            for name in ("first", "second")
        ]
    )
    return CapabilityExecutor(_manifest(required=required), providers, adapter, cache=cache)


def _echo(
    runner: CapabilityExecutor, data: bytes = b"first", provider: str = "first", **kwargs: Any
):
    return runner.execute(
        "demo.echo",
        data,
        filename="demo.bin",
        media_type="application/octet-stream",
        provider_id=provider,
        **kwargs,
    )


def test_an_adapter_without_a_validator_cannot_serve_a_declared_capability():
    cache = MemoryCache()

    with pytest.raises(ConfigurationError, match="registers no validator"):
        _echo(_stub_executor(PlainAdapter, cache))

    assert cache.reads == []


def test_an_undeclared_capability_keeps_the_generic_route():
    cache = MemoryCache()

    with pytest.raises(ProviderExecutionError, match="plain execute reached"):
        _echo(_stub_executor(PlainAdapter, cache, required=False))

    assert len(cache.reads) == 1


@pytest.mark.parametrize(
    ("required", "error", "message"),
    [
        (False, ProviderExecutionError, "plain execute reached"),
        (True, ConfigurationError, "registers no validator"),
    ],
)
def test_only_a_real_set_is_a_validator_declaration(required, error, message):
    """A bare ``Mock()`` answers any attribute; it declares no validator."""
    adapter = Mock()
    adapter.execute.side_effect = ProviderExecutionError("plain execute reached")
    adapter.versions.return_value = {"provider": "1"}
    runner = _stub_executor(lambda _: adapter, MemoryCache(), required=required)

    with pytest.raises(error, match=message):
        _echo(runner)

    adapter.validate_request.assert_not_called()


def test_a_registered_validator_runs_even_when_not_declared_mandatory():
    with pytest.raises(InvalidInputError):
        _echo(_stub_executor(ValidatingAdapter, MemoryCache(), required=False), b"bad")


@pytest.mark.parametrize("provider", ["first", "second"])
def test_the_selected_providers_validator_decides(provider: str):
    runner = _stub_executor(ValidatingAdapter, MemoryCache())
    other = "second" if provider == "first" else "first"

    with pytest.raises(ProviderExecutionError, match="validated execution reached"):
        _echo(runner, provider.encode(), provider)
    with pytest.raises(InvalidInputError):
        _echo(runner, other.encode(), provider)


def test_a_validator_that_returns_nothing_is_a_configuration_error():
    class Silent(ValidatingAdapter):
        def validate_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    cache = MemoryCache()
    with pytest.raises(ConfigurationError, match="returned no validated request"):
        _echo(_stub_executor(Silent, cache))

    assert cache.reads == []


def test_a_streaming_adapter_can_register_a_validator_for_one_pair():
    """Materialization is scoped to the declared pair, never to the adapter.

    One adapter can serve versions that stream and one whose contract must be
    decided before the cache (#311, RV-01). The streamed input of the declared
    pair is materialized; the flag itself stays untouched, so the adapter's
    other registrations keep their transport.
    """

    class Streaming(ValidatingAdapter):
        supports_streaming_input = True

    stream = io.BytesIO(b"first")
    with pytest.raises(ProviderExecutionError, match="validated execution reached"):
        _echo(_stub_executor(Streaming, MemoryCache()), stream)

    assert Streaming.supports_streaming_input is True
    assert stream.closed is False


def test_a_declared_ceiling_reports_payload_too_large_not_upload_too_large(monkeypatch):
    """The capability's own limit governs its pair, above the in-memory budget (#311, RV-02)."""
    from acessilia_toolbox.core.errors import PayloadTooLargeError, UploadTooLargeError

    class Capped(ValidatingAdapter):
        pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {("demo.echo", 1): 4}

    # The deployment memory budget is tighter than the capability ceiling, and
    # the payload sits between them: the capability's code must still answer.
    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "2")
    cache = MemoryCache()

    with pytest.raises(PayloadTooLargeError) as refused:
        _echo(_stub_executor(Capped, cache), b"first")

    assert refused.value.code == "payload_too_large"
    assert refused.value.http_status == 413
    assert refused.value.code != UploadTooLargeError.code
    assert refused.value.details["max_bytes"] == 4
    assert (cache.reads, cache.writes) == ([], [])


def test_a_payload_within_a_declared_ceiling_is_still_limited_by_that_ceiling(monkeypatch):
    """Exactly the ceiling is accepted; the deployment budget does not refuse it."""

    class Capped(ValidatingAdapter):
        pre_cache_input_ceiling: ClassVar[Mapping[tuple[str, int], int]] = {("demo.echo", 1): 5}

    monkeypatch.setenv("TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES", "2")

    with pytest.raises(ProviderExecutionError, match="validated execution reached"):
        _echo(_stub_executor(Capped, MemoryCache()), b"first")


def test_the_filename_reaches_only_a_validator_that_declares_it():
    """A binary body cannot carry the upload name; a JSON body never needs it."""
    seen: dict[str, Any] = {}

    class WantsFilename(ValidatingAdapter):
        def validate_request(
            self,
            capability_id: str,
            capability_version: int,
            payload: bytes,
            *,
            media_type: str,
            parameters: Any = None,
            filename: str = "",
        ) -> ValidatedRequest:
            seen["declared"] = filename
            return ValidatedRequest(capability_id, capability_version, payload)

    class BodyOnly(ValidatingAdapter):
        def validate_request(self, *args: Any, **kwargs: Any) -> ValidatedRequest:
            seen["catch_all"] = kwargs
            return super().validate_request(*args, **kwargs)

    with pytest.raises(ProviderExecutionError, match="validated execution reached"):
        _echo(_stub_executor(WantsFilename, MemoryCache()))
    with pytest.raises(ProviderExecutionError, match="validated execution reached"):
        _echo(_stub_executor(BodyOnly, MemoryCache()))

    assert seen["declared"] == "demo.bin"
    assert "filename" not in seen["catch_all"]


# --- errors and cancellation ----------------------------------------------------


class Exploding(ValidatingAdapter):
    def validate_request(self, *args: Any, **kwargs: Any) -> ValidatedRequest:
        raise RuntimeError("validator bug")


def test_an_unexpected_validator_failure_is_not_reported_as_input_or_provider_error():
    cache = MemoryCache()

    with pytest.raises(RuntimeError, match="validator bug"):
        _echo(_stub_executor(Exploding, cache))

    assert cache.reads == []


def test_cancellation_observed_before_the_hook_skips_it():
    cache = MemoryCache()

    with pytest.raises(OperationCancelledError):
        _echo(_stub_executor(Exploding, cache), operation=Operation(cancel_requested=True))

    assert cache.reads == []


@pytest.mark.parametrize("outcome", ["accepts", "rejects", "fails"])
def test_cancellation_during_the_hook_wins_before_the_cache(outcome: str):
    operation = Operation()

    class CancelledMidway(ValidatingAdapter):
        def validate_request(self, *args: Any, **kwargs: Any) -> ValidatedRequest | None:
            operation.cancel_requested = True
            if outcome == "fails":
                raise RuntimeError("validator bug")
            return super().validate_request(*args, **kwargs)

    cache = MemoryCache()
    with pytest.raises(OperationCancelledError):
        _echo(
            _stub_executor(CancelledMidway, cache),
            b"bad" if outcome == "rejects" else b"first",
            operation=operation,
        )

    assert cache.reads == []


# --- observability --------------------------------------------------------------


def _rejections(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == REJECTION_EVENT]


def test_a_rejection_is_logged_with_identifiers_and_a_code(caplog):
    data = unicode_cases.nested_table_payload(65, "objects", leaf='"private-user-text"')

    with caplog.at_level(logging.WARNING), pytest.raises(InvalidInputError):
        run(MemoryCache(), UNICODE, data, operation=Operation())

    [record] = _rejections(caplog)
    assert record.name == "acessilia_toolbox.core.executor"
    assert (record.capability_id, record.capability_version) == (UNICODE, 1)
    assert (record.provider, record.reason) == ("docstruct-text", "depth")
    assert record.stage == "pre_cache_validation"
    assert record.cache_lookup_skipped is True
    assert record.operation_id == "op-302"
    assert "private-user-text" not in caplog.text


def test_a_reason_that_is_not_a_fixed_code_is_not_logged(caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(InvalidInputError):
        _echo(_stub_executor(ValidatingAdapter, MemoryCache()), b"private-user-text")

    [record] = _rejections(caplog)
    assert record.reason == "invalid_input"
    assert "private-user-text" not in caplog.text


def test_an_accepted_request_logs_no_rejection(caplog):
    with caplog.at_level(logging.WARNING):
        run(MemoryCache(), NORMALIZE, normalize_cases.payload())

    assert _rejections(caplog) == []


def test_rest_answers_400_and_not_a_provider_failure(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "pre-cache-test-key")
    with TestClient(create_app(CAPABILITIES, PROVIDERS, cache=MemoryCache())) as client:
        response = client.post(
            f"/v1/capabilities/{NORMALIZE}:execute",
            headers={"Authorization": "Bearer pre-cache-test-key"},
            files={"file": ("batch.json", b"[1]", "application/json")},
        )

    assert (response.status_code, response.json()["code"]) == (400, "invalid_input")


# --- operation identity ---------------------------------------------------------


def test_the_new_declaration_does_not_change_operation_identity():
    """Operations retained by an earlier build still join their retries."""
    manifest = CAPABILITIES.get(NORMALIZE, 1)
    before = manifest.binding_data()
    assert before["execution"].pop("pre_cache_validation") is True
    source = {"kind": "artifact", "artifact_id": "sha256:" + "a" * 64}

    identity, provider, version = execution_binding(
        CAPABILITIES,
        PROVIDERS,
        capability_id=NORMALIZE,
        provider_id=None,
        capability_version=None,
        source=source,
        parameters={},
        language="pt-BR",
        no_cache=False,
    )

    assert manifest.identity_binding() == before
    assert identity == request_fingerprint(
        {
            "route": "capability.execute",
            "capability": manifest.key,
            "contract": before,
            "provider": PROVIDERS.get(provider).model_dump(mode="json"),
            "input": source,
            "parameters": {},
            "language": "pt-BR",
            "no_cache": False,
        }
    )
    assert version == 1
