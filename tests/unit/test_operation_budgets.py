"""Process-local retention and independent preparation/join admission under pressure."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.fixtures.operation_requests import ENDPOINT, HEADERS, PAYLOAD, PDF
from tests.fixtures.operation_requests import client as client
from tests.unit.test_operation_request_identity import invoke

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    OperationNotFoundError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.operation_retention import ResultSnapshot
from acessilia_toolbox.core.operations import Operation, OperationRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


def entry(registry: OperationRegistry, name: str = "op") -> Operation:
    return registry.begin(name, task_id="task", attempt_id=None, capability_id="demo.run")[0]


def test_byte_budget_evicts_oldest_terminal_only_and_counts_snapshots() -> None:
    registry = OperationRegistry(max_terminal_bytes=40)
    active = entry(registry, "active")
    first, second = entry(registry, "first"), entry(registry, "second")
    registry.finish(first, "finished", result={"text": "x" * 16})
    registry.finish(second, "finished", result={"text": "y" * 16})
    assert registry.get("first") is None
    assert registry.get("second") is second
    assert registry.get("active") is active and not active.terminal
    assert registry._terminal_bytes == second.retained_bytes <= 40
    assert first.result == {"text": "x" * 16}  # already-attached callers still get their outcome


def test_ttl_is_from_completion_and_not_extended_by_replay() -> None:
    now = [10.0]
    registry = OperationRegistry(ttl_seconds=5, clock=lambda: now[0])
    active, completed = entry(registry, "active"), entry(registry)
    now[0] = 100.0
    registry.finish(completed, "finished", result={"ok": True})
    now[0] = 104.0
    assert entry(registry) is completed
    assert completed.result == {"ok": True}
    now[0] = 105.0
    with pytest.raises(OperationNotFoundError):
        registry.cancel("op", task_id="task")
    assert registry.get("active") is active
    assert registry._terminal_bytes == 0
    assert entry(registry) is not completed


@pytest.mark.parametrize("result", ["x" * 256, object()])
def test_unretained_success_still_reaches_attached_waiter(result: Any) -> None:
    registry = OperationRegistry(max_terminal_bytes=32)
    operation = entry(registry)

    async def run() -> None:
        waiter = asyncio.create_task(registry.wait_for(operation))
        await asyncio.sleep(0)
        assert registry.finish(operation, "finished", result=result) == "finished"
        await asyncio.wait_for(waiter, 5)
        assert operation.result is result
        assert registry.get("op") is None
        assert registry._terminal_bytes == 0
        assert entry(registry) is not operation

    asyncio.run(run())


def test_serialized_result_is_independent_of_owner_and_retry_mutations() -> None:
    registry = OperationRegistry()
    operation = entry(registry)
    result = {"items": [1]}
    registry.finish(operation, "finished", result=result)
    result["items"].append(2)
    replay = operation.result
    replay["items"].append(3)
    assert operation.result == {"items": [1]}


def test_failure_snapshot_drops_frames_context_attributes_and_replay_tracebacks() -> None:
    registry = OperationRegistry()
    operation = entry(registry)

    class LocalState:
        pass

    def fail() -> weakref.ReferenceType[LocalState]:
        state = LocalState()
        reference = weakref.ref(state)
        try:
            raise RuntimeError("private cause")
        except RuntimeError as cause:
            error = ProviderUnavailableError("provider offline", provider="stub")
            error.private_state = state
            try:
                raise error from cause
            except ProviderUnavailableError as caught:
                registry.finish(operation, "failed", error=caught)
        return reference

    reference = fail()
    gc.collect()
    assert reference() is None
    for _ in range(2):
        replay = operation.error
        assert isinstance(replay, ProviderUnavailableError)
        assert replay.to_payload() == {
            "code": "provider_unavailable",
            "message": "provider offline",
            "details": {"provider": "stub"},
        }
        assert replay.__traceback__ is replay.__cause__ is replay.__context__ is None
        assert not hasattr(replay, "private_state")
        with pytest.raises(ProviderUnavailableError):
            raise replay
    assert operation.error is not replay
    assert operation.error.__traceback__ is None


def test_large_or_non_json_error_details_are_bounded_and_untyped_errors_are_sanitized() -> None:
    registry = OperationRegistry()
    for index, detail in enumerate(["x" * 16384, object()]):
        operation = entry(registry, str(index))
        registry.finish(operation, "failed", error=ProviderUnavailableError("failed", data=detail))
        assert operation.retained_bytes <= 4096
        assert isinstance(operation.error, ProviderUnavailableError)
        assert operation.error.http_status == 503
        assert operation.error.details == {}
    operation = entry(registry, "unknown")
    registry.finish(operation, "failed", error=ValueError("private error"))
    assert type(operation.error) is RuntimeError
    assert str(operation.error) == "operation failed"


def test_join_limits_apply_per_operation_and_globally_and_recover_on_failure() -> None:
    registry = OperationRegistry(max_joiners=1, max_total_joiners=2)
    first, second, third = [entry(registry, str(index)) for index in range(3)]
    with registry.joining(first), registry.joining(second):
        for operation in [first, third]:
            with pytest.raises(ProviderUnavailableError), registry.joining(operation):
                pytest.fail("join budget exceeded")
    with pytest.raises(RuntimeError), registry.joining(third):
        raise RuntimeError("disconnected")
    assert registry._joiners == first.joiners == second.joiners == third.joiners == 0
    with registry.joining(first):
        assert first.joiners == 1


def test_waiter_limits_recover_after_cancellation_and_completion() -> None:
    registry = OperationRegistry(max_joiners=1, max_total_joiners=2)
    first, second, third = [entry(registry, str(index)) for index in range(3)]

    async def run() -> None:
        one, two = [asyncio.create_task(registry.wait_for(op)) for op in [first, second]]
        await asyncio.sleep(0)
        for operation in [first, third]:
            with pytest.raises(ProviderUnavailableError):
                await registry.wait_for(operation)
        one.cancel()
        with pytest.raises(asyncio.CancelledError):
            await one
        three = asyncio.create_task(registry.wait_for(third))
        await asyncio.sleep(0)
        for operation in [second, third]:
            registry.finish(operation, "finished", result={"ok": True})
        await asyncio.wait_for(asyncio.gather(two, three), 5)
        assert not registry._waiters
        assert not any(op.waiters for op in [first, second, third])

    asyncio.run(run())


@pytest.mark.parametrize("route", ["execute", "store"])
def test_preparation_refusal_does_not_poison_operation_id(
    client: TestClient, tmp_path: Path, route: str
) -> None:
    client.app.state.operations = registry = OperationRegistry(max_preparations=1)
    client.app.state.executor._store = FilesystemArtifactStore(tmp_path)

    def post() -> httpx.Response:
        if route == "execute":
            return invoke(client)
        return client.post(
            "/v1/artifacts", headers=HEADERS, files={"file": ("doc.pdf", PAYLOAD, PDF)}
        )

    with registry.preparing():
        assert post().status_code == 503
        assert registry.get(HEADERS["X-Acessilia-Operation-Id"]) is None
    first = post()
    assert first.status_code == 200, first.text
    operation = registry.get(HEADERS["X-Acessilia-Operation-Id"])
    with registry.preparing():
        assert post().status_code == 503
        assert registry.get(HEADERS["X-Acessilia-Operation-Id"]) is operation
        assert operation.state == "finished"
    assert post().json() == first.json()


@pytest.mark.parametrize("route", ["execute", "store"])
@pytest.mark.parametrize("capture_fault", [False, True])
def test_join_refusal_and_disconnect_recover_while_provider_slots_are_full(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    route: str,
    capture_fault: bool,
) -> None:
    registry = OperationRegistry(max_joiners=1, max_total_joiners=1, max_preparations=2)
    client.app.state.operations = registry
    client.app.state.execution_slots = threading.BoundedSemaphore(1)
    runner = client.app.state.executor
    runner._store = FilesystemArtifactStore(tmp_path)
    method = "execute" if route == "execute" else "store_artifact_stream"
    original = getattr(runner, method)
    entered, release = threading.Event(), threading.Event()
    calls = 0

    if capture_fault:

        def broken(*args: Any, **kwargs: Any) -> None:
            raise MemoryError("snapshot capture failed")

        monkeypatch.setattr(ResultSnapshot, "capture", broken)

    def blocked(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(15)
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, method, blocked)

    async def run() -> None:
        waiting = asyncio.Event()
        original_wait = registry.wait_for

        async def wait(operation: Operation, *, request_ready: bool = False) -> None:
            waiting.set()
            await original_wait(operation, request_ready=request_ready)

        monkeypatch.setattr(registry, "wait_for", wait)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(client.app), base_url="http://test"
        ) as api:

            async def post(operation_id: str | None = None) -> httpx.Response:
                headers = dict(HEADERS)
                if operation_id is not None:
                    headers["X-Acessilia-Operation-Id"] = operation_id
                return await api.post(
                    ENDPOINT if route == "execute" else "/v1/artifacts",
                    headers=headers,
                    files={"file": ("doc.pdf", PAYLOAD, PDF)},
                    data={"provider": "stub", "version": "1"} if route == "execute" else None,
                )

            owner = asyncio.create_task(post())
            pending = []
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                joined = asyncio.create_task(post())
                pending.append(joined)
                await asyncio.wait_for(waiting.wait(), 10)
                assert (await post()).status_code == 503  # per-operation/global join limit
                assert (await post("another")).status_code == 503  # owner slots still full
                assert not owner.done()
                joined.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await joined
                assert registry._joiners == 0
                waiting.clear()
                recovered = asyncio.create_task(post())
                pending.append(recovered)
                await asyncio.wait_for(waiting.wait(), 10)
            finally:
                release.set()
                result = await owner
                outcomes = await asyncio.gather(*pending, return_exceptions=True)
            assert result.status_code == 200
            assert outcomes[-1].json() == result.json()
            assert calls == 1
            assert registry._joiners == 0 and not registry._waiters

    asyncio.run(run())


@pytest.mark.parametrize(
    "name",
    [
        "max_terminal_entries",
        "max_terminal_bytes",
        "ttl_seconds",
        "max_joiners",
        "max_total_joiners",
        "max_preparations",
    ],
)
def test_invalid_budgets_are_configuration_errors(name: str) -> None:
    for value in [0, -1, float("nan"), float("inf")]:
        with pytest.raises(ConfigurationError):
            OperationRegistry(**{name: value})


def test_environment_budgets_are_applied_and_invalid_values_refuse_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOOLBOX_OPERATION_MAX_PREPARATIONS", "2")
    registry = OperationRegistry.from_env()
    with ExitStack() as stack:
        stack.enter_context(registry.preparing())
        stack.enter_context(registry.preparing())
        with pytest.raises(ProviderUnavailableError), registry.preparing():
            pytest.fail("environment preparation limit ignored")
    monkeypatch.setenv("TOOLBOX_OPERATION_TTL_SECONDS", "nonsense")
    with pytest.raises(ConfigurationError, match="TOOLBOX_OPERATION_TTL_SECONDS"):
        OperationRegistry.from_env()


def test_every_environment_budget_reaches_its_runtime_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = {
        "TOOLBOX_OPERATION_MAX_TERMINAL_ENTRIES": 2,
        "TOOLBOX_OPERATION_MAX_TERMINAL_BYTES": 300,
        "TOOLBOX_OPERATION_TTL_SECONDS": 7,
        "TOOLBOX_OPERATION_MAX_JOINERS": 3,
        "TOOLBOX_OPERATION_MAX_TOTAL_JOINERS": 5,
        "TOOLBOX_OPERATION_MAX_PREPARATIONS": 4,
    }
    for variable, value in settings.items():
        monkeypatch.setenv(variable, str(value))
    registry = OperationRegistry.from_env()
    # Configuration wiring is distinct from the pressure tests of each policy.
    assert (
        registry._max_terminal_entries,
        registry._max_terminal_bytes,
        registry._ttl_seconds,
        registry._max_joiners,
        registry._max_total_joiners,
    ) == (2, 300, 7, 3, 5)
    with ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(registry.preparing())
        with pytest.raises(ProviderUnavailableError), registry.preparing():
            pytest.fail("environment preparation limit ignored")
