"""math.recognize@2: the outcome taxonomy, ranked candidates and provenance.

Every case runs the real manifests, executor, provider registry and adapter
family; only the recognition sidecar and the execution cache are simulated.
Version 1 keeps its published surface: the same three providers, the
300-second hint and ``artifact/latex@1``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from acessilia_toolbox.api import auth
from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.cache_observed_fields import apply as apply_cache_observed
from acessilia_toolbox.core.cache_observed_fields import declared as declared_fields
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    ProviderExecutionError,
    ProviderOutputInvalidError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedMediaTypeError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.operations import Operation
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.core.version_constraints import satisfies
from acessilia_toolbox.operations import math_recognize
from acessilia_toolbox.operations.math_recognize import (
    DOCSTRUCT_VERSION,
    build_math_recognition_document,
    parse_math_recognize_v2_request,
)
from acessilia_toolbox.providers.rapid_latex_ocr import RapidLatexOcrProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAPABILITIES = CapabilityRegistry.from_directory(PROJECT_ROOT / "capabilities")
RESULT_SCHEMA = json.loads(
    (PROJECT_ROOT / "schemas" / "math-recognition-result@2.json").read_text(encoding="utf-8")
)
VALIDATOR = Draft202012Validator(RESULT_SCHEMA)
PROVIDER_VERSION_HEADER = {"version": "0.1.0", "rapid_latex_ocr": "0.1.1"}
RECOGNIZED_LATEX = r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"
REGION_TARGET = {
    "document_id": "doc-1",
    "revision": "rev-7",
    "page": 3,
    "bbox": [10.0, 20.0, 210.0, 80.0],
    "scale": 2.0,
    "input_digest": "sha256:" + "a" * 64,
}


def descriptor(**overrides: Any) -> ProviderDescriptor:
    base = {
        "id": "rapid-latex-ocr",
        "version": "0.1",
        "endpoint": "http://rapid-latex-ocr:5004",
        "capabilities": ["math.recognize"],
        "timeout_seconds": 60.0,
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def sidecar(
    payload: Mapping[str, Any] | None = None,
    *,
    version: Mapping[str, str] | None = PROVIDER_VERSION_HEADER,
    predict_error: Exception | None = None,
    requests: list[bytes] | None = None,
):
    """A simulated sidecar: the published /version and /predict endpoints."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            if version is None:
                return httpx.Response(503, json={"detail": "unavailable"})
            return httpx.Response(200, json=dict(version))
        if predict_error is not None:
            raise predict_error
        if requests is not None:
            requests.append(request.read())
        return httpx.Response(200, json=dict(payload or {}))

    return handler


def adapter_for(handler, **overrides: Any) -> RapidLatexOcrProvider:
    adapter = RapidLatexOcrProvider(descriptor(**overrides))
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


