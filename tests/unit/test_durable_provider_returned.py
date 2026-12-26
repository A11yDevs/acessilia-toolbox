"""A failure after the provider call returned releases the physical slot.

The normal return of the provider call is the termination evidence. What the
executor does afterwards (cancellation checkpoint, version check, output
validation, storage, cache) can fail the operation without undoing it. An error
raised *by* a remote provider call is no evidence by itself (DO-03, AR-03); what its
adapter noted about the request may be (test_durable_failed_provider_call.py).

Every case runs through both owners of a durable attempt: the internal
dispatcher and the synchronous REST request.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from dataclasses import replace
from types import SimpleNamespace

import httpx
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

from acessilia_toolbox.core.capability import CapabilityProviderBinding
from acessilia_toolbox.core.errors import ProviderTimeoutError, ProviderUnavailableError
from acessilia_toolbox.core.operations import ProviderCallEvidence

RETURNED = "provider execution call returned; the attempt failed or was cancelled afterwards"


NOT_ENTERED = (
    "execution ended before the provider execution call; no execution call was started"
)


BEFORE_EXECUTION = "operation_interrupted_before_execution"
UNCERTAIN = "operation_outcome_uncertain"


class RecordingCache:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value


@pytest.fixture(params=["async", "sync"])
def owner(request, tmp_path, monkeypatch):
    """One physical slot, one provider and a ``run`` that owns the attempt."""
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "durable-test")
    parts = build_slice(tmp_path)
    dispatcher, capabilities, _, artifacts = parts
    dispatcher.runner._cache = RecordingCache()
    app = app_for(*parts)
    app.state.max_concurrent_executions = 1
    input_id = artifacts.put(PNG, media_type="image/png", filename="crop.png").artifact_id

    with TestClient(app) as client:

        def run(operation_id=OPERATION):
            if request.param == "async":
                asyncio.run(submit(dispatcher, artifacts, operation_id=operation_id))
                asyncio.run(dispatcher.run_once())
            else:
                client.post(
                    "/v1/capabilities/math.recognize:execute",
                    headers={**HEADERS, "X-Acessilia-Operation-Id": operation_id},
                    data={
                        "provider": PROVIDER, "version": "2",
                        "artifact_id": input_id, "no_cache": "true",
                    },
                )
            return dispatcher.durable.get_operation(operation_id, task_id=TASK)

        async def interrupt(operation_id, entered, release):
            """Cancel the task that owns the attempt while its worker is blocked."""
            if request.param == "async":
                await dispatcher.submit(
                    operation_id=operation_id, task_id=TASK, provider_id=PROVIDER,
                    input_artifact_id=input_id,
                    expected_authority_id=dispatcher.durable.authority_id,
                )
                task = asyncio.create_task(dispatcher.run_once())
            else:
                api = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://test"
                )
                task = asyncio.create_task(api.post(
                    "/v1/capabilities/math.recognize:execute",
                    headers={**HEADERS, "X-Acessilia-Operation-Id": operation_id},
                    data={"provider": PROVIDER, "version": "2", "artifact_id": input_id},
                ))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
            return dispatcher.durable.get_operation(operation_id, task_id=TASK)

        yield SimpleNamespace(
            run=run, interrupt=interrupt, client=client,
            durable=dispatcher.durable, runner=dispatcher.runner,
            adapter=dispatcher.runner._adapter_factory, artifacts=artifacts,
            manifest=capabilities.get("math.recognize", 2), cache=dispatcher.runner._cache,
            root=tmp_path,
            artifacts_on_disk=lambda: {
                path for path in (tmp_path / "artifacts").rglob("*") if path.is_file()
            },
        )
    dispatcher.durable.close()


def occupied(owner):
    return owner.durable.count_physical_slots_in_use().total_occupied


def evidence(owner, operation_id=OPERATION):
    with sqlite3.connect(owner.durable.config.resolved_db_path) as conn:
        return conn.execute(
            "SELECT termination_evidence_kind, termination_evidence_detail "
            "FROM execution_attempts WHERE operation_id=?", (operation_id,)
        ).fetchall()


def after_provider(patch, owner, effect):
    """Run ``effect`` on the extraction, still inside the provider call."""
    original = owner.adapter.execute

    def execute(self, *args, **kwargs):
        return effect(original(self, *args, **kwargs))

    patch.setattr(owner.adapter, "execute", execute)


def request_cancel(owner):
    response = owner.client.post(f"/v1/operations/{OPERATION}:cancel", headers=HEADERS)
    assert response.json()["cancel_requested"] is True


def assert_released(owner, record):
    assert record.physical_execution == "drained"
    assert occupied(owner) == 0
    assert evidence(owner) == [("provider_termination_confirmed", RETURNED)]
    assert calls(owner.root) == ["called"]


def assert_next_operation_runs(owner):
    """The only slot is usable again."""
    assert owner.run("next").state == "finished"
    assert calls(owner.root) == ["called", "called"]
    assert occupied(owner) == 0


def test_cancellation_while_the_provider_runs_releases_the_slot(owner, monkeypatch):
    before = owner.artifacts_on_disk()

    def cancel_then_return(extraction):
        # The provider is still inside its call: the slot is charged.
        request_cancel(owner)
        assert occupied(owner) == 1
        return extraction

    def forbidden(*args, **kwargs):
        raise AssertionError("a cancelled extraction must not be normalized")

    with monkeypatch.context() as patch:
        after_provider(patch, owner, cancel_then_return)
        patch.setattr("acessilia_toolbox.core.executor.build_result", forbidden)
        record = owner.run()

    assert record.state == "cancelled"
    assert_released(owner, record)
    # Withheld everywhere: not stored, not cached, not returned.
    assert owner.artifacts_on_disk() == before
    assert owner.cache.data == {}
    result = owner.client.get(f"/v1/operations/{OPERATION}/result", headers=HEADERS)
    assert (result.status_code, result.json()["code"]) == (409, "operation_cancelled")

    assert_next_operation_runs(owner)
    # The same call without the cancellation does store and cache its result.
    assert owner.artifacts_on_disk() > before
    assert len(owner.cache.data) == 1


def test_invalid_document_releases_the_slot(owner, monkeypatch):
    with monkeypatch.context() as patch:
        after_provider(
            patch, owner, lambda extraction: replace(extraction, document={"contract": "bogus"})
        )
        record = owner.run()
    assert (record.state, record.error["code"]) == ("failed", "provider_output_invalid")
    assert_released(owner, record)
    assert_next_operation_runs(owner)


def test_divergent_reported_version_releases_the_slot(owner, monkeypatch):
    owner.manifest.providers = [CapabilityProviderBinding(id=PROVIDER, version="1.0+")]
    with monkeypatch.context() as patch:
        after_provider(patch, owner, lambda extraction: replace(extraction, version="0.9.0"))
        record = owner.run()
    assert (record.state, record.error["code"]) == ("failed", "provider_execution_failed")
    assert record.error["details"]["stage"] == "post_execution_result"
    assert_released(owner, record)
    assert_next_operation_runs(owner)


@pytest.mark.parametrize("target", ["artifacts", "cache"])
def test_storage_failure_releases_the_slot(owner, monkeypatch, target):
    # A timeout on purpose: the same type raised by the provider call keeps the
    # slot (below), so the release cannot depend on the exception type.
    def unavailable(*args, **kwargs):
        raise ProviderTimeoutError("storage timed out")

    with monkeypatch.context() as patch:
        # Only from the provider's return on: the input was already stored.
        def break_storage(extraction):
            patch.setattr(getattr(owner, target), "put", unavailable)
            return extraction

        after_provider(patch, owner, break_storage)
        record = owner.run()
    assert (record.state, record.error["code"]) == ("failed", "provider_timeout")
    assert_released(owner, record)
    assert_next_operation_runs(owner)


@pytest.mark.parametrize("error", [ProviderTimeoutError, ProviderUnavailableError, RuntimeError])
@pytest.mark.parametrize("cancelled", [False, True], ids=["failed", "cancelled"])
def test_error_raised_by_the_provider_call_keeps_the_slot(owner, monkeypatch, error, cancelled):
    def fail(extraction):
        if cancelled:
            request_cancel(owner)
        raise error("the remote computation may still be running")

    with monkeypatch.context() as patch:
        after_provider(patch, owner, fail)
        if error is RuntimeError and not cancelled:
            # Not a toolbox error: it propagates after its terminal commit.
            with pytest.raises(RuntimeError):
                owner.run()
        else:
            owner.run()
    record = owner.durable.get_operation(OPERATION, task_id=TASK)
    assert record.state == ("cancelled" if cancelled else "failed")
    assert record.physical_execution == "possibly_active"
    assert occupied(owner) == 1
    assert evidence(owner) == [(None, None)]
    # With a single slot, nothing else reaches the provider.
    assert owner.run("next").state == "queued"
    assert calls(owner.root) == ["called"]


@pytest.mark.parametrize("first_failure", ["before-entry", "after-return"])
def test_reused_exception_carries_no_evidence_into_another_attempt(
    owner, monkeypatch, first_failure
):
    # The evidence belongs to the attempt: an exception instance that already
    # released one slot proves nothing when a later provider call raises it.
    shared = ProviderTimeoutError("one instance raised twice")

    def raise_shared(*args, **kwargs):
        raise shared

    with monkeypatch.context() as patch:
        if first_failure == "before-entry":
            patch.setattr(owner.runner.output_validation, "prepare", raise_shared)
        else:
            patch.setattr("acessilia_toolbox.core.executor.build_result", raise_shared)
        first = owner.run()
    assert (first.state, first.physical_execution) == ("failed", "drained")
    assert occupied(owner) == 0

    with monkeypatch.context() as patch:
        after_provider(patch, owner, raise_shared)
        second = owner.run("next")
    assert (second.state, second.physical_execution) == ("failed", "possibly_active")
    assert occupied(owner) == 1
    assert evidence(owner, "next") == [(None, None)]


@pytest.mark.parametrize(
    ("point", "expected", "error"),
    [
        ("input", ("provider_not_entered", NOT_ENTERED), BEFORE_EXECUTION),
        ("cache-hit", ("provider_not_entered", NOT_ENTERED), BEFORE_EXECUTION),
        ("pre-entry-failure", ("provider_not_entered", NOT_ENTERED), BEFORE_EXECUTION),
        # The provider was called and its outcome was discarded.
        ("provider-returns", ("provider_termination_confirmed", RETURNED), UNCERTAIN),
        ("provider-raises", (None, None), UNCERTAIN),
    ],
)
def test_interrupted_owner_task_keeps_the_evidence_of_its_worker(
    owner, monkeypatch, point, expected, error
):
    # The awaiting task is cancelled, not the operation: run_blocking joins the
    # worker and then raises CancelledError whatever the executor returned.
    # Each way out of the executor must therefore have left its own evidence.
    entered, release = threading.Event(), threading.Event()

    def block(result=None, error=None):
        entered.set()
        assert release.wait(5)
        if error is not None:
            raise error
        return result

    if point == "cache-hit":
        assert owner.run("fills-the-cache").state == "finished"
        assert len(owner.cache.data) == 1
    before = calls(owner.root)

    with monkeypatch.context() as patch:
        if point == "input":
            retrieve = owner.runner.retrieve_artifact_to

            def retrieve_input(*args, **kwargs):
                ref = retrieve(*args, **kwargs)
                # Submission reads the input too, before any attempt exists.
                return block(ref) if occupied(owner) else ref

            patch.setattr(owner.runner, "retrieve_artifact_to", retrieve_input)
        elif point == "cache-hit":
            read = owner.cache.get
            patch.setattr(owner.cache, "get", lambda key: block(read(key)))
        elif point == "pre-entry-failure":
            patch.setattr(
                owner.runner.output_validation, "prepare",
                lambda *args: block(error=ProviderUnavailableError("schema unavailable")),
            )
        elif point == "provider-returns":
            after_provider(patch, owner, block)
        else:
            after_provider(
                patch, owner, lambda _: block(error=ProviderTimeoutError("still running"))
            )
        record = asyncio.run(owner.interrupt(OPERATION, entered, release))

    entered_provider = point.startswith("provider-")
    assert calls(owner.root) == before + ["called"] * entered_provider
    assert evidence(owner) == [expected]
    assert (record.state, record.error["code"]) == ("failed", error)
    released = expected[0] is not None
    assert record.physical_execution == ("drained" if released else "possibly_active")
    assert occupied(owner) == (0 if released else 1)
    assert owner.run("next").state == ("finished" if released else "queued")


def test_control_exception_before_the_provider_call_is_recorded(owner, monkeypatch):
    # run_blocking also carries exceptions outside ``Exception`` to the owner.
    class Stop(BaseException):
        pass

    def stop(*args):
        raise Stop

    monkeypatch.setattr(owner.runner.output_validation, "prepare", stop)
    operation = SimpleNamespace(
        operation_id=OPERATION, cancel_requested=False, provider_call=ProviderCallEvidence()
    )
    with pytest.raises(Stop):
        owner.runner.execute(
            "math.recognize", PNG, filename="crop.png", media_type="image/png",
            provider_id=PROVIDER, capability_version=2, operation=operation,
        )
    assert operation.provider_call == ProviderCallEvidence(not_entered=True)
