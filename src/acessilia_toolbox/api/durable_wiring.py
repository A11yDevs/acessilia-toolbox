"""REST <-> ``DurableOperationStore`` wiring (#255 operational identity).

When a durable operational store is configured (opt-in; see
``acessilia_toolbox.api.app._durable_store_from``), REST execution, status
(via idempotent replay) and cancellation are driven entirely by the durable
store: it is the single source of truth for admission, ownership, terminal
outcome and cancellation. The process-local ``OperationRegistry`` is not
consulted or mutated on this path, so it never becomes an independent,
restart-losing record of state the durable store is also tracking.

Architecture for this single-host pilot slice: the HTTP request that admits a
new operation claims it as its own synchronous worker (via
``DurableOperationStore.acquire``, targeted by ``operation_id`` rather than
the broker-less ``acquire_next`` picker, so one HTTP request never ends up
executing and returning a *different* operation's command). A concurrent
retry that cannot claim the row (already owned) falls back to bounded polling
against the authoritative record instead of an in-process wait/notify queue,
trading a little latency for a much smaller surface than reproducing the
in-memory registry's joiner/waiter budgets. This is an explicit, documented
scope decision for the pilot, not a claim that it matches the legacy
registry's instant in-process notification.

Identity surface for Core (see ``docs/durable-operations-store.md``):

- Response header ``X-Acessilia-Authority-Id``: the current store's bound,
  opaque ``store_metadata.authority_id``, set on every durable-backed
  execute/cancel response, success or error.
- Request header ``X-Acessilia-Expected-Authority-Id`` (optional): a
  previously observed authority id. A mismatch fails closed with
  ``409 authority_mismatch`` before any admission/mutation. Its absence is
  treated as inconclusive, never as a positive confirmation that this is the
  same authority as a prior call.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, BinaryIO

from acessilia_toolbox.api.blocking import drain_task, run_blocking
from acessilia_toolbox.api.durable_results import (
    restore_response,
    retain_response,
    serialize_response,
)
from acessilia_toolbox.api.schemas import ExecutionResponse, OperationCancelResponse
from acessilia_toolbox.core.durable_operations_policy import (
    OperationInterruptedBeforeExecutionError,
    OperationWaitTimeoutError,
    StaleOwnershipError,
)
from acessilia_toolbox.core.errors import (
    OperationCancelledError,
    ProviderExecutionError,
    ProviderUnavailableError,
    ToolboxError,
)
from acessilia_toolbox.core.operation_retention import ERROR_SNAPSHOT_BYTES, bounded_json
from acessilia_toolbox.core.operations import ProviderCallEvidence

if TYPE_CHECKING:
    from acessilia_toolbox.core.durable_operations import AcquiredWork, DurableOperationStore
    from acessilia_toolbox.core.executor import CapabilityExecutor

#: Additive identity headers (see module docstring); absence preserves the
#: legacy, identity-free behaviour of the surface they decorate.
AUTHORITY_ID_HEADER = "X-Acessilia-Authority-Id"
AUTHORITY_ID_EXPECTED_HEADER = "X-Acessilia-Expected-Authority-Id"
LEGACY_AUTHORITY_ID_EXPECTED_HEADER = "X-Acessilia-Authority-Id-Expected"
OPERATIONS_PROFILE_HEADER = "X-Acessilia-Operations-Profile"
OPERATIONS_PROFILE = "operations.v1-candidate"

_POLL_INTERVAL_S = 0.1
_MAX_POLL_WAIT_S = 130.0
_LEASE_RENEWAL_INTERVAL_S = 5.0


class _ReplayedToolboxError(ToolboxError):
    """A durably retained error, replayed with its original code/http_status."""


def input_artifact_identity(source: Mapping[str, Any]) -> str:
    """Canonical identity string ``DurableOperationStore.admit`` protects as input.

    For a stored artifact reference this is the artifact id itself; for a raw
    upload (never necessarily stored as a retrievable artifact) this is the
    content digest computed by ``operation_identity.upload_identity`` — the
    durable store only uses it as an opaque dedup/protection key, not as proof
    that an artifact with that id is retrievable from the artifact store.
    """
    if source.get("kind") == "artifact":
        return str(source["artifact_id"])
    return str(source["content"])


def _error_payload(
    exc: BaseException, *, provider_not_entered: bool = False
) -> dict[str, Any]:
    if isinstance(exc, ToolboxError):
        payload: dict[str, Any] = {
            "code": exc.code,
            "http_status": exc.http_status,
            "message": exc.message,
        }
        if exc.details and bounded_json(exc.details, ERROR_SNAPSHOT_BYTES) is not None:
            payload["details"] = exc.details
        return payload
    if isinstance(exc, (asyncio.CancelledError, SystemExit, KeyboardInterrupt)):
        if provider_not_entered:
            # The same evidence releases the physical slot: nothing is uncertain.
            return _error_payload(OperationInterruptedBeforeExecutionError(
                "execution attempt was interrupted before the provider execution call"
            ))
        # Drained after ownership handoff (see api.blocking.run_blocking): the
        # provider call may have actually succeeded or failed, but that
        # outcome was discarded by the interruption. This is genuine
        # uncertainty, not a proven failure (contract item 5 / OP-01).
        return {
            "code": "operation_outcome_uncertain",
            "http_status": 409,
            "message": "execution attempt was interrupted after ownership handoff",
        }
    return {"code": "internal_error", "http_status": 500, "message": "operation failed"}


def _replayed_error(payload: Mapping[str, Any] | None) -> ToolboxError:
    data = dict(payload or {})
    err = _ReplayedToolboxError(
        str(data.get("message", "operation failed")), **dict(data.get("details") or {})
    )
    err.code = str(data.get("code", "internal_error"))
    err.http_status = int(data.get("http_status", 500))
    return err


class _DurableCancelProxy:
    """Satisfies ``operations.CancellableOperation`` against durable state.

    Each cooperative checkpoint inside the executor costs one small WAL read
    (cheap and concurrent with writers), not a free in-memory flag check. For
    this pilot's bounded checkpoint count per execution, that trade-off is
    acceptable and keeps cancellation observation strictly consistent with
    the authoritative durable record instead of a second, driftable copy.

    Clock: the store has no injected clock; each mutation takes an optional
    ``now`` that defaults to ``time.time()``. The executor checkpoint has no
    way to pass one, so the lease comparison here uses that same default wall
    clock. A caller passing an explicit ``now`` to store methods (tests,
    simulated time) is not mirrored here; the store's own fenced
    ``complete_attempt`` remains the authoritative lease check either way.
    """

    def __init__(self, durable: DurableOperationStore, acquired: AcquiredWork) -> None:
        self._durable = durable
        self._acquired = acquired
        self.operation_id = acquired.operation_id
        self.ownership_lost = False
        #: Written by the executor; one proxy, and so one record, per attempt.
        self.provider_call = ProviderCallEvidence()

    @property
    def cancel_requested(self) -> bool:
        if self.ownership_lost:
            raise StaleOwnershipError("durable execution lost lease renewal")
        record = self._durable.get_operation(
            self._acquired.operation_id,
            task_id=self._acquired.task_id,
            expected_authority_id=self._acquired.authority_id,
        )
        if not record.cancel_requested and (
            record.state != "running"
            or record.ownership_generation != self._acquired.ownership_generation
            or record.lease_expires_at is None
            or record.lease_expires_at <= time.time()
        ):
            raise StaleOwnershipError("durable execution no longer owns publication")
        return record.cancel_requested


def replay_response(
    durable: DurableOperationStore,
    operation_id: str,
    *,
    task_id: str,
    expected_authority_id: str | None,
    runner: CapabilityExecutor | None = None,
) -> ExecutionResponse:
    """Return a terminal outcome's result without re-executing the provider."""
    result = durable.get_result(
        operation_id, task_id=task_id, expected_authority_id=expected_authority_id
    )
    if result.state == "failed":
        error = _replayed_error(result.error)
        error.details.update(
            authority_id=result.authority_id,
            operation_id=operation_id,
            state="failed",
            terminal=True,
        )
        raise error
    if result.result_inline is None:
        if runner is None or result.result_artifact_id is None:
            raise ProviderExecutionError("durable result reference cannot be retrieved")
        response = restore_response(runner, result.result_artifact_id)
        if (
            response.provenance.capability != result.capability_id
            or response.provenance.capability_version != result.capability_version
            or response.provider != result.provider_id
        ):
            raise ProviderExecutionError("durable result binding does not match its operation")
        return response
    return ExecutionResponse.model_validate(result.result_inline)


