"""Optional replay capture cannot strand owners, waiters or admission resources."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from pydantic import BaseModel, Field, model_validator

from acessilia_toolbox.core.errors import (
    OperationCancelledError,
    ProviderExecutionError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.operation_retention import ErrorSnapshot, ResultSnapshot
from acessilia_toolbox.core.operations import Operation, OperationRegistry


def entry(registry: OperationRegistry, name: str = "op") -> Operation:
    return registry.begin(name, task_id="task", attempt_id=None, capability_id="demo.run")[0]


def assert_published(registry: OperationRegistry, operation: Operation) -> None:
    assert operation.terminal
    assert operation.done_event.is_set() and operation.request_ready.is_set()
    indexed = [op for op in registry._operations.values() if op.terminal]
    assert set(registry._terminal_order) == {op.operation_id for op in indexed}
    assert len(registry._terminal_order) == len(indexed)
    assert registry._terminal_bytes == sum(op.retained_bytes for op in indexed)


@pytest.mark.parametrize("stage", ["result", "error", "release"])
@pytest.mark.parametrize("fault", [RuntimeError, MemoryError])
@pytest.mark.parametrize("cancel", [False, True])
def test_capture_fault_publishes_fallback_and_recovers_both_waiter_paths(
    monkeypatch: pytest.MonkeyPatch, stage: str, fault: type[Exception], cancel: bool
) -> None:
    registry = OperationRegistry(max_preparations=1, max_joiners=2, max_total_joiners=2)
    operation = entry(registry)
    result = {"ok": True}

    def broken(*args: Any, **kwargs: Any) -> None:
        assert not operation.terminal
        if cancel:
            registry.cancel("op", task_id="task")
        raise fault("capture failed")

    monkeypatch.setattr(ResultSnapshot if stage == "result" else ErrorSnapshot, "capture", broken)

    async def run() -> None:
        async def joined(request_ready: bool) -> None:
            with registry.joining(operation):
                await registry.wait_for(operation, request_ready=request_ready)

        waiters = [asyncio.create_task(joined(ready)) for ready in [True, False]]
        await asyncio.sleep(0)
        assert len(operation.waiters) == operation.joiners == 2
        with registry.preparing():
            if stage == "release":
                registry.release(operation, error=ProviderUnavailableError("offline"))
            else:
                registry.finish(
                    operation,
                    "finished" if stage == "result" else "failed",
                    result=result,
                    error=None if stage == "result" else ProviderUnavailableError("offline"),
                )
        await asyncio.wait_for(asyncio.gather(*waiters), 5)
        assert_published(registry, operation)
        assert registry._joiners == operation.joiners == 0
        assert not operation.waiters and not registry._waiters
        with registry.preparing(), registry.joining(operation):
            pass

    asyncio.run(run())
    if cancel:
        assert operation.state == "cancelled" and operation.result is None
        assert isinstance(operation.error, OperationCancelledError)
        assert operation.error.details == {"operation_id": "op"}
        assert registry.get("op") is operation
    elif stage == "result":
        assert operation.state == "finished" and operation.result is result
        assert registry.get("op") is None
    else:
        assert operation.state == "failed"
        assert isinstance(operation.error, ProviderUnavailableError)
        assert (registry.get("op") is None) == (stage == "release")
    if registry.get("op") is None:
        assert entry(registry) is not operation


@pytest.mark.parametrize("stage", ["result", "error", "release"])
@pytest.mark.parametrize("fault", [asyncio.CancelledError, SystemExit, KeyboardInterrupt])
@pytest.mark.parametrize("cancel", [False, True])
def test_capture_control_exception_publishes_and_reaches_owner_only(
    monkeypatch: pytest.MonkeyPatch, stage: str, fault: type[BaseException], cancel: bool
) -> None:
    registry = OperationRegistry(max_preparations=1)
    operation = entry(registry)

    def interrupted(*args: Any, **kwargs: Any) -> None:
        if cancel:
            registry.cancel("op", task_id="task")
        raise fault()

    monkeypatch.setattr(
        ResultSnapshot if stage == "result" else ErrorSnapshot, "capture", interrupted
    )

    async def run() -> None:
        waiters = [
            asyncio.create_task(registry.wait_for(operation, request_ready=ready))
            for ready in [True, False]
        ]
        await asyncio.sleep(0)
        with pytest.raises(fault), registry.preparing():
            if stage == "release":
                registry.release(operation, error=ProviderUnavailableError("offline"))
            else:
                registry.finish(operation, "finished" if stage == "result" else "failed")
        await asyncio.wait_for(asyncio.gather(*waiters), 5)
        assert_published(registry, operation)
        assert operation.result is None
        expected = (
            OperationCancelledError
            if cancel
            else (ProviderUnavailableError if stage == "release" else ProviderExecutionError)
        )
        assert isinstance(operation.error, expected)
        assert operation.error.__traceback__ is operation.error.__context__ is None
        with registry.preparing():
            pass

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["result", "error", "release"])
def test_cancel_and_unrelated_begin_remain_available_while_capture_runs(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    registry = OperationRegistry()
    operation = entry(registry)
    entered, resume = threading.Event(), threading.Event()
    snapshot_type = ResultSnapshot if stage == "result" else ErrorSnapshot
    original = snapshot_type.capture
    outcomes = []

    def blocked(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert resume.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshot_type, "capture", blocked)

    def publish() -> None:
        if stage == "release":
            registry.release(operation, error=ProviderUnavailableError("offline"))
        else:
            outcomes.append(
                registry.finish(operation, "finished" if stage == "result" else "failed")
            )

    thread = threading.Thread(target=publish)
    thread.start()
    checked = threading.Event()

    def cancel_and_begin() -> None:
        registry.cancel("op", task_id="task")
        assert entry(registry, "unrelated").state == "running"
        checked.set()

    probe = threading.Thread(target=cancel_and_begin)
    try:
        assert entered.wait(5)
        assert operation.state == "running" and not operation.done_event.is_set()
        # A bounded timeout detects accidental serialization under the global
        # lock without deadlocking the test's cleanup path.
        probe.start()
        assert checked.wait(5)
    finally:
        resume.set()
        thread.join(10)
        if probe.ident is not None:
            probe.join(10)
    assert not thread.is_alive()
    assert_published(registry, operation)
    assert operation.state == "cancelled" and operation.result is None
    if stage != "release":
        assert outcomes == ["cancelled"]


def test_real_encoder_faults_preserve_short_message_and_bound_errors() -> None:
    class BrokenDetails(dict):
        def items(self) -> Any:
            raise RuntimeError("serializer failed")

    for details in [BrokenDetails(x=1), "x" * 8192, object()]:
        snapshot = ErrorSnapshot.capture(ProviderUnavailableError("useful reason", data=details))
        error = snapshot.restore()
        assert isinstance(error, ProviderUnavailableError)
        assert error.message == "useful reason" and error.details == {}
        assert len(snapshot.payload) <= 4096
    huge = ErrorSnapshot.capture(ProviderUnavailableError("x" * 8192, data=object()))
    assert len(huge.payload) <= 4096
    assert isinstance(huge.restore(), ProviderUnavailableError)


def test_model_alias_round_trip_matches_response_serialization() -> None:
    class Response(BaseModel):
        schema_ref: str = Field(alias="schema")

    registry = OperationRegistry()
    operation = entry(registry)
    value = Response(schema="x")
    registry.finish(operation, "finished", result=value)
    assert registry.get("op") is operation
    assert operation.result == value
    assert operation.result.model_dump(by_alias=True) == {"schema": "x"}


@pytest.mark.parametrize("distinct_alias", [False, True])
def test_non_round_trippable_model_is_delivered_without_retention(distinct_alias: bool) -> None:
    class Excluded(BaseModel):
        required: str = Field(exclude=True)

    class DistinctAlias(BaseModel):
        value: str = Field(validation_alias="input", serialization_alias="output")

    value = DistinctAlias(input="x") if distinct_alias else Excluded(required="x")
    registry = OperationRegistry()
    operation = entry(registry)
    registry.finish(operation, "finished", result=value)
    assert_published(registry, operation)
    assert registry.get("op") is None and operation.result is value


def test_later_restore_failure_is_a_finite_typed_error() -> None:
    fail = False

    class Response(BaseModel):
        value: str

        @model_validator(mode="after")
        def check(self) -> Response:
            if fail:
                raise RuntimeError("private validator failure")
            return self

    registry = OperationRegistry()
    operation = entry(registry)
    registry.finish(operation, "finished", result=Response(value="x"))
    fail = True
    with pytest.raises(ProviderExecutionError, match="could not be restored"):
        _ = operation.result
    assert_published(registry, operation)


def test_late_completion_cannot_remove_a_replacement_owner() -> None:
    registry = OperationRegistry()
    stale = entry(registry)
    # Simulate a future external ownership change; a stale request may publish
    # its own detached outcome, but cannot remove or index the replacement.
    registry._operations.pop("op")
    replacement = entry(registry)
    registry.release(stale, error=ProviderUnavailableError("offline"))
    assert registry.get("op") is replacement and not replacement.terminal
    assert_published(registry, stale)


def test_concurrent_captures_publish_only_one_terminal_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OperationRegistry()
    operation = entry(registry)
    barrier = threading.Barrier(2)
    original = ResultSnapshot.capture
    outcomes = []

    def capture(*args: Any, **kwargs: Any) -> Any:
        barrier.wait(5)
        return original(*args, **kwargs)

    def publish(value: int) -> None:
        outcomes.append(registry.finish(operation, "finished", result={"value": value}))

    monkeypatch.setattr(ResultSnapshot, "capture", capture)
    threads = [threading.Thread(target=publish, args=(value,)) for value in [1, 2]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    assert outcomes == ["finished", "finished"]
    assert operation.result in [{"value": 1}, {"value": 2}]
    assert_published(registry, operation)
