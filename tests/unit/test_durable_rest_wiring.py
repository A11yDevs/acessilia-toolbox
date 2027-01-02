"""REST execution/cancellation driven by the DurableOperationStore (#255 wiring).

Real HTTP requests against ``acessilia_toolbox.api.app.create_app`` with an
opt-in durable store configured — not direct calls into the store or into
private REST helpers. Covers: idempotent admission/replay without
re-executing the provider, the authenticated identity surface
(``X-Acessilia-Authority-Id`` / ``...-Expected``), cancellation preserved
across the durable path (ADR-0035), invalid input still refused before
admission (ADR-0040 ``observe`` default untouched), and restart recovery
across two independent app/store instances pointed at the same database file.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from tests.fixtures.documents import FakeDocument, body_root, item, provenance
from tests.fixtures.durable_rest import (
    ENDPOINT,
    HEADERS,
    PAYLOAD,
    PDF,
    _qualified_sqlite_if_older_host,  # noqa: F401
    build_app,
)
from tests.fixtures.durable_rest import client as client
from tests.fixtures.execution import CAPABILITY, StubProvider

from acessilia_toolbox.api.durable_wiring import AUTHORITY_ID_EXPECTED_HEADER, AUTHORITY_ID_HEADER
from acessilia_toolbox.api.schemas import ExecutionResponse
from acessilia_toolbox.core.artifact import ArtifactRef
from acessilia_toolbox.core.errors import OperationNotFoundError, ProviderUnavailableError
from acessilia_toolbox.core.fingerprint import canonical_json
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.core.result_builder import CapabilityResult
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


def invoke(client, *, headers=None, content=PAYLOAD, fields=None):
    data = {"provider": "stub", "version": "1", **(fields or {})}
    return client.post(
        ENDPOINT,
        files={"file": ("doc.pdf", content, PDF)},
        data=data,
        headers={**HEADERS, **(headers or {})},
    )


def test_execute_admits_durably_and_reports_authority_header(client) -> None:
    response = invoke(client)
    assert response.status_code == 200, response.text
    store = client.app.state.test_durable_store
    assert response.headers[AUTHORITY_ID_HEADER] == store.authority_id
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "finished"
    assert len(client.app.state.test_calls) == 1


def test_identical_retry_replays_without_reexecuting_the_provider(client) -> None:
    first = invoke(client)
    assert first.status_code == 200, first.text
    second = invoke(client, headers={"X-Acessilia-Attempt-Id": "attempt-2"})
    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(client.app.state.test_calls) == 1


def _answer_with(client, monkeypatch, artifacts, size: int) -> None:
    """Keep the artifacts in ``artifacts`` and answer with a document over ``size`` bytes."""
    executor = client.app.state.executor
    monkeypatch.setattr(executor, "_store", artifacts)
    execute = StubProvider.execute
    items = [
        body_root(),
        item("title", "#/texts/0", text="é" * (size // 2), level=1, prov=[provenance()]),
    ]

    def large(self, *args, **kwargs):
        return replace(execute(self, *args, **kwargs), document=FakeDocument(items))

    monkeypatch.setattr(StubProvider, "execute", large)


@pytest.mark.parametrize("size", [1_000, 70_000, 2_000_000])
def test_a_large_synchronous_result_is_delivered_and_replayed(
    client, monkeypatch, tmp_path, size
) -> None:
    """The store keeps up to 64 KiB inline; a larger result is kept by reference.

    The final document of a five-page PDF is already about 130 KB.
    """
    _answer_with(client, monkeypatch, FilesystemArtifactStore(tmp_path / "artifacts"), size)
    first = invoke(client)
    assert first.status_code == 200, first.text
    store = client.app.state.test_durable_store
    identity = {"task_id": HEADERS["X-Acessilia-Task-Id"]}
    result = store.get_result(HEADERS["X-Acessilia-Operation-Id"], **identity)
    by_reference = size > store.config.max_inline_result_bytes
    assert (result.result_inline is None) is by_reference
    assert (result.result_artifact_id is not None) is by_reference
    if by_reference:
        assert store.is_artifact_protected(result.result_artifact_id)

    again = invoke(client, headers={"X-Acessilia-Attempt-Id": "attempt-2"})
    assert again.status_code == 200 and again.json() == first.json()
    recovered = client.get(
        f"/v1/operations/{HEADERS['X-Acessilia-Operation-Id']}/result", headers=HEADERS
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["document"] == first.json()["document"]
    assert len(client.app.state.test_calls) == 1


def test_a_large_result_that_cannot_be_kept_fails_and_frees_its_slot(
    client, monkeypatch, tmp_path
) -> None:
    """A result nobody could recover is not reported as a success."""

    class Unwritable(FilesystemArtifactStore):
        def put(self, *args, **kwargs):
            raise ProviderUnavailableError("artifact storage is unavailable")

    _answer_with(client, monkeypatch, Unwritable(tmp_path / "artifacts"), 70_000)
    response = invoke(client)
    assert response.status_code >= 400, response.text
    assert response.json()["details"]["terminal"] is True
    store = client.app.state.test_durable_store
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "failed"
    assert record.physical_execution == "drained"


def _stub_provenance() -> ExecutionProvenance:
    stamp = datetime(2026, 9, 6, tzinfo=UTC)
    return ExecutionProvenance(
        capability=CAPABILITY,
        capability_version=1,
        provider="stub",
        provider_version="1.0.0",
        parameters_hash="sha256:" + "0" * 64,
        started_at=stamp,
        completed_at=stamp,
        duration_ms=7,
    )


def _result_of_envelope_size(size: int) -> CapabilityResult:
    provenance = _stub_provenance()

    def response_for(document: dict[str, str]) -> ExecutionResponse:
        return ExecutionResponse(
            status="succeeded",
            capability=CAPABILITY,
            provider="stub",
            artifacts=[],
            document=document,
            provenance=provenance,
        )

    overhead = len(
        canonical_json(
            response_for({"text": ""}).model_dump(mode="json"), allow_nan=False
        ).encode("utf-8")
    )
    assert size > overhead
    document = {"text": "x" * (size - overhead)}
    envelope = response_for(document)
    encoded = canonical_json(envelope.model_dump(mode="json"), allow_nan=False).encode("utf-8")
    assert len(encoded) == size
    return CapabilityResult(
        status="succeeded",
        capability=CAPABILITY,
        provider="stub",
        artifacts=[],
        document=document,
        provenance=provenance,
    )


def test_exact_inline_boundary_stays_inline_and_one_byte_more_is_by_reference(
    client, monkeypatch, tmp_path
) -> None:
    store = client.app.state.test_durable_store
    monkeypatch.setattr(
        client.app.state.executor,
        "_store",
        FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    limit = store.config.max_inline_result_bytes
    results = {
        "op-inline-exact": _result_of_envelope_size(limit),
        "op-inline-over": _result_of_envelope_size(limit + 1),
    }

    def execute(*args, **kwargs):
        return results[kwargs["operation"].operation_id]

    monkeypatch.setattr(client.app.state.executor, "execute", execute)
    task_id = HEADERS["X-Acessilia-Task-Id"]

    exact = invoke(client, headers={"X-Acessilia-Operation-Id": "op-inline-exact"})
    assert exact.status_code == 200, exact.text
    exact_result = store.get_result("op-inline-exact", task_id=task_id)
    assert exact_result.result_inline is not None
    assert exact_result.result_artifact_id is None
    assert len(
        canonical_json(exact_result.result_inline, allow_nan=False).encode("utf-8")
    ) == limit

    over = invoke(client, headers={"X-Acessilia-Operation-Id": "op-inline-over"})
    assert over.status_code == 200, over.text
    over_result = store.get_result("op-inline-over", task_id=task_id)
    assert over_result.result_inline is None
    assert over_result.result_artifact_id is not None
    assert store.is_artifact_protected(over_result.result_artifact_id)


def test_synchronous_result_serialization_and_size_check_run_off_event_loop(
    client, monkeypatch
) -> None:
    from acessilia_toolbox.api import durable_wiring

    store = client.app.state.test_durable_store
    original_serialize = durable_wiring.serialize_response
    original_fits_inline = store.fits_inline
    calls: list[tuple[str, int]] = []

    def recording_serialize(response):
        calls.append(("serialize", threading.get_ident()))
        return original_serialize(response)

    def recording_fits_inline(payload):
        calls.append(("fits_inline", threading.get_ident()))
        return original_fits_inline(payload)

    monkeypatch.setattr(durable_wiring, "serialize_response", recording_serialize)
    monkeypatch.setattr(store, "fits_inline", recording_fits_inline)
    event_loop_threads: list[int] = []

    async def run() -> None:
        event_loop_threads.append(threading.get_ident())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(client.app), base_url="http://test"
        ) as api:
            response = await api.post(
                ENDPOINT,
                files={"file": ("doc.pdf", PAYLOAD, PDF)},
                data={"provider": "stub", "version": "1"},
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text

    asyncio.run(run())
    assert [name for name, _ in calls] == ["serialize", "fits_inline"]
    assert all(thread_id != event_loop_threads[0] for _, thread_id in calls)


def test_synchronous_result_over_64_mib_is_refused_and_frees_its_slot(
    client, monkeypatch
) -> None:
    from acessilia_toolbox.api.durable_results import MAX_RESULT_BYTES

    store = client.app.state.test_durable_store
    result = CapabilityResult(
        status="succeeded",
        capability=CAPABILITY,
        provider="stub",
        artifacts=[],
        document={"text": "x" * (MAX_RESULT_BYTES + 1)},
        provenance=_stub_provenance(),
    )

    def execute(*args, **kwargs):
        return result

    monkeypatch.setattr(client.app.state.executor, "execute", execute)
    response = invoke(client)
    assert response.status_code == 502, response.text
    assert response.json()["code"] == "provider_execution_failed"
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "failed"
    assert record.physical_execution == "drained"
    assert store.count_physical_slots_in_use().total_occupied == 0


def test_conflicting_retry_preserves_legacy_error_and_versions_durable_conflict(client) -> None:
    """Legacy sync stays compatible; the candidate profile versions conflicts."""
    first = invoke(client)
    assert first.status_code == 200, first.text
    changed = invoke(client, fields={"version": "2"})
    assert changed.status_code == 400, changed.text
    assert changed.json()["code"] == "invalid_input"
    versioned = invoke(
        client,
        fields={"version": "2"},
        headers={"X-Acessilia-Operations-Profile": "operations.v1-candidate"},
    )
    assert versioned.status_code == 409
    assert versioned.json()["code"] == "operation_conflict"
    assert len(client.app.state.test_calls) == 1


def test_authority_expected_header_mismatch_fails_closed_with_current_authority(client) -> None:
    response = invoke(client, headers={AUTHORITY_ID_EXPECTED_HEADER: "a-stale-authority"})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "authority_mismatch"
    # Even on the error path, the CURRENT authority is disclosed so the caller
    # can decide whether to resume against it (fail-closed, not silent).
    store = client.app.state.test_durable_store
    assert response.headers[AUTHORITY_ID_HEADER] == store.authority_id
    assert len(client.app.state.test_calls) == 0


def test_authority_expected_header_match_admits_normally(client) -> None:
    authority_id = client.app.state.test_durable_store.authority_id
    response = invoke(client, headers={AUTHORITY_ID_EXPECTED_HEADER: authority_id})
    assert response.status_code == 200, response.text


def test_invalid_parameters_are_refused_before_durable_admission(client) -> None:
    deep_parameters = '{"x": [' + ("[" * 64) + "0" + ("]" * 64) + "]}"
    response = invoke(client, fields={"parameters": deep_parameters})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "invalid_input"
    assert len(client.app.state.test_calls) == 0
    store = client.app.state.test_durable_store
    with pytest.raises(OperationNotFoundError):
        store.get_operation(
            HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
        )


def test_retained_artifact_replay_does_not_retrieve_input_again(client, monkeypatch) -> None:
    artifact = ArtifactRef.of(PAYLOAD, filename="doc.pdf", media_type=PDF)
    calls = []

    def retrieve(artifact_id, destination, **kwargs):
        calls.append(artifact_id)
        destination.write(PAYLOAD)
        destination.seek(0)
        return artifact

    monkeypatch.setattr(client.app.state.executor, "retrieve_artifact_to", retrieve)
    data = {"artifact_id": artifact.artifact_id, "provider": "stub", "version": "1"}
    first = client.post(ENDPOINT, data=data, headers=HEADERS)
    assert first.status_code == 200, first.text

    def unavailable(*args, **kwargs):
        raise AssertionError("a retained terminal outcome must not reopen the original input")

    monkeypatch.setattr(client.app.state.executor, "retrieve_artifact_to", unavailable)
    retried = client.post(ENDPOINT, data=data, headers=HEADERS)
    assert retried.status_code == 200 and retried.json() == first.json()
    assert calls == [artifact.artifact_id]


def test_upload_identity_keeps_filename_distinct(client) -> None:
    assert invoke(client).status_code == 200
    changed = client.post(
        ENDPOINT,
        files={"file": ("different.pdf", PAYLOAD, PDF)},
        data={"provider": "stub", "version": "1"},
        headers=HEADERS,
    )
    assert changed.status_code == 400
    assert len(client.app.state.test_calls) == 1


def test_named_artifact_upload_refuses_instead_of_creating_volatile_operation(client) -> None:
    class ForbiddenRegistry:
        def __getattr__(self, name):
            raise AssertionError(f"durable deployment fell back to volatile state: {name}")

    client.app.state.operations = ForbiddenRegistry()
    response = client.post(
        "/v1/artifacts",
        files={"file": ("doc.pdf", PAYLOAD, PDF)},
        headers=HEADERS,
    )
    assert response.status_code == 503
    assert response.json()["code"] == "operation_authority_unavailable"
    assert response.json()["details"]["admission_committed"] is False


def test_http_owner_renews_lease_while_provider_is_running(client, monkeypatch) -> None:
    from acessilia_toolbox.api import durable_wiring

    store = client.app.state.test_durable_store
    acquire = store.acquire
    execute = client.app.state.executor.execute
    entered = threading.Event()
    release = threading.Event()

    def short_lease(**kwargs):
        return acquire(**kwargs, lease_ttl_s=0.2)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return execute(*args, **kwargs)

    monkeypatch.setattr(store, "acquire", short_lease)
    monkeypatch.setattr(durable_wiring, "_LEASE_RENEWAL_INTERVAL_S", 0.02)
    monkeypatch.setattr(client.app.state.executor, "execute", blocked)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(invoke, client)
        try:
            assert entered.wait(3)
            time.sleep(0.3)  # Longer than the original lease, much shorter than a provider call.
            state = client.get("/v1/operations/op-durable", headers=HEADERS)
            assert state.json()["state"] == "running"
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 200


def test_cancellation_during_durable_execution_wins_and_is_persisted(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()
    original = client.app.state.executor.execute

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(client.app.state.executor, "execute", blocked)

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(client.app), base_url="http://test"
        ) as api:
            owner = asyncio.create_task(
                api.post(
                    ENDPOINT,
                    headers=HEADERS,
                    files={"file": ("doc.pdf", PAYLOAD, PDF)},
                    data={"provider": "stub", "version": "1"},
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                cancel = await asyncio.wait_for(
                    api.post(
                        f"/v1/operations/{HEADERS['X-Acessilia-Operation-Id']}:cancel",
                        headers=HEADERS,
                    ),
                    10,
                )
                assert cancel.status_code == 200, cancel.text
                assert cancel.json()["cancel_requested"] is True
            finally:
                release.set()
            return await owner

    response = asyncio.run(run())
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "operation_cancelled"
    store = client.app.state.test_durable_store
    record = store.get_operation(
        HEADERS["X-Acessilia-Operation-Id"], task_id=HEADERS["X-Acessilia-Task-Id"]
    )
    assert record.state == "cancelled"
    assert record.cancel_requested is True


def test_cancel_unknown_operation_is_404(client) -> None:
    response = client.post("/v1/operations/does-not-exist:cancel", headers=HEADERS)
    assert response.status_code == 404


def test_restart_recovers_the_same_authority_and_replays_without_reexecution(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two independent app/store instances over the same db file: the second
    (simulating a process restart) binds the same authority_id and replays
    the first's retained result without calling the provider again.
    """
    from fastapi.testclient import TestClient

    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    db_path = tmp_path / "ops.db"
    calls: list[tuple[str, int]] = []

    first_app = build_app(db_path, calls=calls)
    with TestClient(first_app) as first_client:
        first_response = invoke(first_client)
        assert first_response.status_code == 200, first_response.text
        authority_id = first_app.state.test_durable_store.authority_id
    first_app.state.test_durable_store.close()

    second_app = build_app(db_path, calls=calls)
    with TestClient(second_app) as second_client:
        assert second_app.state.test_durable_store.authority_id == authority_id
        replay = invoke(second_client, headers={"X-Acessilia-Attempt-Id": "attempt-after-restart"})
        assert replay.status_code == 200, replay.text
        assert replay.json() == first_response.json()
    second_app.state.test_durable_store.close()

    # Exactly one real provider execution across BOTH process incarnations.
    assert len(calls) == 1