async def _await_durable_terminal(
    durable: DurableOperationStore,
    operation_id: str,
    *,
    task_id: str,
    expected_authority_id: str | None,
    poll_interval_s: float = _POLL_INTERVAL_S,
    max_wait_s: float = _MAX_POLL_WAIT_S,
) -> None:
    """Bounded poll for a concurrent attempt this request did not win.

    See the module docstring: this pilot trades a little latency for a much
    smaller surface than the legacy in-memory registry's instant notify.
    """
    deadline = time.monotonic() + max_wait_s
    while True:
        await run_blocking(durable.reconcile)
        record = await run_blocking(
            durable.get_operation,
            operation_id,
            task_id=task_id,
            expected_authority_id=expected_authority_id,
        )
        if record.terminal:
            return
        if time.monotonic() >= deadline:
            raise OperationWaitTimeoutError(
                "durable operation is still in progress; retry later",
                operation_id=operation_id,
                authority_id=record.authority_id,
                state=record.state,
                terminal=False,
            )
        await asyncio.sleep(poll_interval_s)


async def acquire_attempt(
    durable: DurableOperationStore, acquire: Callable[[], AcquiredWork | None]
) -> AcquiredWork | None:
    """Run ``acquire`` in a thread without losing an attempt its task cannot receive.

    ``run_blocking`` joins the thread before it raises the interruption, but the
    work the thread acquired never reaches the caller. No other owner knows that
    attempt, so it is ended here, before the interruption propagates: the
    executor was never called. If ``acquire`` itself raised, its commit is
    unknown and nothing is released.
    """
    acquired: AcquiredWork | None = None

    def capture() -> AcquiredWork | None:
        nonlocal acquired
        acquired = acquire()
        return acquired

    try:
        return await run_blocking(capture)
    except BaseException as exc:
        if acquired is not None:
            try:
                await _complete_failed(durable, acquired, exc, provider_not_entered=True)
            finally:
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_not_entered",
                    evidence_detail=(
                        "owner task interrupted during acquisition; "
                        "the executor was never called"
                    ),
                )
        raise