def patch_sidecar(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Point the application's own adapters at the simulated sidecar."""
    transport = httpx.MockTransport(handler)

    def client(self: RapidLatexOcrProvider, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(transport=transport, base_url=self.base_url)

    monkeypatch.setattr(RapidLatexOcrProvider, "_client", client)


class SpyCache:
    """The execution cache, recording every lookup and write it receives."""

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


def executor_with(
    tmp_path: Path, adapter: RapidLatexOcrProvider, cache: SpyCache | None = None
) -> tuple[CapabilityExecutor, SpyCache]:
    spy = cache if cache is not None else SpyCache()
    executor = CapabilityExecutor(
        CAPABILITIES,
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
        store=FilesystemArtifactStore(tmp_path),
        cache=spy,
    )
    return executor, spy


def recognize(
    executor: CapabilityExecutor,
    payload: bytes = b"crop-bytes",
    *,
    media_type: str = "image/png",
    parameters: Mapping[str, Any] | None = None,
    version: int = 2,
    provider_id: str = "rapid-latex-ocr",
    **kwargs: Any,
):
    return executor.execute(
        "math.recognize",
        payload,
        filename="crop.png",
        media_type=media_type,
        provider_id=provider_id,
        capability_version=version,
        parameters=parameters,
        **kwargs,
    )


def run(tmp_path: Path, payload: Mapping[str, Any], **kwargs: Any):
    """One recognition over the real executor, returning its capability result."""
    executor, _ = executor_with(tmp_path, adapter_for(sidecar(payload)))
    return recognize(executor, **kwargs)


# ── Version 1 stays published, version 2 is additive ─────────────────────


def test_version_1_keeps_its_published_surface():
    """@1 is not rewritten to make room for @2 (§3.1)."""
    published = CAPABILITIES.get("math.recognize", 1)

    assert published.output.schema_ref == "artifact/latex@1"
    assert published.input.schema_ref == "artifact/image@1"
    assert published.execution.timeout_hint_seconds == 300
    assert [binding.id for binding in published.providers] == [
        "rapid-latex-ocr",
        "docling-math",
        "pp-formulanet",
    ]


def test_version_1_extraction_is_unchanged(tmp_path: Path):
    adapter = adapter_for(
        sidecar({"latex": RECOGNIZED_LATEX, "confidence": 0.9, "bbox": [0, 0, 9, 9]})
    )
    result = recognize(executor_with(tmp_path, adapter)[0], version=1)

    assert set(result.document) == {"latex", "confidence", "bbox"}
    assert result.capability == "math.recognize@1"


def test_version_2_publishes_its_own_contract():
    published = CAPABILITIES.get("math.recognize", 2)

    assert published.output.schema_ref == "artifact/math-recognition-result@2"
    # The image travels by reference or upload, never as an inline document.
    assert published.input.schema_ref == "artifact/binary@1"
    assert published.input.media_types == ["image/png", "image/jpeg", "image/tiff"]
    assert published.execution.timeout_hint_seconds == 60
    assert [(binding.id, binding.version) for binding in published.providers] == [
        ("rapid-latex-ocr", "0.1+"),
        ("pp-formulanet", "0.1+"),
    ]


def test_the_rapid_descriptor_keeps_its_configured_version_and_timeout():
    """§3.1: descriptor version 0.1 and a 60-second timeout, never 1.0.0."""
    config = (PROJECT_ROOT / "providers-config.yaml").read_text(encoding="utf-8")
    section = config.split("- id: rapid-latex-ocr", 1)[1].split("- id: ", 1)[0]

    assert 'version: "0.1"' in section
    assert "timeout_seconds: 60" in section
    assert "math.recognize" in section


# ── Result schema: closed, and conditional on the outcome ────────────────


def test_result_schema_publishes_the_outcome_rules():
    assert RESULT_SCHEMA["$id"] == "urn:a11y-devs:schema:math-recognition-result:2.0.0"
    assert RESULT_SCHEMA["additionalProperties"] is False
    assert set(RESULT_SCHEMA["required"]) == {
        "contract", "outcome", "candidates", "equation_number", "provenance",
    }


def _document(**overrides: Any) -> dict[str, Any]:
    base = build_math_recognition_document(
        {"latex": RECOGNIZED_LATEX},
        parse_math_recognize_v2_request(media_type="image/png", parameters=None),
        provider="rapid-latex-ocr",
        provider_version="0.1.0",
    )
    return {**base, **overrides}


def test_result_schema_accepts_both_published_outcomes():
    absence = build_math_recognition_document(
        {"outcome": "legitimate_absence"},
        parse_math_recognize_v2_request(media_type="image/png", parameters=None),
        provider="rapid-latex-ocr",
        provider_version="0.1.0",
    )

    VALIDATOR.validate(_document())
    VALIDATOR.validate(absence)


@pytest.mark.parametrize(
    "mutation",
    [
        {"outcome": "recognized", "candidates": []},
        {"outcome": "legitimate_absence"},
        {"outcome": "unknown"},
        {
            "outcome": "recognized",
            "candidates": [{"latex": "", "confidence": None, "text_layer_agreement": None}],
        },
        {"contract": "math-recognition@1"},
        {"provenance": {"capability": "math.recognize"}},
        {"provenance": {"recognition_mode": "vlm_fallback"}},
    ],
    ids=[
        "recognized-without-candidate",
        "absence-with-a-candidate",
        "unpublished-outcome",
        "candidate-without-latex",
        "other-contract",
        "incomplete-provenance",
        "core-only-mode",
    ],
)
def test_result_schema_refuses_documents_that_break_the_outcome_rules(
    mutation: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        VALIDATOR.validate(_document(**mutation))


# ── By-reference input ──────────────────────────────────────────────────


def test_an_artifact_reference_is_recognized_without_a_download_or_re_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The render's artifact_id is the input; the caller never ships bytes."""
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    image = b"\x89PNG\r\n\x1a\nrendered-page"
    received: list[bytes] = []
    patch_sidecar(monkeypatch, sidecar({"latex": "x + y"}, requests=received))
    store = FilesystemArtifactStore(tmp_path)
    ref = store.put(image, media_type="image/png", filename="page-3.png")
    with TestClient(
        create_app(CAPABILITIES, ProviderRegistry([descriptor()]), store=store)
    ) as client:
        response = client.post(
            "/v1/capabilities/math.recognize:execute",
            data={
                "artifact_id": ref.artifact_id,
                "version": "2",
                "provider": "rapid-latex-ocr",
                "parameters": json.dumps({"region_target": REGION_TARGET}),
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["document"]["outcome"] == "recognized"
    assert body["provenance"]["input_fingerprints"] == [ref.artifact_id]
    # The stored render is what the sidecar saw: no inline bytes in the body.
    assert received and image in received[0]


def test_an_unknown_artifact_reference_is_refused_before_recognition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    received: list[bytes] = []
    patch_sidecar(monkeypatch, sidecar({"latex": "x + y"}, requests=received))
    store = FilesystemArtifactStore(tmp_path)
    with TestClient(
        create_app(CAPABILITIES, ProviderRegistry([descriptor()]), store=store)
    ) as client:
        response = client.post(
            "/v1/capabilities/math.recognize:execute",
            data={"artifact_id": "b" * 64, "version": "2", "provider": "rapid-latex-ocr"},
        )

    assert response.status_code == 404, response.text
    assert received == []


# ── Outcomes ────────────────────────────────────────────────────────────


def test_an_explicit_recognition_is_reported_as_recognized(tmp_path: Path):
    result = run(
        tmp_path, {"outcome": "recognized", "latex": RECOGNIZED_LATEX, "confidence": 0.94}
    )

    document = result.document
    assert document["outcome"] == "recognized"
    assert document["contract"] == "math-recognition@2"
    assert [candidate["latex"] for candidate in document["candidates"]] == [RECOGNIZED_LATEX]
    assert document["candidates"][0]["confidence"] == 0.94
    VALIDATOR.validate(document)


def test_a_present_reading_without_a_statement_is_still_recognized(tmp_path: Path):
    """The LaTeX is the positive evidence; only absence needs a statement."""
    assert run(tmp_path, {"latex": "x + y"}).document["outcome"] == "recognized"


def test_an_explicit_legitimate_absence_is_a_published_success(tmp_path: Path):
    """#118: no formula is an outcome, not a 502, and it carries no candidate."""
    result = run(tmp_path, {"outcome": "legitimate_absence"})

    document = result.document
    assert document["outcome"] == "legitimate_absence"
    assert document["candidates"] == []
    assert document["equation_number"] == {"label": "", "stripped_latex": ""}
    assert "target" not in document
    VALIDATOR.validate(document)


def test_legitimate_absence_answers_http_200(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    patch_sidecar(monkeypatch, sidecar({"outcome": "legitimate_absence"}))
    with TestClient(
        create_app(
            CAPABILITIES,
            ProviderRegistry([descriptor()]),
            store=FilesystemArtifactStore(tmp_path),
        )
    ) as client:
        response = client.post(
            "/v1/capabilities/math.recognize:execute",
            data={"version": "2", "provider": "rapid-latex-ocr"},
            files={"file": ("crop.png", b"crop-bytes", "image/png")},
        )

    assert response.status_code == 200, response.text
    assert response.json()["document"]["candidates"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"latex": ""},
        {"latex": "   "},
        {"outcome": "legitimate_absence", "latex": "x + y"},
        {"outcome": "recognized"},
        {"outcome": "recognized", "latex": ""},
        {"outcome": "no_formula"},
        {"latex": 7},
        {"latex": "x + y", "confidence": 1.5},
        {"latex": "x + y", "confidence": "high"},
    ],
    ids=[
        "nothing",
        "empty-latex",
        "blank-latex",
        "absence-with-an-expression",
        "recognized-without-latex",
        "recognized-with-empty-latex",
        "unpublished-outcome",
        "non-string-latex",
        "confidence-above-range",
        "confidence-not-a-number",
    ],
)
def test_unstated_or_contradictory_absence_is_invalid_output(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    """ADR-0040: empty LaTeX without the statement is 502, never inferred absence."""
    executor, cache = executor_with(tmp_path, adapter_for(sidecar(payload)))

    with pytest.raises(ProviderOutputInvalidError) as rejected:
        recognize(executor)

    assert rejected.value.http_status == 502
    assert cache.writes == []


def test_invalid_output_answers_http_502(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth, "TOOLBOX_API_KEY", "")
    monkeypatch.setenv("TOOLBOX_ALLOW_UNAUTHENTICATED", "1")
    patch_sidecar(monkeypatch, sidecar({"latex": ""}))
    with TestClient(
        create_app(
            CAPABILITIES,
            ProviderRegistry([descriptor()]),
            store=FilesystemArtifactStore(tmp_path),
        )
    ) as client:
        response = client.post(
            "/v1/capabilities/math.recognize:execute",
            data={"version": "2", "provider": "rapid-latex-ocr"},
            files={"file": ("crop.png", b"crop-bytes", "image/png")},
        )

    assert (response.status_code, response.json()["code"]) == (502, "provider_output_invalid")


# ── The optional target is echoed, never fabricated ─────────────────────


def test_the_target_appears_only_when_it_was_requested(tmp_path: Path):
    without = run(tmp_path, {"latex": "x + y"}).document
    with_target = run(
        tmp_path, {"latex": "x + y"}, parameters={"region_target": REGION_TARGET}
    ).document

    assert "target" not in without
    assert with_target["target"] == {**REGION_TARGET, "media_type": "image/png"}
    VALIDATOR.validate(with_target)


def test_the_target_echoes_the_media_type_that_was_recognized(tmp_path: Path):
    document = run(
        tmp_path,
        {"latex": "x + y"},
        media_type="image/tiff",
        parameters={"region_target": REGION_TARGET},
    ).document

    assert document["target"]["media_type"] == "image/tiff"


# ── Provider identity ──────────────────────────────────────────────────


def test_the_reported_version_wins_over_the_descriptor(tmp_path: Path):
    adapter = adapter_for(sidecar({"latex": "x + y"}), version="0.1")
    result = recognize(executor_with(tmp_path, adapter)[0])

    assert result.document["provenance"]["provider_version"] == "0.1.0"
    assert result.provenance.provider_version == "0.1.0"


def test_the_descriptor_is_the_fallback_and_never_a_hard_coded_version(tmp_path: Path):
    adapter = adapter_for(sidecar({"latex": "x + y"}, version=None), version="0.7")
    result = recognize(executor_with(tmp_path, adapter)[0])

    assert result.document["provenance"]["provider_version"] == "0.7"
    assert "1.0.0" not in json.dumps(result.document["provenance"])


def test_the_provider_names_itself_and_the_shared_algorithm_version(tmp_path: Path):
    provenance = run(tmp_path, {"latex": "x + y"}).document["provenance"]

    assert provenance["provider"] == "rapid-latex-ocr"
    assert provenance["capability"] == "math.recognize"
    assert provenance["capability_version"] == 2
    assert provenance["docstruct_version"] == DOCSTRUCT_VERSION


FORMULANET_VERSIONS = {
    "version": "0.1.0",
    "model": "PP-FormulaNet_plus-M",
    "paddleocr": "3.7.0",
    "paddlepaddle": "3.3.1",
}
PROVIDER_CONFIGS = [
    PROJECT_ROOT / "providers-config.yaml",
    *sorted((PROJECT_ROOT / "deploy").glob("providers-config.*.yaml")),
]


def formulanet_executor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    handler,
    cache: SpyCache | None = None,
) -> CapabilityExecutor:
    """PP-FormulaNet as shipped: its configured descriptor and the real factory."""
    from acessilia_toolbox.providers import create_adapter

    patch_sidecar(monkeypatch, handler)
    shipped = ProviderRegistry.from_file(PROJECT_ROOT / "providers-config.yaml")
    return CapabilityExecutor(
        CAPABILITIES,
        ProviderRegistry([shipped.get("pp-formulanet")]),
        create_adapter,
        store=FilesystemArtifactStore(tmp_path),
        cache=cache,
    )


@pytest.mark.parametrize("config", PROVIDER_CONFIGS, ids=lambda path: path.name)
def test_formulanet_is_configured_with_the_version_its_sidecar_reports(config: Path):
    """A binding the sidecar's own version misses refuses every execution."""
    source = (PROJECT_ROOT / "docker" / "pp-formulanet" / "server.py").read_text("utf-8")
    match = re.search(r'^SERVER_VERSION = "([^"]+)"$', source, re.MULTILINE)
    assert match is not None
    reported = match.group(1)
    configured = ProviderRegistry.from_file(config).get("pp-formulanet").version

    assert satisfies(reported, configured + "+")
    assert reported.startswith(configured + ".")
    for version in (1, 2):
        for binding in CAPABILITIES.get("math.recognize", version).providers:
            if binding.id == "pp-formulanet":
                assert satisfies(reported, binding.version)


def test_formulanet_serves_version_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executor = formulanet_executor(
        tmp_path, monkeypatch, sidecar({"latex": "x + y"}, version=FORMULANET_VERSIONS)
    )

    result = recognize(executor, version=1, provider_id="pp-formulanet")

    assert result.capability == "math.recognize@1"
    assert result.provider == "pp-formulanet"
    assert result.provenance.provider_version == "0.1.0"
    assert result.document["latex"] == "x + y"


def test_formulanet_serves_version_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executor = formulanet_executor(
        tmp_path,
        monkeypatch,
        sidecar({"latex": r"x + y \quad (1)"}, version=FORMULANET_VERSIONS),
    )

    result = recognize(executor, provider_id="pp-formulanet")

    VALIDATOR.validate(result.document)
    assert result.capability == "math.recognize@2"
    assert result.document["outcome"] == "recognized"
    assert result.document["candidates"][0]["latex"] == "x + y"
    assert result.document["equation_number"] == {"label": "1", "stripped_latex": "x + y"}
    assert result.document["provenance"]["provider"] == "pp-formulanet"
    assert result.document["provenance"]["provider_version"] == "0.1.0"


def test_formulanet_below_its_binding_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The declared version was corrected; the version check was not relaxed."""
    calls: list[bytes] = []
    executor = formulanet_executor(
        tmp_path,
        monkeypatch,
        sidecar({"latex": "x + y"}, version={"version": "0.0.9"}, requests=calls),
    )

    for version in (1, 2):
        with pytest.raises(ProviderExecutionError) as refused:
            recognize(executor, version=version, provider_id="pp-formulanet")
        assert refused.value.http_status == 502
    assert calls == []


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize(
    ("status", "detail"), [(422, "no_formula_recognized"), (500, "inference failed")]
)
def test_formulanet_failures_stay_provider_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, status: int, detail: str
):
    """422 means the model read nothing, not that the region holds no formula."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json=FORMULANET_VERSIONS)
        return httpx.Response(status, json={"detail": detail})

    cache = SpyCache()
    executor = formulanet_executor(tmp_path, monkeypatch, handler, cache)

    with pytest.raises(ProviderExecutionError) as failed:
        recognize(executor, version=version, provider_id="pp-formulanet")

    assert failed.value.http_status == 502
    assert failed.value.details["provider"] == "pp-formulanet"
    assert failed.value.details["status_code"] == status
    assert detail in failed.value.message
    assert cache.writes == []


@pytest.mark.parametrize("version", [1, 2])
def test_a_formulanet_timeout_stays_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
):
    executor = formulanet_executor(
        tmp_path,
        monkeypatch,
        sidecar(version=FORMULANET_VERSIONS, predict_error=httpx.ReadTimeout("slow")),
    )

    with pytest.raises(ProviderTimeoutError) as failed:
        recognize(executor, version=version, provider_id="pp-formulanet")

    assert failed.value.details["provider"] == "pp-formulanet"


@pytest.mark.parametrize("payload", [{}, {"latex": ""}, {"latex": "  "}])
def test_an_empty_formulanet_reading_is_invalid_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
):
    executor = formulanet_executor(
        tmp_path, monkeypatch, sidecar(payload, version=FORMULANET_VERSIONS)
    )

    with pytest.raises(ProviderOutputInvalidError):
        recognize(executor, provider_id="pp-formulanet")


def test_the_cache_separates_provider_model_and_contract_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cache = SpyCache()
    other_model = {**FORMULANET_VERSIONS, "model": "PP-FormulaNet_plus-L"}

    # Same crop and same reported versions, so only the provider id differs.
    patch_sidecar(monkeypatch, sidecar({"latex": "x + y"}, version=FORMULANET_VERSIONS))
    rapid, _ = executor_with(tmp_path, RapidLatexOcrProvider(descriptor()), cache)
    recognize(rapid)
    for versions, contract in (
        (FORMULANET_VERSIONS, 2),
        (FORMULANET_VERSIONS, 1),
        (other_model, 2),
    ):
        executor = formulanet_executor(
            tmp_path, monkeypatch, sidecar({"latex": "x + y"}, version=versions), cache
        )
        result = recognize(executor, version=contract, provider_id="pp-formulanet")
        assert result.provenance.cache_hit is False

    assert len(set(cache.writes)) == 4
    # The unchanged request still hits its own entry.
    assert recognize(executor, provider_id="pp-formulanet").provenance.cache_hit is True


def test_every_registered_math_provider_states_its_version_2_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The @2 decision of all three math adapters, in one place.

    ``math.recognize@2`` binds the two chip models, ``rapid-latex-ocr`` and
    ``pp-formulanet``, which serve the version; ``docling-math``, which the
    manifest does not bind, refuses it with 502 instead of serving a reading
    nobody bound it to (A11yDevs/acessilia#1131 §3.1). The registry's flat capability list is
    registration, not selection, which is why the refusal lives in the adapter.
    """
    from acessilia_toolbox.providers import create_adapter
    from acessilia_toolbox.providers.docling_math import DoclingMathProvider
    from acessilia_toolbox.providers.pp_formulanet import PPFormulaNetProvider
    from acessilia_toolbox.providers.rapid_latex_ocr import RapidLatexOcrProvider

    transport = httpx.MockTransport(sidecar({"latex": "x + y"}))

    def client(self: RapidLatexOcrProvider, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(transport=transport, base_url=self.base_url)

    monkeypatch.setattr(RapidLatexOcrProvider, "_client", client)
    monkeypatch.setattr(PPFormulaNetProvider, "_client", client)
    monkeypatch.setattr(DoclingMathProvider, "_client", client)
    bound = {binding.id for binding in CAPABILITIES.get("math.recognize", 2).providers}

    decisions = {"rapid-latex-ocr": True, "docling-math": False, "pp-formulanet": True}
    assert bound == {provider for provider, serves in decisions.items() if serves}

    for provider_id, serves in decisions.items():
        executor = CapabilityExecutor(
            CAPABILITIES,
            ProviderRegistry([descriptor(id=provider_id, version="0.1")]),
            create_adapter,
            store=FilesystemArtifactStore(tmp_path),
        )
        if serves:
            result = recognize(executor, provider_id=provider_id)
            assert result.provider == provider_id
            continue
        with pytest.raises(ProviderExecutionError) as refused:
            recognize(executor, provider_id=provider_id)
        assert refused.value.http_status == 502
        assert refused.value.details["provider"] == provider_id


def test_page_level_providers_refuse_the_new_version(tmp_path: Path):
    """docling-math answers a page of formulas, not a region; it fails loudly."""
    from acessilia_toolbox.providers.docling_math import DoclingMathProvider
    adapter = DoclingMathProvider(descriptor(id="docling-math", capabilities=["math.recognize"]))
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(sidecar({"latex": "x + y"})), base_url="http://docling"
    )
    executor = CapabilityExecutor(
        CAPABILITIES,
        ProviderRegistry([adapter.descriptor]),
        lambda _: adapter,
        store=FilesystemArtifactStore(tmp_path),
    )

    with pytest.raises(ProviderExecutionError) as refused:
        recognize(executor, provider_id="docling-math")

    assert refused.value.http_status == 502
    assert refused.value.details["provider"] == "docling-math"


# ── Versioned provider selection ───────────────────────────────────────


def test_the_two_versions_are_selected_and_served_independently(tmp_path: Path):
    """The adapter serves both versions; the manifest decides which is bound."""
    adapter = adapter_for(sidecar({"latex": "x + y"}))
    executor, _ = executor_with(tmp_path, adapter)

    assert recognize(executor, version=1).capability == "math.recognize@1"
    assert recognize(executor, version=2).capability == "math.recognize@2"
    assert recognize(executor, version=2).document["contract"] == "math-recognition@2"


def test_an_unsupported_newer_version_is_refused_loudly():
    """A newer contract is never answered with an older one."""
    adapter = adapter_for(sidecar({"latex": "x + y"}))

    with pytest.raises(ProviderExecutionError) as refused:
        adapter.execute(
            "math.recognize",
            b"crop-bytes",
            filename="crop.png",
            media_type="image/png",
            capability_version=3,
        )

    assert refused.value.http_status == 502
    assert "math.recognize@3" in refused.value.message


# ── Cache identity and the cache-observed provenance ───────────────────


def test_the_shared_algorithm_version_is_bound_to_the_new_pair_only():
    adapter = adapter_for(sidecar({"latex": "x + y"}))

    version_2 = adapter.reported_versions(capability_version=2)
    version_1 = adapter.reported_versions(capability_version=1)

    assert version_2 is not None and version_2["docstruct"] == DOCSTRUCT_VERSION
    # Version 1 keeps exactly the components it published, so its keys are stable.
    assert version_1 is not None and "docstruct" not in version_1
    assert "docstruct" not in adapter.versions()


def test_a_cache_hit_records_what_only_the_cache_can_assert(tmp_path: Path):
    """§3.3 / R10: the provider claims remote_ocr; the hit claims cache_only."""
    executor, cache = executor_with(tmp_path, adapter_for(sidecar({"latex": "x + y"})))

    fresh = recognize(executor)
    stored = dict(cache.entries[cache.writes[0]])
    hit = recognize(executor)

    assert fresh.provenance.cache_hit is False
    assert fresh.document["provenance"]["cache_hit"] is False
    assert fresh.document["provenance"]["recognition_mode"] == "remote_ocr"

    assert hit.provenance.cache_hit is True
    assert hit.document["provenance"]["cache_hit"] is True
    assert hit.document["provenance"]["recognition_mode"] == "cache_only"
    VALIDATOR.validate(hit.document)
    # The stored entry is not rewritten: only the served copy records the hit.
    assert stored["document"]["provenance"]["recognition_mode"] == "remote_ocr"


def test_an_absent_or_missing_declaration_records_nothing():
    manifest = CAPABILITIES.get("math.recognize", 1)

    assert declared_fields(adapter_for(sidecar({})), manifest) is None
    assert declared_fields(object(), manifest) is None


def test_a_declaration_the_document_cannot_carry_is_a_configuration_error():
    manifest = CAPABILITIES.get("math.recognize", 2)
    adapter = adapter_for(sidecar({}))
    result = recognize_document_result()

    with pytest.raises(ConfigurationError):
        apply_cache_observed(adapter, manifest, result)


def recognize_document_result():
    from acessilia_toolbox.core.result_builder import CapabilityResult

    return CapabilityResult(
        capability="math.recognize@2",
        provider="rapid-latex-ocr",
        document={"contract": "math-recognition@2"},
        provenance=build_provenance(),
    )


def build_provenance():
    from datetime import UTC, datetime

    from acessilia_toolbox.core.provenance import ExecutionProvenance

    return ExecutionProvenance(
        capability="math.recognize",
        capability_version=2,
        provider="rapid-latex-ocr",
        provider_version="0.1.0",
        parameters_hash="sha256:" + "b" * 64,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        duration_ms=1,
    )


# ── Request contract ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "parameters",
    [
        {"unknown": 1},
        {"separate_equation_number": "yes"},
        {"text_layer_hint": 3},
        {"region_target": "doc-1"},
        {"region_target": {**REGION_TARGET, "extra": 1}},
        {"region_target": {k: v for k, v in REGION_TARGET.items() if k != "revision"}},
        {"region_target": {**REGION_TARGET, "page": 0}},
        {"region_target": {**REGION_TARGET, "bbox": [10.0, 20.0, 5.0, 80.0]}},
        {"region_target": {**REGION_TARGET, "bbox": [-1.0, 20.0, 5.0, 80.0]}},
        {"region_target": {**REGION_TARGET, "bbox": [10.0, 20.0, 5.0]}},
        {"region_target": {**REGION_TARGET, "scale": True}},
        {"region_target": {**REGION_TARGET, "input_digest": "sha256:abc"}},
    ],
    ids=[
        "unknown-parameter",
        "non-boolean-flag",
        "non-string-hint",
        "target-not-an-object",
        "target-unknown-field",
        "target-missing-field",
        "target-page-zero",
        "target-inverted-bbox",
        "target-negative-bbox",
        "target-bbox-not-four",
        "target-scale-boolean",
        "target-digest-malformed",
    ],
)
def test_an_invalid_request_is_refused_before_the_sidecar_is_called(
    tmp_path: Path, parameters: dict[str, Any]
) -> None:
    received: list[bytes] = []
    executor, cache = executor_with(
        tmp_path, adapter_for(sidecar({"latex": "x + y"}, requests=received))
    )

    with pytest.raises(InvalidInputError) as refused:
        recognize(executor, parameters=parameters)

    assert refused.value.http_status == 400
    assert received == []
    assert cache.writes == []


def test_the_parameter_object_is_closed():
    assert {
        "region_target", "text_layer_hint", "separate_equation_number", "auto_rotate",
    } == math_recognize.PARAMETERS


def test_the_shared_auto_rotate_switch_stays_available():
    request = parse_math_recognize_v2_request(
        media_type="image/png", parameters={"auto_rotate": True}
    )

    assert request.parameters["auto_rotate"] is True
    assert request.region_target is None


# ── Equation number and text-layer agreement ───────────────────────────


def test_a_trailing_equation_number_is_separated_by_default(tmp_path: Path):
    document = run(tmp_path, {"latex": r"x + y \tag{1}"}).document

    assert document["equation_number"] == {"label": "1", "stripped_latex": "x + y"}
    assert [candidate["latex"] for candidate in document["candidates"]] == ["x + y"]
    VALIDATOR.validate(document)


def test_the_number_stays_in_the_reading_when_separation_is_declined(tmp_path: Path):
    document = run(
        tmp_path,
        {"latex": r"x + y \tag{1}"},
        parameters={"separate_equation_number": False},
    ).document

    assert document["equation_number"] == {"label": "", "stripped_latex": r"x + y \tag{1}"}
    assert document["candidates"][0]["latex"] == r"x + y \tag{1}"


def test_a_reading_without_a_number_reports_an_empty_label(tmp_path: Path):
    document = run(tmp_path, {"latex": "x + y"}).document

    assert document["equation_number"] == {"label": "", "stripped_latex": "x + y"}


def test_the_text_layer_agreement_is_an_observation_not_a_verdict(tmp_path: Path):
    with_hint = run(
        tmp_path, {"latex": "x + y"}, parameters={"text_layer_hint": "x + y"}
    ).document
    without_hint = run(tmp_path, {"latex": "x + y"}).document

    agreement = with_hint["candidates"][0]["text_layer_agreement"]
    assert isinstance(agreement, float)
    assert agreement == pytest.approx(1.0)
    # No hint is no observation, never a fabricated disagreement.
    assert without_hint["candidates"][0]["text_layer_agreement"] is None


def test_a_disagreeing_reading_is_reported_with_a_low_score(tmp_path: Path):
    document = run(
        tmp_path, {"latex": "x + y"}, parameters={"text_layer_hint": "a b c"}
    ).document

    score = document["candidates"][0]["text_layer_agreement"]
    assert score is not None and score < 0.5


def test_outer_delimiters_are_stripped_from_the_reading(tmp_path: Path):
    document = run(tmp_path, {"latex": "$x + y$"}).document

    assert document["candidates"][0]["latex"] == "x + y"


def test_an_unreported_confidence_stays_null(tmp_path: Path):
    document = run(tmp_path, {"latex": "x + y"}).document

    assert document["candidates"][0]["confidence"] is None


# ── Error taxonomy and cancellation ───────────────────────────────────


def test_an_unsupported_media_type_is_415(tmp_path: Path):
    executor, _ = executor_with(tmp_path, adapter_for(sidecar({"latex": "x + y"})))

    with pytest.raises(UnsupportedMediaTypeError) as refused:
        recognize(executor, media_type="application/pdf")

    assert refused.value.http_status == 415


def test_an_unreachable_sidecar_is_503(tmp_path: Path):
    executor, cache = executor_with(
        tmp_path, adapter_for(sidecar(predict_error=httpx.ConnectError("down")))
    )

    with pytest.raises(ProviderUnavailableError) as refused:
        recognize(executor)

    assert refused.value.http_status == 503
    assert cache.writes == []


def test_a_sidecar_failure_is_502(tmp_path: Path):
    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json=PROVIDER_VERSION_HEADER)
        return httpx.Response(500, json={"detail": "model crashed"})

    executor, _ = executor_with(tmp_path, adapter_for(failing))

    with pytest.raises(ProviderExecutionError) as refused:
        recognize(executor)

    assert refused.value.http_status == 502


def test_cancellation_is_terminal_and_publishes_no_result(tmp_path: Path):
    """409 operation_cancelled, never 499, and never a fallback (§3.3, ADR-0035)."""
    received: list[bytes] = []
    executor, cache = executor_with(
        tmp_path, adapter_for(sidecar({"latex": "x + y"}, requests=received))
    )
    operation = Operation(
        operation_id="op-c08-b", task_id="task-c08-b", attempt_id=None,
        capability_id="math.recognize",
    )
    operation.cancel_event.set()

    with pytest.raises(OperationCancelledError) as cancelled:
        recognize(executor, operation=operation)

    assert cancelled.value.http_status == 409
    assert cancelled.value.code == "operation_cancelled"
    assert received == []
    assert cache.writes == []


def test_the_published_timeout_is_the_hint_and_the_descriptor():
    manifest = CAPABILITIES.get("math.recognize", 2)

    assert manifest.execution.timeout_hint_seconds == 60
    assert descriptor().timeout_seconds == 60
