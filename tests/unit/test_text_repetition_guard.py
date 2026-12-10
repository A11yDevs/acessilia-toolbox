"""Bounded repetition guard through its contract and real executor (A11yDevs/acessilia#981)."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import jsonschema
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    UnsupportedMediaTypeError,
    UploadTooLargeError,
)
from acessilia_toolbox.core.fingerprint import fingerprint_bytes, fingerprint_parameters
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.operations.text_batch import MAX_PAYLOAD_BYTES, MAX_TARGETS
from acessilia_toolbox.operations.text_repetition import (
    RepetitionGuardRequest,
    RepetitionGuardResult,
    guard_repetition,
)
from acessilia_toolbox.providers import create_adapter, docstruct_text
from acessilia_toolbox.providers.docstruct_text import (
    REPETITION_CAPABILITY as CAPABILITY,
)
from acessilia_toolbox.providers.docstruct_text import DocstructRepetitionProvider

ROOT = Path(__file__).resolve().parents[2]
LOOP = "5 5 5 5 5 5 5 end"


def descriptor() -> ProviderDescriptor:
    return ProviderRegistry.from_file(ROOT / "providers-config.yaml").resolve(
        CAPABILITY, "docstruct-repetition"
    )


def payload(text: str | None = LOOP) -> bytes:
    return json.dumps({"targets": [{"id": "b1", "text": text}]}, ensure_ascii=False).encode()


def execute(data: bytes, **kwargs):
    return DocstructRepetitionProvider(descriptor()).execute(
        CAPABILITY, data, filename="batch.json", media_type="application/json", **kwargs
    )


@pytest.mark.parametrize(
    "case",
    json.loads((ROOT / "tests/fixtures/repetition-guard-legacy.json").read_text())["cases"],
    ids=lambda case: case["name"],
)
def test_observations_preserve_the_recorded_core_handler_outcome(case):
    """Applied as the core's handler applies its own result: the text and
    ``metadata.repetition_guard`` only when tokens were cut, success only when
    some target lost one."""
    targets = [{"id": item["id"], "text": item["text"]} for item in case["input"]]
    result = execute(json.dumps({"targets": targets}, ensure_ascii=False).encode()).document
    applied = []
    for before, observation in zip(case["input"], result["results"], strict=True):
        assert observation["id"] == before["id"]
        text, metadata = before["text"], dict(before["metadata"])
        if observation["tokens_cut"]:
            text = observation["text"]
            metadata["repetition_guard"] = {"tokens_cut": observation["tokens_cut"]}
        else:
            assert observation["text"] == before["text"]
        applied.append({"id": observation["id"], "text": text, "metadata": metadata})
    assert applied == case["output"]
    assert bool(result["tokens_cut"]) is case["success"] is case["validated"]
    assert {key: result[key] for key in ("processed_count", "changed_count", "tokens_cut")} == case[
        "counts"
    ]


def test_a_batch_keeps_order_and_empty_values_without_mutating_input():
    request = RepetitionGuardRequest.model_validate(
        {"targets": [{"id": "z", "text": LOOP}, {"id": "a", "text": None}, {"id": "m", "text": ""}]}
    )
    before = request.model_dump()
    result = guard_repetition(request)
    assert request.model_dump() == before
    assert [item.id for item in result.results] == ["z", "a", "m"]
    assert [(item.text, item.processed, item.tokens_cut) for item in result.results] == [
        ("5 end", True, 6),
        (None, False, 0),
        ("", False, 0),
    ]
    assert (result.processed_count, result.changed_count, result.tokens_cut) == (1, 1, 6)
    assert result.results[0].input_fingerprint == fingerprint_parameters({"id": "z", "text": LOOP})


def test_one_call_is_one_pass_because_the_guard_is_not_idempotent():
    looped = " ".join(["a a a a a a b"] * 5)
    first = execute(payload(looped)).document["results"][0]
    second = execute(payload(first["text"])).document["results"][0]
    assert first["text"] == "a b a b a b a b a b"
    assert second["tokens_cut"] > 0, "a second pass cuts again: callers must apply once"


@pytest.mark.parametrize(
    ("source", "expected", "cut"),
    [
        (LOOP, "5 end", 6),
        ("no loop here", "no loop here", 0),
        ("$$ x x x x x x $$", "$$ x x x x x x $$", 0),
        (" ", " ", 0),
        ("", "", 0),
        (None, None, 0),
    ],
)
def test_a_real_result_matches_its_published_schema_and_input_fingerprint(source, expected, cut):
    result = execute(payload(source)).document
    assert result == {
        "results": [
            {
                "id": "b1",
                "text": expected,
                "input_fingerprint": fingerprint_parameters({"id": "b1", "text": source}),
                "processed": bool(source),
                "tokens_cut": cut,
            }
        ],
        "processed_count": int(bool(source)),
        "changed_count": int(bool(cut)),
        "tokens_cut": cut,
    }
    jsonschema.validate(
        result, json.loads((ROOT / "schemas/repetition-guard-result@1.json").read_text())
    )


def test_null_and_empty_text_keep_distinct_input_fingerprints():
    result = guard_repetition(
        RepetitionGuardRequest.model_validate(
            {"targets": [{"id": "a", "text": None}, {"id": "b", "text": ""}]}
        )
    )
    assert [item.input_fingerprint for item in result.results] == [
        fingerprint_parameters({"id": "a", "text": None}),
        fingerprint_parameters({"id": "b", "text": ""}),
    ]
    assert not hasattr(result.results[0], "fingerprint")


def test_an_empty_batch_returns_observations_without_deciding_workflow_success():
    assert execute(b'{"targets":[]}').document == {
        "results": [],
        "processed_count": 0,
        "changed_count": 0,
        "tokens_cut": 0,
    }


@pytest.mark.parametrize(
    "data",
    [
        b"{}",
        b'{"targets":null}',
        b'{"targets":',
        b"\xff",
        b'{"targets":[],"targets":[]}',
        b"[]",
        b'{"targets":[{"id":"a","text":NaN}]}',
        b'{"targets":[{"id":"a","text":Infinity}]}',
        b'{"targets":[{"id":"a","text":1e999}]}',
        b'{"targets":[{"id":1,"text":"x"}]}',
        b'{"targets":[{"id":"\\ud800","text":"x"}]}',
        b'{"targets":[{"id":"a","text":true}]}',
        b'{"targets":[{"id":"","text":"x"}]}',
        b'{"targets":[{"id":"a"}]}',
        b'{"targets":[{"id":"a","text":"x","reps":2}]}',
        b'{"targets":[{"id":"a","text":"x"},{"id":"a","text":"y"}]}',
        b'{"targets":[{"id":"a","text":"\\ud800"}]}',
        b'{"targets":[],"obligations":[]}',
        b"[" * 2000 + b"]" * 2000,
    ],
)
def test_invalid_requests_fail_before_the_algorithm(monkeypatch, data):
    algorithm = Mock()
    monkeypatch.setattr(docstruct_text, "guard_repetition", algorithm)
    with pytest.raises(InvalidInputError, match="invalid repetition-guard request"):
        execute(data)
    algorithm.assert_not_called()


def test_item_and_byte_limits_are_enforced():
    targets = [{"id": str(i), "text": "x"} for i in range(MAX_TARGETS)]
    assert (
        execute(json.dumps({"targets": targets}).encode()).document["processed_count"]
        == MAX_TARGETS
    )
    targets.append({"id": "overflow", "text": "x"})
    with pytest.raises(InvalidInputError):
        execute(json.dumps({"targets": targets}).encode())
    with pytest.raises(UploadTooLargeError, match="repetition guard input exceeds"):
        execute(payload("é" * MAX_PAYLOAD_BYTES))


def test_exact_byte_limit_is_accepted():
    data = payload("x")
    data += b" " * (MAX_PAYLOAD_BYTES - len(data))
    assert execute(data).document["processed_count"] == 1


def test_parameters_and_unsupported_capability_versions_are_explicit_errors():
    with pytest.raises(InvalidInputError):
        execute(payload(), parameters={"reps": 2})
    with pytest.raises(ProviderExecutionError):
        execute(payload(), capability_version=2)
    provider = DocstructRepetitionProvider(descriptor())
    with pytest.raises(ProviderExecutionError):
        provider.execute(
            "document.text.normalize", payload(), filename="x.json", media_type="application/json"
        )
    with pytest.raises(UnsupportedMediaTypeError):
        provider.execute(CAPABILITY, payload(), filename="x.txt", media_type="text/plain")


def test_algorithm_failure_and_expired_budget_publish_no_partial_result(monkeypatch):
    original = docstruct_text.guard_repetition
    monkeypatch.setattr(docstruct_text, "guard_repetition", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(ProviderExecutionError, match="repetition guard failed"):
        execute(payload())
    monkeypatch.setattr(docstruct_text, "guard_repetition", original)
    # Half the time in parsing, half in the algorithm: the budget covers both.
    clock = iter([0.0, 3.0, 10.0, 13.0])
    monkeypatch.setattr(docstruct_text, "perf_counter", lambda: next(clock))
    with pytest.raises(ProviderTimeoutError):
        execute(payload())


def test_provenance_and_cache_bind_input_and_versions():
    from tests.unit.test_executor import DictCache

    from acessilia_toolbox.core.executor import CapabilityExecutor

    runtime = CapabilityExecutor(
        CapabilityRegistry.from_directory(ROOT / "capabilities"),
        ProviderRegistry([descriptor()]),
        create_adapter,
        cache=DictCache(),
    )
    first = runtime.execute(
        CAPABILITY, payload(), filename="batch.json", media_type="application/json"
    )
    repeated = runtime.execute(
        CAPABILITY, payload(), filename="batch.json", media_type="application/json"
    )
    assert repeated.document == first.document and repeated.provenance.cache_hit
    assert first.provenance.input_fingerprints == [fingerprint_bytes(payload())]
    assert first.provenance.provider_version == "1.0.0"
    versions = first.provenance.model_versions
    assert versions["docstruct"] == versions["guard_page"] == importlib.metadata.version(
        "acessilia-docstruct"
    )
    assert versions["runtime"]
    assert "norm_fix" not in versions


def test_schemas_are_generated_from_the_operational_dtos():
    script = ROOT / "scripts/export_text_batch_schemas.py"
    spec = importlib.util.spec_from_file_location("export_text_batches", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    outputs = module.outputs()
    assert {
        ROOT / "schemas/repetition-guard-request@1.json",
        ROOT / "schemas/repetition-guard-result@1.json",
    } <= set(outputs)
    for path, content in outputs.items():
        assert path.read_text(encoding="utf-8") == content
    invalid = {
        "results": [
            {
                "id": "a",
                "text": "x",
                "input_fingerprint": "sha256:" + "0" * 64,
                "processed": False,
                "tokens_cut": 1,
            }
        ],
        "processed_count": 0,
        "changed_count": 1,
        "tokens_cut": 1,
    }
    with pytest.raises(ValidationError, match="unprocessed target"):
        RepetitionGuardResult.model_validate(invalid)


def _observation(id_: str = "a", tokens_cut: int = 2) -> dict:
    return {
        "id": id_,
        "text": "x",
        "input_fingerprint": "sha256:" + "0" * 64,
        "processed": True,
        "tokens_cut": tokens_cut,
    }


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (
            {
                "results": [_observation(), _observation()],
                "processed_count": 2,
                "changed_count": 2,
                "tokens_cut": 4,
            },
            "result ids must be unique",
        ),
        (
            {
                "results": [_observation()],
                "processed_count": 0,
                "changed_count": 1,
                "tokens_cut": 2,
            },
            "processed_count",
        ),
        (
            {
                "results": [_observation()],
                "processed_count": 1,
                "changed_count": 0,
                "tokens_cut": 2,
            },
            "changed_count",
        ),
        (
            {
                "results": [_observation()],
                "processed_count": 1,
                "changed_count": 1,
                "tokens_cut": 3,
            },
            "tokens_cut does not match",
        ),
    ],
    ids=["duplicate-ids", "processed-count", "changed-count", "tokens-cut"],
)
def test_result_validators_reject_each_inconsistency(result, message):
    with pytest.raises(ValidationError, match=message):
        RepetitionGuardResult.model_validate(result)


def test_authenticated_rest_uses_real_dispatch(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "repetition-test-key")
    with TestClient(
        create_app(
            CapabilityRegistry.from_directory(ROOT / "capabilities"),
            ProviderRegistry([descriptor()]),
        )
    ) as client:
        endpoint = f"/v1/capabilities/{CAPABILITY}:execute"
        files = {"file": ("batch.json", payload(), "application/json")}
        assert client.post(endpoint, files=files).status_code == 401
        headers = {"Authorization": "Bearer repetition-test-key"}
        response = client.post(
            endpoint,
            files=files,
            headers=headers,
            data={"version": "1", "provider": "docstruct-repetition"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["document"]["results"][0]["text"] == "5 end"
        assert response.json()["capability"] == f"{CAPABILITY}@1"