async def run_and_complete(
    durable: DurableOperationStore,
    runner: CapabilityExecutor,
    acquired: AcquiredWork,
    *,
    prepare_input: Callable[[], Awaitable[tuple[bytes | BinaryIO, str, str]]],
    parameters: Mapping[str, Any],
    language: str,
    no_cache: bool,
    retain_by_reference: bool = False,
    lease_ttl_s: float = 30.0,
    renewal_interval_s: float | None = None,
) -> ExecutionResponse:
    """Execute as the fenced owner, then commit one authoritative terminal outcome.

    A result over the store's inline cap is retained by reference, as every
    asynchronous result is: its size is known only after the provider has run,
    so refusing it here would fail work that succeeded.
    """
    proxy = _DurableCancelProxy(durable, acquired)
    stop_renewal = asyncio.Event()
    provider_completed = False
    #: Provider entry is tracked separately from the logical outcome: a failure
    #: proven before the provider call started (input preparation, sealed-binding
    #: drift, pre-entry cancellation) must not leave physical capacity charged
    #: forever, while any other exception keeps the conservative DO-03 charge.
    provider_failure: BaseException | None = None
    executor_entered = False

    async def renew() -> None:
        while not stop_renewal.is_set():
            try:
                await asyncio.wait_for(
                    stop_renewal.wait(),
                    timeout=renewal_interval_s or _LEASE_RENEWAL_INTERVAL_S,
                )
            except TimeoutError:
                try:
                    renewed = await run_blocking(
                        durable.renew_lease,
                        operation_id=acquired.operation_id,
                        ownership_generation=acquired.ownership_generation,
                        worker_id=acquired.worker_id,
                        lease_ttl_s=lease_ttl_s,
                    )
                except ToolboxError:
                    proxy.ownership_lost = True
                    return
                if not renewed.renewed:
                    proxy.ownership_lost = True
                    return

    renewal = asyncio.create_task(renew())
    try:
        payload, filename, media_type = await prepare_input()
        executor_entered = True
        result = await run_blocking(
            runner.execute,
            acquired.capability_id,
            payload,
            filename=filename,
            media_type=media_type,
            provider_id=acquired.provider_id,
            capability_version=acquired.capability_version,
            parameters=parameters,
            language=language,
            no_cache=no_cache,
            operation=proxy,
        )
        provider_completed = True
        response = ExecutionResponse(
            status=result.status,
            capability=result.capability,
            provider=result.provider,
            artifacts=result.artifacts,
            document=result.document,
            provenance=result.provenance,
        )
        artifact_id = None
        outputs: list[str] = []
        payload = await run_blocking(serialize_response, response)
        inline: bytes | None = None
        if not retain_by_reference and await run_blocking(durable.fits_inline, payload):
            inline = payload
        if inline is None:
            # Renewal covers artifact publication/readback and terminal commit,
            # not just inference. Started writes can survive cancellation.
            artifact_id, outputs = await run_blocking(
                retain_response, runner, response, proxy, payload=payload
            )
        await run_blocking(durable.reconcile)
        record = await run_blocking(
            durable.complete_attempt,
            operation_id=acquired.operation_id,
            ownership_generation=acquired.ownership_generation,
            worker_id=acquired.worker_id,
            outcome="finished",
            result_inline=inline,
            result_artifact_id=artifact_id,
            output_artifact_ids=outputs,
            provenance=response.provenance.model_dump(mode="json"),
        )
        if record.state == "cancelled":
            raise OperationCancelledError(
                "operation was cancelled", operation_id=acquired.operation_id
            )
        return response
    except BaseException as exc:
        provider_failure = exc
        cancelled = await _complete_failed(
            durable, acquired, exc,
            provider_not_entered=(
                not executor_entered
                or proxy.provider_call.not_entered
                or proxy.provider_call.never_started
            ),
        )
        if cancelled:
            raise OperationCancelledError(
                "operation was cancelled", operation_id=acquired.operation_id
            ) from None
        raise
    finally:
        try:
            if provider_completed:
                # A returned successful call proves physical completion even when
                # storing/committing its result fails or loses ownership afterwards.
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_termination_confirmed",
                    evidence_detail="provider execution returned a completed result",
                )
            elif provider_failure is not None and proxy.provider_call.returned:
                # The provider call returned and the executor failed afterwards: a
                # cancellation checkpoint, output validation, version check or
                # storage. The execution is as finished as in the branch above.
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_termination_confirmed",
                    evidence_detail=(
                        "provider execution call returned; "
                        "the attempt failed or was cancelled afterwards"
                    ),
                )
            elif provider_failure is not None and proxy.provider_call.ended:
                # The service answered every request it received, or the provider ran
                # in this process: the call failed, and nothing is left running.
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_termination_confirmed",
                    evidence_detail=(
                        "the provider call failed after all the work it started had ended"
                    ),
                )
            elif provider_failure is not None and proxy.provider_call.never_started:
                # No connection for the execution request, or a package that is not
                # installed: no work exists. A stopped service must not keep one
                # slot per refused call.
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_not_entered",
                    evidence_detail=(
                        "the provider call failed before any work was sent or started"
                    ),
                )
            elif provider_failure is not None and (
                not executor_entered or proxy.provider_call.not_entered
            ):
                # Either the failure happened while preparing the input (the
                # executor was never called), or the executor proved it ended
                # before its provider execution call: a pre-entry failure, or a
                # cache hit whose waiting task was interrupted. Pre-entry adapter hooks
                # (request validation, version probes) may have contacted the
                # provider, but no execution call was started, so there is no
                # execution to be uncertain about. This branch and the three above
                # are the only exceptional paths allowed to release the physical
                # reservation; a cancellation or timeout raised inside the
                # provider call never reaches either.
                await run_blocking(
                    durable.confirm_attempt_terminated,
                    attempt_id=acquired.attempt_id,
                    evidence_kind="provider_not_entered",
                    evidence_detail=(
                        "execution ended before the provider execution call; "
                        "no execution call was started"
                    ),
                )
        finally:
            stop_renewal.set()
            # Always drain the lease task, including repeated HTTP cancellation.
            await drain_task(renewal)


