"""Toolbox-owned G07 boundaries; Core logical effects/replanning stay external."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from tests.fixtures.durable_async import (
    HEADERS,
    OPERATION,
    PNG,
    PROVIDER,
    TASK,
    app_for,
    build_slice,
    calls,
    submit,
)
from tests.fixtures.durable_rest import _qualified_sqlite_if_older_host  # noqa: F401

from acessilia_toolbox.api import durable_dispatcher
from acessilia_toolbox.api.durable_dispatcher import DurableDispatcher
from acessilia_toolbox.core.durable_operations_policy import (
    OperationAuthorityUnavailableError,
    StaleOwnershipError,
)
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationNotFoundError,
    ProviderUnavailableError,
    ToolboxError,
)


@pytest.fixture
def slice_(tmp_path, monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    result = build_slice(tmp_path)
    yield result
    result[0].durable.close()


def get_result(client, operation=OPERATION):
    return client.get(f"/v1/operations/{operation}/result", headers=HEADERS)


def assert_recognized_v2(document, latex="x^2"):
    """The retained result is the published ``math-recognition@2`` document."""
    assert document["contract"] == "math-recognition@2"
    assert document["outcome"] == "recognized"
    assert [candidate["latex"] for candidate in document["candidates"]] == [latex]
    assert document["provenance"]["provider"] == PROVIDER


def test_dispatcher_targets_math_recognize_version_2():
    assert (durable_dispatcher.CAPABILITY_ID, durable_dispatcher.CAPABILITY_VERSION) == (
        "math.recognize", 2,
    )


def test_submit_returns_queued_and_dispatches_without_another_request(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_
    record = asyncio.run(submit(dispatcher, artifacts))
    assert record.state == "queued" and record.execution_attempt_number == 0
    assert calls(tmp_path) == []

    async def run():
        stop = asyncio.Event()
        worker = asyncio.create_task(dispatcher.run(stop, poll_interval_s=0.01))
        try:
            for _ in range(100):
                if dispatcher.durable.get_operation(OPERATION, task_id=TASK).terminal:
                    break
                await asyncio.sleep(0.01)
            assert dispatcher.durable.get_operation(OPERATION, task_id=TASK).state == "finished"
        finally:
            stop.set()
            await worker

    asyncio.run(run())
    assert calls(tmp_path) == ["called"]
    result = dispatcher.durable.get_result(OPERATION, task_id=TASK)
    assert result.result_inline is None and result.result_artifact_id
    assert dispatcher.durable.is_artifact_protected(result.result_artifact_id)
    with TestClient(app_for(*slice_)) as client:
        response = get_result(client)
        assert response.status_code == 200, response.text
        assert_recognized_v2(response.json()["document"])
        assert response.json()["capability"] == "math.recognize@2"
        assert response.json()["operation_id"] == OPERATION
        for ref in response.json()["artifacts"]:
            assert dispatcher.durable.is_artifact_protected(ref["artifact_id"])
        # The public route exists since #322 step 2; it is authenticated and,
        # without TOOLBOX_DURABLE_ASYNC, refuses admission (integration suite).
        assert client.post("/v1/capabilities/math.recognize:submit").status_code == 401


def test_independent_restart_worker_loss_and_lost_result_reply(tmp_path, monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(["src", os.environ.get("PYTHONPATH", "")])}

    def child(mode):
        return subprocess.run(
            [sys.executable, "-m", "tests.fixtures.durable_async", str(tmp_path), mode],
            env=env, text=True, capture_output=True, timeout=15,
        )

    admission = child("submit")
    assert admission.returncode == 0, admission.stderr
    assert calls(tmp_path) == []
    crashed = child("crash_after_acquire")
    assert crashed.returncode == 137, crashed.stderr
    time.sleep(0.06)
    dispatcher, _, _, _ = build_slice(tmp_path)
    assert asyncio.run(dispatcher.run_once()) is None
    record = dispatcher.durable.get_operation(OPERATION, task_id=TASK)
    assert record.state == "reconciling" and record.physical_execution == "possibly_active"
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1
    # The child exited before invoking any upstream work, established by its mode
    # and the independent provider-entry file. A generic worker exit is insufficient
    # for a remote provider that could still be running.
    assert calls(tmp_path) == []
    assert dispatcher.durable.confirm_worker_terminated(
        worker_id="crashed-before-provider", evidence_kind="worker_exit_confirmed",
        evidence_detail="child exited 137 before provider entry; no remote call was started",
    ) == 1
    dispatcher.durable.close()
    execution = child("execute_lost_reply")
    assert execution.returncode == 0, execution.stderr
    assert calls(tmp_path) == ["called"]
    recovered = build_slice(tmp_path, fail_provider=True)
    try:
        with TestClient(app_for(*recovered)) as client:
            status = client.get(f"/v1/operations/{OPERATION}", headers=HEADERS)
            assert status.json()["state"] == "finished"
            assert status.json()["attempt"]["ownership_generation"] == 2
            first, replay = get_result(client), get_result(client)
            assert first.status_code == replay.status_code == 200
            assert first.json() == replay.json()
            assert first.json()["authority_id"] in admission.stdout
            assert first.json()["provenance"]["input_fingerprints"]
        assert asyncio.run(recovered[0].run_once()) is None
        assert calls(tmp_path) == ["called"]
    finally:
        recovered[0].durable.close()


def test_duplicates_cross_mode_and_scope_do_not_execute_twice(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_

    async def twice():
        return await asyncio.gather(submit(dispatcher, artifacts), submit(dispatcher, artifacts))

    assert sum(record.created for record in asyncio.run(twice())) == 1
    assert asyncio.run(dispatcher.run_once()).state == "finished"
    assert not asyncio.run(submit(dispatcher, artifacts)).created
    with TestClient(app_for(*slice_)) as client:
        before = get_result(client)
        ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
        replay = client.post(
            "/v1/capabilities/math.recognize:execute",
            headers={**HEADERS, "X-Acessilia-Operation-Id": OPERATION,
                     "X-Acessilia-Attempt-Id": "different-http-attempt"},
            data={"provider": PROVIDER, "version": "2", "artifact_id": ref.artifact_id,
                  "no_cache": "true"},
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["document"] == before.json()["document"]
        wrong_task = client.get(f"/v1/operations/{OPERATION}/result", headers={
            **HEADERS, "X-Acessilia-Task-Id": "another-task",
        })
        assert wrong_task.status_code == 404
    assert calls(tmp_path) == ["called"]


def test_sync_then_async_replay_does_not_reopen_input_or_execute(slice_, tmp_path, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
    with TestClient(app_for(*slice_)) as client:
        response = client.post(
            "/v1/capabilities/math.recognize:execute",
            headers={**HEADERS, "X-Acessilia-Operation-Id": OPERATION},
            data={"provider": PROVIDER, "version": "2", "artifact_id": ref.artifact_id,
                  "no_cache": "true"},
        )
        assert response.status_code == 200, response.text

    def unavailable(*args, **kwargs):
        raise AssertionError("retained replay must not retrieve input")

    monkeypatch.setattr(dispatcher.runner, "retrieve_artifact_to", unavailable)
    replay = asyncio.run(dispatcher.submit(
        operation_id=OPERATION, task_id=TASK, provider_id=PROVIDER,
        input_artifact_id=ref.artifact_id, expected_authority_id=dispatcher.durable.authority_id,
        no_cache=True,
    ))
    assert not replay.created and replay.state == "finished"
    assert asyncio.run(dispatcher.run_once()) is None
    assert calls(tmp_path) == ["called"]


def test_picker_leaves_unrecoverable_upload_and_other_capability_unclaimed(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_
    manifest, provider = dispatcher.runner.operation_binding("math.recognize", 2, PROVIDER)
    ref = artifacts.put(PNG, media_type="image/png", filename="crop.png")
    unclaimed = (
        ("raw-upload", "math.recognize", 2, {**manifest.binding_data(), "uploaded_input": {}}),
        ("other-capability", "document.structure.extract", 1, manifest.binding_data()),
        # A command sealed for the former @1 slice is not this dispatcher's work.
        ("version-1", "math.recognize", 1, manifest.binding_data()),
    )
    for operation, capability, capability_version, binding in unclaimed:
        dispatcher.durable.admit(
            operation_id=operation, task_id=TASK, capability_id=capability,
            capability_version=capability_version, contract_binding=binding,
            provider_id=PROVIDER, provider_binding=provider.model_dump(mode="json"),
            input_artifact_id=ref.artifact_id,
        )
    assert asyncio.run(dispatcher.run_once()) is None
    assert calls(tmp_path) == []
    for operation, *_ in unclaimed:
        assert dispatcher.durable.get_operation(operation, task_id=TASK).state == "queued"


def test_version_2_parameters_are_sealed_and_reach_the_retained_result(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_
    parameters = {"text_layer_hint": "x^2", "separate_equation_number": True}
    record = asyncio.run(submit(dispatcher, artifacts, parameters=parameters))
    assert record.state == "queued"
    assert asyncio.run(dispatcher.run_once()).state == "finished"
    with TestClient(app_for(*slice_)) as client:
        document = get_result(client).json()["document"]
    assert_recognized_v2(document)
    assert document["candidates"][0]["text_layer_agreement"] is not None
    assert "target" not in document
    # Different parameters are a different command, never a silent replay.
    with pytest.raises(ToolboxError):
        asyncio.run(submit(dispatcher, artifacts, parameters={"text_layer_hint": "y"}))
    assert calls(tmp_path) == ["called"]


@pytest.mark.parametrize(
    "parameters",
    [
        {"unknown": True},
        {"separate_equation_number": "yes"},
        {"region_target": {"page": 0}},
    ],
)
def test_parameters_version_2_refuses_are_never_admitted(slice_, tmp_path, parameters):
    dispatcher, _, _, artifacts = slice_
    with pytest.raises(InvalidInputError):
        asyncio.run(submit(dispatcher, artifacts, parameters=parameters))
    with pytest.raises(OperationNotFoundError):
        dispatcher.durable.get_operation(OPERATION, task_id=TASK)
    assert asyncio.run(dispatcher.run_once()) is None
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 0
    assert calls(tmp_path) == []


def test_explicit_legitimate_absence_is_a_retained_success(tmp_path, monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    slice_ = build_slice(tmp_path, absent=True)
    dispatcher, _, _, artifacts = slice_
    try:
        asyncio.run(submit(dispatcher, artifacts))
        record = asyncio.run(dispatcher.run_once())
        assert record.state == "finished" and record.physical_execution == "drained"
        with TestClient(app_for(*slice_)) as client:
            first, replay = get_result(client), get_result(client)
        assert first.status_code == replay.status_code == 200
        assert first.json() == replay.json()
        document = first.json()["document"]
        assert document["outcome"] == "legitimate_absence"
        assert document["candidates"] == []
        assert asyncio.run(dispatcher.run_once()) is None
        assert calls(tmp_path) == ["called"]
    finally:
        dispatcher.durable.close()


def test_result_authentication_precedes_artifact_reads(slice_, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    asyncio.run(dispatcher.run_once())

    def forbidden(*args, **kwargs):
        raise AssertionError("unauthenticated result request must not read artifacts")

    monkeypatch.setattr(dispatcher.runner, "retrieve_artifact_to", forbidden)
    with TestClient(app_for(*slice_)) as client:
        response = client.get(f"/v1/operations/{OPERATION}/result")
        assert response.status_code == 401
        assert "X-Acessilia-Authority-Id" not in response.headers


def test_temporarily_unavailable_record_suspends_dispatch_without_provider(
    slice_, tmp_path, monkeypatch,
):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    original = dispatcher.durable.reconcile
    failed = threading.Event()

    def unavailable(**kwargs):
        failed.set()
        raise OperationAuthorityUnavailableError("test persistence outage")

    monkeypatch.setattr(dispatcher.durable, "reconcile", unavailable)

    async def recover():
        stop = asyncio.Event()
        work = asyncio.create_task(dispatcher.run(stop, poll_interval_s=0.01))
        try:
            assert await asyncio.to_thread(failed.wait, 3)
            assert calls(tmp_path) == []
            monkeypatch.setattr(dispatcher.durable, "reconcile", original)
            for _ in range(100):
                if dispatcher.durable.get_operation(OPERATION, task_id=TASK).terminal:
                    break
                await asyncio.sleep(0.01)
            assert dispatcher.durable.get_operation(OPERATION, task_id=TASK).state == "finished"
        finally:
            stop.set()
            await work
    asyncio.run(recover())
    assert calls(tmp_path) == ["called"]


def test_late_and_obsolete_terminal_commits_are_fenced_without_reconcile(slice_):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    store = dispatcher.durable
    work = store.acquire_next(worker_id="old", lease_ttl_s=0.1)
    with pytest.raises(StaleOwnershipError):
        store.complete_attempt(
            operation_id=OPERATION, ownership_generation=work.ownership_generation,
            worker_id=work.worker_id, outcome="finished", result_inline={"obsolete": True},
            now=work.lease_expires_at,
        )
    assert store.get_operation(OPERATION, task_id=TASK).state == "running"
    store.reconcile(now=work.lease_expires_at)
    store.confirm_attempt_terminated(
        attempt_id=work.attempt_id, evidence_kind="operator_reconciled",
        evidence_detail="test acquired but never invoked a provider",
    )
    store.reconcile()
    newer = store.acquire_next(worker_id="new")
    store.complete_attempt(
        operation_id=OPERATION, ownership_generation=newer.ownership_generation,
        worker_id="new", outcome="finished", result_inline={"current": True},
    )
    with pytest.raises(StaleOwnershipError):
        store.complete_attempt(
            operation_id=OPERATION, ownership_generation=work.ownership_generation,
            worker_id="old", outcome="finished", result_inline={"obsolete": True},
        )
    assert store.get_result(OPERATION, task_id=TASK).result_inline == {"current": True}


def test_old_provider_remains_active_while_replacement_competes_for_capacity(tmp_path):
    entered, release = threading.Event(), threading.Event()
    dispatcher, _, _, artifacts = build_slice(tmp_path, provider_barrier=(entered, release))
    try:
        asyncio.run(submit(dispatcher, artifacts))
        replacement = DurableDispatcher(
            dispatcher.durable, dispatcher.runner, max_physical_concurrency=1,
        )

        async def compete():
            old = asyncio.create_task(dispatcher.run_once())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                lease = dispatcher.durable.get_operation(OPERATION, task_id=TASK).lease_expires_at
                dispatcher.durable.reconcile(now=lease)
                assert calls(tmp_path) == ["called"]
                assert not old.done()
                assert await replacement.run_once() is None
                assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1
            finally:
                release.set()
            return await old

        assert asyncio.run(compete()).state == "reconciling"
        assert calls(tmp_path) == ["called"]
        record = dispatcher.durable.get_operation(OPERATION, task_id=TASK)
        assert record.execution_attempt_number == 1
    finally:
        dispatcher.durable.close()


def test_result_and_marker_expiry_cannot_resurrect_a_retained_result(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    asyncio.run(dispatcher.run_once())
    result = dispatcher.durable.get_result(OPERATION, task_id=TASK)
    dispatcher.durable.prune_retention(now=result.result_expires_at)
    assert not asyncio.run(submit(dispatcher, artifacts)).created
    assert asyncio.run(dispatcher.run_once()) is None
    with TestClient(app_for(*slice_)) as client:
        assert get_result(client).status_code == 410
        status = client.get(f"/v1/operations/{OPERATION}", headers=HEADERS)
        assert status.json()["state"] == "finished"
    dispatcher.durable.prune_retention(now=result.marker_expires_at)
    with pytest.raises(OperationNotFoundError):
        dispatcher.durable.get_result(OPERATION, task_id=TASK)
    with pytest.raises(OperationNotFoundError):
        dispatcher.durable.complete_attempt(
            operation_id=OPERATION, ownership_generation=1, worker_id=dispatcher.worker_id,
            outcome="finished", result_artifact_id=result.result_artifact_id,
        )
    assert asyncio.run(dispatcher.run_once()) is None
    assert calls(tmp_path) == ["called"]
    # Do not resubmit this opaque ID after marker deletion. The ratified client
    # obligation cannot be tested as server-side recognition of forgotten IDs.


def test_typed_no_recognition_is_retained_without_invalid_latex_or_retry(tmp_path):
    dispatcher, _, _, artifacts = build_slice(tmp_path, no_match=True)
    try:
        asyncio.run(submit(dispatcher, artifacts))
        record = asyncio.run(dispatcher.run_once())
        assert record.state == "failed" and record.error["code"] == "fixture_no_recognition"
        assert dispatcher.durable.get_result(OPERATION, task_id=TASK).result_inline is None
        from acessilia_toolbox.api.durable_wiring import replay_response

        with pytest.raises(ToolboxError) as replayed:
            replay_response(
                dispatcher.durable, OPERATION, task_id=TASK,
                expected_authority_id=dispatcher.durable.authority_id,
                runner=dispatcher.runner,
            )
        assert replayed.value.code == "fixture_no_recognition"
        # The error came from inside the provider call, so it is not proof of
        # physical termination (AR-03): the reservation stays charged until
        # explicit evidence, unlike a failure proven before provider entry.
        assert record.physical_execution == "possibly_active"
        assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1
        assert asyncio.run(dispatcher.run_once()) is None
        assert calls(tmp_path) == ["called"]
    finally:
        dispatcher.durable.close()


@pytest.mark.parametrize("cancel_before_commit", [True, False])
def test_cancellation_races_reference_publication(
    slice_, tmp_path, monkeypatch, cancel_before_commit,
):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    entered, release = threading.Event(), threading.Event()
    original = dispatcher.runner.store_artifact
    retained = []

    def publish(*args, **kwargs):
        ref = original(*args, **kwargs)
        retained.append(ref)
        entered.set()
        assert release.wait(5)
        return ref

    monkeypatch.setattr(dispatcher.runner, "store_artifact", publish)
    with TestClient(app_for(*slice_)) as client:
        async def race():
            work = asyncio.create_task(dispatcher.run_once())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                if cancel_before_commit:
                    response = await asyncio.to_thread(client.post,
                        f"/v1/operations/{OPERATION}:cancel", headers=HEADERS)
                    assert response.json()["cancel_requested"] is True
                    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1
            finally:
                release.set()
            return await work

        record = asyncio.run(race())
        if cancel_before_commit:
            assert record.state == "cancelled"
            response = get_result(client)
            assert response.status_code == 409
            assert response.json()["code"] == "operation_cancelled"
        else:
            assert record.state == "finished"
            response = client.post(f"/v1/operations/{OPERATION}:cancel", headers=HEADERS)
            assert response.json()["state"] == "finished"
            assert get_result(client).status_code == 200
    assert retained and artifacts.exists(retained[0].artifact_id)
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 0
    assert calls(tmp_path) == ["called"]


def test_queued_cancellation_survives_restart_without_acquisition(slice_, tmp_path):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    with TestClient(app_for(*slice_)) as client:
        assert client.post(f"/v1/operations/{OPERATION}:cancel", headers=HEADERS).status_code == 200
    reopened = build_slice(tmp_path, fail_provider=True)
    try:
        assert asyncio.run(reopened[0].run_once()) is None
        with TestClient(app_for(*reopened)) as client:
            assert get_result(client).json()["code"] == "operation_cancelled"
        assert calls(tmp_path) == []
    finally:
        reopened[0].durable.close()


def test_saturation_preserves_control_and_recovers_within_one_slot(slice_, tmp_path, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    dispatcher.durable.config = replace(
        dispatcher.durable.config, max_pending_operations=2
    )
    asyncio.run(submit(dispatcher, artifacts))
    asyncio.run(submit(dispatcher, artifacts, operation_id="second"))
    with pytest.raises(OperationAuthorityUnavailableError) as full:
        asyncio.run(submit(dispatcher, artifacts, operation_id="over-limit"))
    assert full.value.code == "operation_authority_unavailable"
    entered, release = threading.Event(), threading.Event()
    original = dispatcher.runner.execute

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(dispatcher.runner, "execute", blocked)
    with TestClient(app_for(*slice_)) as client:
        async def saturated():
            work = asyncio.create_task(dispatcher.run_once())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                assert await dispatcher.run_once() is None
                response = await asyncio.to_thread(
                    client.get, f"/v1/operations/{OPERATION}", headers=HEADERS
                )
                assert response.status_code == 200 and response.json()["state"] == "running"
                assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1
            finally:
                release.set()
            await work
            assert (await dispatcher.run_once()).state == "finished"
        asyncio.run(saturated())
    assert calls(tmp_path) == ["called", "called"]
    with pytest.raises(OperationNotFoundError):
        dispatcher.durable.get_operation("over-limit", task_id=TASK)


def test_reference_failure_never_commits_success_or_redispatches(slice_, tmp_path, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))

    def unavailable(*args, **kwargs):
        raise ProviderUnavailableError("retained result publication unavailable")

    monkeypatch.setattr(dispatcher.runner, "store_artifact", unavailable)
    assert asyncio.run(dispatcher.run_once()).state == "failed"
    with TestClient(app_for(*slice_)) as client:
        response = get_result(client)
        assert response.status_code == 503
        assert response.json()["details"]["terminal"] is True
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 0
    assert asyncio.run(dispatcher.run_once()) is None
    assert calls(tmp_path) == ["called"]


def test_publication_of_an_unrelated_valid_artifact_cannot_become_the_result(slice_, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    unrelated = artifacts.put(b"{}", media_type="application/json")
    monkeypatch.setattr(dispatcher.runner, "store_artifact", lambda *a, **kw: unrelated)
    record = asyncio.run(dispatcher.run_once())
    assert record.state == "failed" and record.result_availability == "none_failed"
    assert dispatcher.durable.get_result(OPERATION, task_id=TASK).result_artifact_id is None


def test_corrupted_retained_reference_is_refused_without_reexecution(slice_, tmp_path, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    asyncio.run(dispatcher.run_once())
    original = dispatcher.runner.retrieve_artifact_to

    def corrupt(artifact_id, destination, **kwargs):
        ref = original(artifact_id, destination, **kwargs)
        destination.seek(0)
        destination.write(b"corrupted")
        destination.seek(0)
        return ref

    monkeypatch.setattr(dispatcher.runner, "retrieve_artifact_to", corrupt)
    with TestClient(app_for(*slice_)) as client:
        response = get_result(client)
        assert response.status_code == 502
    assert dispatcher.durable.get_operation(OPERATION, task_id=TASK).state == "finished"
    assert asyncio.run(dispatcher.run_once()) is None
    assert calls(tmp_path) == ["called"]


def test_changed_sealed_provider_refuses_before_provider_entry(slice_, tmp_path):
    dispatcher, _, providers, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    providers.resolve("math.recognize", PROVIDER).config["semantic-model"] = "changed"
    record = asyncio.run(dispatcher.run_once())
    assert record.state == "failed" and record.error["code"] == "configuration_error"
    assert calls(tmp_path) == []
    # RV-01: the failure is proven to happen before provider entry, so the
    # physical reservation must be released. Keeping it would permanently
    # consume the dispatcher's only slot and stop every later acquisition.
    assert record.physical_execution == "drained"
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 0
    assert asyncio.run(submit(dispatcher, artifacts, operation_id="after")).state == "queued"
    following = asyncio.run(dispatcher.run_once())
    assert following is not None and following.state == "finished"
    assert calls(tmp_path) == ["called"]


def test_executor_internal_pre_provider_failure_releases_capacity(
    slice_, tmp_path, monkeypatch,
):
    # RV-01 through the executor's own boundary: output-contract preparation
    # fails before any provider call, so the attempt must not stay charged.
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))

    def refuse(manifest, provider_id):
        raise ConfigurationError("output contract cannot be prepared")

    monkeypatch.setattr(dispatcher.runner.output_validation, "prepare", refuse)
    record = asyncio.run(dispatcher.run_once())
    assert record.state == "failed" and record.error["code"] == "configuration_error"
    assert record.physical_execution == "drained"
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 0
    assert calls(tmp_path) == []


def test_unmarked_executor_failure_keeps_the_physical_reservation(
    slice_, tmp_path, monkeypatch,
):
    # The negative direction of RV-01: without positive pre-entry evidence a
    # client-side error never proves that remote computation stopped (AR-03),
    # so the reservation stays charged. The adapter's own execution call fails,
    # so the real executor guard runs and must leave the error unmarked.
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    adapter_class = dispatcher.runner._adapter_factory
    original = adapter_class.execute

    def interrupted(self, *args, **kwargs):
        original(self, *args, **kwargs)  # records actual provider entry
        raise ProviderUnavailableError("provider call interrupted")

    monkeypatch.setattr(adapter_class, "execute", interrupted)

    record = asyncio.run(dispatcher.run_once())
    assert calls(tmp_path) == ["called"]
    assert record.state == "failed"
    assert record.physical_execution == "possibly_active"
    assert dispatcher.durable.count_physical_slots_in_use().total_occupied == 1


def test_worker_loop_survives_a_non_toolbox_provider_error(
    slice_, tmp_path, monkeypatch, caplog,
):
    # A raw adapter exception (not a ToolboxError) is committed failed, keeps
    # its reservation and propagates from run_once; the loop must log it and
    # keep polling instead of dying on one bad provider reply.
    dispatcher, _, _, artifacts = slice_
    asyncio.run(submit(dispatcher, artifacts))
    adapter_class = dispatcher.runner._adapter_factory
    original = adapter_class.execute
    polled = threading.Event()

    def broken(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("malformed provider reply")

    monkeypatch.setattr(adapter_class, "execute", broken)
    real_run_once = dispatcher.run_once
    iterations = 0

    async def counting_run_once():
        nonlocal iterations
        iterations += 1
        if iterations >= 3:
            polled.set()
        return await real_run_once()

    monkeypatch.setattr(dispatcher, "run_once", counting_run_once)

    async def run():
        stop = asyncio.Event()
        work = asyncio.create_task(dispatcher.run(stop, poll_interval_s=0.01))
        assert await asyncio.to_thread(polled.wait, 3)
        assert not work.done()
        stop.set()
        await asyncio.wait_for(work, 3)

    with caplog.at_level("ERROR", logger="acessilia_toolbox.api.durable_dispatcher"):
        asyncio.run(run())
    assert calls(tmp_path) == ["called"]
    record = dispatcher.durable.get_operation(OPERATION, task_id=TASK)
    assert record.state == "failed" and record.physical_execution == "possibly_active"
    failures = [r for r in caplog.records if "iteration failed" in r.getMessage()]
    assert len(failures) == 1 and failures[0].exc_info[0] is RuntimeError


def test_renewal_covers_reference_publication_and_graceful_stop(slice_, monkeypatch):
    dispatcher, _, _, artifacts = slice_
    # Longer than any stall of a shared runner: an expired lease fences the owner out.
    dispatcher.lease_ttl_s, dispatcher.renewal_interval_s = 2.0, 0.05
    asyncio.run(submit(dispatcher, artifacts))
    entered, release = threading.Event(), threading.Event()
    original = dispatcher.runner.store_artifact

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(dispatcher.runner, "store_artifact", blocked)

    async def stop_during_publication():
        stop = asyncio.Event()
        work = asyncio.create_task(dispatcher.run(stop, poll_interval_s=0.01))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            stop.set()
            await asyncio.sleep(2.2)
            assert not work.done()
            dispatcher.durable.reconcile()
            assert dispatcher.durable.get_operation(OPERATION, task_id=TASK).state == "running"
        finally:
            release.set()
        await work
    asyncio.run(stop_during_publication())
    assert dispatcher.durable.get_operation(OPERATION, task_id=TASK).state == "finished"
    assert dispatcher.durable.observability_snapshot().leases.renewals_succeeded_total > 0