async def _complete_failed(
    durable: DurableOperationStore,
    acquired: AcquiredWork,
    exc: BaseException,
    *,
    provider_not_entered: bool,
) -> bool:
    """Arbitrate logical failure/cancellation without claiming remote physical stop."""
    try:
        record = await run_blocking(
            durable.complete_attempt,
            operation_id=acquired.operation_id,
            ownership_generation=acquired.ownership_generation,
            worker_id=acquired.worker_id,
            outcome="failed",
            error=_error_payload(exc, provider_not_entered=provider_not_entered),
        )
    except ToolboxError:
        # The owner's original exception still takes priority over a
        # secondary failure arbitrating the terminal commit.
        return False
    if isinstance(exc, ToolboxError):
        exc.details.update(
            authority_id=record.authority_id,
            operation_id=record.operation_id,
            state=record.state,
            terminal=record.terminal,
        )
    return record.state == "cancelled"


async def admit_and_run(
    *,
    durable: DurableOperationStore,
    runner: CapabilityExecutor,
    slots: threading.BoundedSemaphore,
    max_physical_concurrency: int,
    capability_id: str,
    provider_id: str,
    capability_version: int,
    contract_binding: Mapping[str, Any],
    provider_binding: Mapping[str, Any],
    operation_id: str,
    task_id: str,
    source: Mapping[str, Any],
    prepare_input: Callable[[], Awaitable[tuple[bytes | BinaryIO, str, str]]],
    parameters: Mapping[str, Any],
    language: str,
    no_cache: bool,
    expected_authority_id: str | None,
) -> ExecutionResponse:
    """Admit (or idempotently replay) and, if owned, execute+commit a capability call."""
    record = await run_blocking(
        durable.admit,
        operation_id=operation_id,
        task_id=task_id,
        capability_id=capability_id,
        capability_version=capability_version,
        contract_binding=contract_binding,
        provider_id=provider_id,
        provider_binding=provider_binding,
        input_artifact_id=input_artifact_identity(source),
        parameters=parameters,
        language=language,
        no_cache=no_cache,
        expected_authority_id=expected_authority_id,
    )
    if record.terminal:
        return await run_blocking(
            replay_response,
            durable,
            operation_id,
            task_id=task_id,
            expected_authority_id=expected_authority_id,
            runner=runner,
        )

    if not slots.acquire(blocking=False):
        raise ProviderUnavailableError(
            "execution capacity exhausted; retry later", operation_id=operation_id
        )
    slot_held = True
    try:
        acquired = await acquire_attempt(durable, partial(
            durable.acquire,
            operation_id=operation_id,
            task_id=task_id,
            worker_id=f"reqw-{uuid.uuid4().hex[:12]}",
            max_physical_concurrency=max_physical_concurrency,
            expected_authority_id=expected_authority_id,
        ))
        if acquired is None:
            slots.release()
            slot_held = False
            current = await run_blocking(
                durable.get_operation,
                operation_id,
                task_id=task_id,
                expected_authority_id=expected_authority_id,
            )
            if current.state == "queued":
                raise ProviderUnavailableError(
                    "physical execution capacity exhausted; retry later",
                    operation_id=operation_id,
                    terminal=False,
                )
            await _await_durable_terminal(
                durable, operation_id, task_id=task_id, expected_authority_id=expected_authority_id
            )
            return await run_blocking(
                replay_response,
                durable,
                operation_id,
                task_id=task_id,
                expected_authority_id=expected_authority_id,
                runner=runner,
            )
        return await run_and_complete(
            durable,
            runner,
            acquired,
            prepare_input=prepare_input,
            parameters=parameters,
            language=language,
            no_cache=no_cache,
        )
    finally:
        if slot_held:
            slots.release()


def cancel_via_durable_store(
    durable: DurableOperationStore,
    operation_id: str,
    *,
    task_id: str,
    expected_authority_id: str | None,
) -> OperationCancelResponse:
    record = durable.request_cancel(
        operation_id, task_id=task_id, expected_authority_id=expected_authority_id
    )
    return OperationCancelResponse(**record.legacy_cancel_projection())


def status_payload(record: Any) -> dict[str, Any]:
    """Project the durable DTO onto the pinned candidate status contract."""

    def stamp(value: float | None) -> str | None:
        return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None

    return {
        "contract_version": OPERATIONS_PROFILE,
        "authority_id": record.authority_id,
        "operation_id": record.operation_id,
        "capability": record.capability_id,
        "capability_version": record.capability_version,
        "provider": record.provider_id,
        "state": record.state,
        "terminal": record.terminal,
        "cancel_requested": record.cancel_requested,
        "result_availability": record.result_availability,
        "physical_execution": record.physical_execution,
        "admitted_at": stamp(record.admitted_at),
        "updated_at": stamp(record.updated_at),
        "completed_at": stamp(record.completed_at),
        "attempt": {
            "execution_attempt_id": record.current_attempt_id,
            "execution_attempt_number": record.execution_attempt_number,
            "ownership_generation": record.ownership_generation,
            "lease_expires_at": stamp(record.lease_expires_at),
        },
        "retention": {
            "earliest_retained_at": stamp(record.earliest_retained_at),
            "result_expires_at": stamp(record.result_expires_at),
            "marker_expires_at": stamp(record.marker_expires_at),
        },
        "error": record.error,
    }
