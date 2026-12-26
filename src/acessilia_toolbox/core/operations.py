"""Operation identifiers and cooperative cancellation.

A caller may attach ``task_id``, ``operation_id`` and ``attempt_id`` headers to
a capability or artifact call.  The identifiers are optional so existing
clients keep working, but when an ``operation_id`` is present this registry is
the single place that owns its state:

``running``
    A request is executing (or waiting for a slot/cache/provider).
``cancel_requested``
    A cancel endpoint matched the operation and asked execution to stop.  This
    is not a confirmation that a provider stopped computing.
``cancelled``
    Cancellation won the terminal transition before a successful response.
    No successful operation result is retained or returned; already-started
    artifact/cache writes may remain.
``finished``
    The registry committed success before cancellation won the transition.
``failed``
    The registry committed failure without a winning cancellation.

The registry is process-local.  Deployments with independent Toolbox
endpoints share no state, and a load balancer must route the cancel request to
the replica that owns the operation. Joining also depends on retaining the
matching operation entry; eviction/restart ends local deduplication. These
limits are explicit in ADR-0019.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationCancelledError,
    OperationNotFoundError,
    ProviderExecutionError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.operation_retention import ErrorSnapshot, ResultSnapshot

OperationState = Literal[
    "running",
    "cancel_requested",
    "cancelled",
    "finished",
    "failed",
]

#: Identifiers travel in headers, so keep them short and log/URL-safe.
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_TERMINAL = frozenset({"cancelled", "finished", "failed"})


@runtime_checkable
class CancellableOperation(Protocol):
    """Structural subset of ``Operation`` that cooperative checkpoints need.

    Lets the executor/output-validation/result-builder cancellation checks
    accept a non-``Operation`` owner (for example a durable-store-backed
    proxy; see ``acessilia_toolbox.api.durable_wiring``) without depending on
    the process-local registry's concrete type.
    """

    operation_id: str

    @property
    def cancel_requested(self) -> bool: ...

# Explicit names also let the .env.example completeness guard inspect settings
# read through the shared parser below.
OPERATION_ENV_DEFAULTS = {
    "TOOLBOX_OPERATION_MAX_TERMINAL_ENTRIES": 64,
    "TOOLBOX_OPERATION_MAX_TERMINAL_BYTES": 32 * 1024 * 1024,
    "TOOLBOX_OPERATION_TTL_SECONDS": 900,
    "TOOLBOX_OPERATION_MAX_JOINERS": 16,
    "TOOLBOX_OPERATION_MAX_TOTAL_JOINERS": 128,
    "TOOLBOX_OPERATION_MAX_PREPARATIONS": 8,
}


@dataclass
class Operation:
    operation_id: str
    task_id: str
    attempt_id: str | None
    capability_id: str
    state: OperationState = "running"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    #: The response or error of the owner request, kept for a retry that joins
    #: the same operation instead of running the provider twice.
    _result: ResultSnapshot | None = field(default=None, repr=False)
    _transient_result: Any = field(default=None, repr=False)
    _error: ErrorSnapshot | None = field(default=None, repr=False)
    retained_bytes: int = 0
    expires_at: float | None = None
    joiners: int = 0
    request_fingerprint: str | None = field(default=None, repr=False)
    request_ready: threading.Event = field(default_factory=threading.Event)
    waiters: set[tuple[bool, asyncio.AbstractEventLoop, asyncio.Future[None]]] = field(
        default_factory=set,
        repr=False,
    )

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def terminal(self) -> bool:
        return self.state in _TERMINAL

    @property
    def result(self) -> Any:
        return self._result.restore() if self._result is not None else self._transient_result

    @property
    def error(self) -> Exception | None:
        # Raising a replayed error attaches a new traceback. Never attach it to
        # an object held by the registry or another retry.
        return self._error.restore() if self._error is not None else None

    def payload(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "state": self.state,
            "cancel_requested": self.cancel_requested,
        }


class OperationRegistry:
    """Thread-safe local states with terminal count/byte/TTL and admission budgets.

    Running entries are never evicted.  Old terminal entries can be removed
    when the registry is full; cancelling an unknown id is a 404, which is the
    same answer an old operation receives after its state was forgotten.
    """

    def __init__(
        self,
        *,
        max_terminal_entries: int = 64,
        max_terminal_bytes: int = 32 * 1024 * 1024,
        ttl_seconds: float = 900,
        max_joiners: int = 16,
        max_total_joiners: int = 128,
        max_preparations: int = 8,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        for name, value in {
            "max_terminal_entries": max_terminal_entries,
            "max_terminal_bytes": max_terminal_bytes,
            "ttl_seconds": ttl_seconds,
            "max_joiners": max_joiners,
            "max_total_joiners": max_total_joiners,
            "max_preparations": max_preparations,
        }.items():
            if not math.isfinite(value) or value <= 0:
                raise ConfigurationError(f"operation {name} must be positive and finite")
        self._lock = threading.Lock()
        self._operations: dict[str, Operation] = {}
        self._terminal_order: list[str] = []
        self._max_terminal_entries = max_terminal_entries
        self._max_terminal_bytes = max_terminal_bytes
        self._terminal_bytes = 0
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._max_joiners = max_joiners
        self._max_total_joiners = max_total_joiners
        self._joiners = 0
        self._waiters: set[asyncio.Future[None]] = set()
        self._preparations = threading.BoundedSemaphore(max_preparations)

    @classmethod
    def from_env(cls) -> OperationRegistry:
        def setting(variable: str) -> int:
            try:
                return int(os.environ.get(variable, str(OPERATION_ENV_DEFAULTS[variable])))
            except ValueError as exc:
                raise ConfigurationError(f"{variable} must be a positive integer") from exc

        return cls(
            max_terminal_entries=setting("TOOLBOX_OPERATION_MAX_TERMINAL_ENTRIES"),
            max_terminal_bytes=setting("TOOLBOX_OPERATION_MAX_TERMINAL_BYTES"),
            ttl_seconds=setting("TOOLBOX_OPERATION_TTL_SECONDS"),
            max_joiners=setting("TOOLBOX_OPERATION_MAX_JOINERS"),
            max_total_joiners=setting("TOOLBOX_OPERATION_MAX_TOTAL_JOINERS"),
            max_preparations=setting("TOOLBOX_OPERATION_MAX_PREPARATIONS"),
        )

    @contextlib.contextmanager
    def preparing(self) -> Iterator[None]:
        """Bound upload identity work independently of provider execution slots."""
        if not self._preparations.acquire(blocking=False):
            raise ProviderUnavailableError("operation preparation capacity exhausted; retry later")
        try:
            yield
        finally:
            self._preparations.release()

    @contextlib.contextmanager
    def joining(self, operation: Operation) -> Iterator[None]:
        """Bound a retry's entire preparation/wait/replay lifetime, without a worker."""
        with self._lock:
            if operation.joiners >= self._max_joiners or self._joiners >= self._max_total_joiners:
                raise ProviderUnavailableError("operation join capacity exhausted; retry later")
            operation.joiners += 1
            self._joiners += 1
        try:
            yield
        finally:
            with self._lock:
                operation.joiners -= 1
                self._joiners -= 1

    def _forget(self, operation_id: str) -> None:
        operation = self._operations.pop(operation_id)
        self._terminal_bytes -= operation.retained_bytes
        self._terminal_order.remove(operation_id)

    def _prune(self) -> None:
        """Under the lock, evict only terminal entries, oldest completion first."""
        now = self._clock()
        while self._terminal_order:
            oldest = self._operations[self._terminal_order[0]]
            if (
                len(self._terminal_order) <= self._max_terminal_entries
                and self._terminal_bytes <= self._max_terminal_bytes
                and oldest.expires_at is not None
                and oldest.expires_at > now
            ):
                break
            self._forget(oldest.operation_id)

    def _retain(self, operation: Operation) -> None:
        operation.expires_at = self._clock() + self._ttl_seconds
        operation.retained_bytes = (
            len(operation._result.payload) if operation._result is not None else 0
        ) + (len(operation._error.payload) if operation._error is not None else 0)
        self._terminal_order.append(operation.operation_id)
        self._terminal_bytes += operation.retained_bytes
        self._prune()

    def begin(
        self,
        operation_id: str,
        *,
        task_id: str | None,
        attempt_id: str | None,
        capability_id: str,
    ) -> tuple[Operation, bool]:
        """Return the operation and whether this caller owns its execution.

        A retry that arrives while the first attempt still runs, or after it
        finished, gets the same operation with ``owner=False``. The caller must
        check its request binding before joining the result. The provider runs
        once per ``operation_id`` while
        the state is retained, which is the property #406's retry budget needs.
        """
        operation_id = _validated(operation_id, "operation_id")
        task_id = _validated(task_id, "task_id")
        if attempt_id is not None:
            attempt_id = _validated(attempt_id, "attempt_id")
        with self._lock:
            self._prune()
            existing = self._operations.get(operation_id)
            if existing is not None:
                if existing.task_id != task_id:
                    # Do not disclose that another task owns this id.
                    raise OperationNotFoundError("unknown operation", operation_id=operation_id)
                if existing.capability_id != capability_id:
                    # Joining would hand this caller a result of another
                    # capability, which its route then casts to the wrong
                    # response model. The id is the caller's own, so naming
                    # the other capability discloses nothing.
                    raise InvalidInputError(
                        "operation_id is already used for another capability",
                        field="operation_id",
                        operation_id=operation_id,
                        capability_id=existing.capability_id,
                    )
                return existing, False
            operation = Operation(
                operation_id=operation_id,
                task_id=task_id,
                attempt_id=attempt_id,
                capability_id=capability_id,
            )
            self._operations[operation_id] = operation
            return operation, True

    def bind_request(self, operation: Operation, fingerprint: str) -> None:
        """Seal the owner's validated request before handing work to an executor/store."""
        with self._lock:
            ensure_not_cancelled(operation)
            if self._operations.get(operation.operation_id) is not operation or operation.terminal:
                raise InvalidInputError("cannot bind an inactive operation")
            if operation.request_fingerprint not in {None, fingerprint}:
                raise InvalidInputError("operation_id is already used for another request")
            operation.request_fingerprint = fingerprint
            self._signal(operation, request_ready=True)

    async def wait_for(self, operation: Operation, *, request_ready: bool = False) -> None:
        """Wait without occupying the worker pool needed by the owner or cancellation."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        waiter = (request_ready, loop, future)
        event = operation.request_ready if request_ready else operation.done_event
        with self._lock:
            if event.is_set():
                return
            if (
                len(operation.waiters) >= self._max_joiners
                or len(self._waiters) >= self._max_total_joiners
            ):
                raise ProviderUnavailableError("operation waiter capacity exhausted; retry later")
            operation.waiters.add(waiter)
            self._waiters.add(future)
        try:
            await future
        finally:
            with self._lock:
                operation.waiters.discard(waiter)
                self._waiters.discard(future)

    def _signal(self, operation: Operation, *, request_ready: bool = False) -> None:
        """Called under the registry lock, including from provider/cancel threads."""
        event = operation.request_ready if request_ready else operation.done_event
        event.set()
        for waiter in tuple(operation.waiters):
            ready, loop, future = waiter
            if ready == request_ready:
                try:
                    loop.call_soon_threadsafe(_wake_waiter, future)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
                    # The loop can close after registration or while scheduling.
                    # Mark the orphan cancelled; its callbacks cannot run on a
                    # closed loop. Do not prevent notification of live waiters.
                    with contextlib.suppress(RuntimeError):
                        future.cancel()
                operation.waiters.discard(waiter)
                self._waiters.discard(future)

    def check_request(self, operation: Operation, fingerprint: str) -> None:
        """Check a retry without changing the owner, its identity or its terminal state."""
        with self._lock:
            if operation.request_fingerprint == fingerprint:
                return
            if operation.request_fingerprint is None and (
                operation.error is not None or operation.cancel_requested
            ):
                # Preparation was refused/cancelled before an execution existed;
                # propagate that refusal, never a successful unrelated response.
                return
            raise InvalidInputError(
                "operation_id is already used for another request",
                field="operation_id",
                operation_id=operation.operation_id,
            )

    def cancel(self, operation_id: str, *, task_id: str | None) -> Operation:
        operation_id = _validated(operation_id, "operation_id")
        task_id = _validated(task_id, "task_id")
        with self._lock:
            self._prune()
            operation = self._operations.get(operation_id)
            if operation is None or operation.task_id != task_id:
                raise OperationNotFoundError("unknown operation", operation_id=operation_id)
            if operation.state == "running":
                operation.state = "cancel_requested"
                operation.cancel_event.set()
            return operation

    def finish(
        self,
        operation: Operation,
        state: Literal["cancelled", "finished", "failed"],
        *,
        result: Any = None,
        error: BaseException | None = None,
    ) -> OperationState:
        """Prepare optional replay outside the lock, then arbitrate and publish atomically."""
        return self._complete(operation, state, result=result, error=error)

    def release(self, operation: Operation, *, error: BaseException) -> None:
        """Finish an operation refused before execution without retaining its id.

        Capacity exhaustion and other refusals before the provider starts say
        nothing about the request; retaining the entry would make every retry
        join the old failure and never run (ADR-0019). The entry is finished
        and dropped in one critical section, so a later request with the same
        ``operation_id`` is admitted while one that already joined still gets
        the error. A cancel still wins: the id stays terminal as ``cancelled``
        so a retry does not start work after the cancel.
        """
        self._complete(operation, "failed", error=error, preparation=True)

    def _complete(
        self,
        operation: Operation,
        state: Literal["cancelled", "finished", "failed"],
        *,
        result: Any = None,
        error: BaseException | None = None,
        preparation: bool = False,
    ) -> OperationState:
        with self._lock:
            if operation.terminal:
                return operation.state
            if operation.cancel_event.is_set() or isinstance(error, OperationCancelledError):
                state = "cancelled"

        result_snapshot = None
        error_snapshot = None
        interruption = None
        normalized = None
        try:
            if state == "finished":
                result_snapshot = ResultSnapshot.capture(result, self._max_terminal_bytes)
            elif state != "cancelled":
                normalized = _retained_error(operation, error, preparation=preparation)
                error_snapshot = ErrorSnapshot.capture(normalized)
        except Exception:
            # Capture can itself fail (including MemoryError). Optional replay
            # must not change a produced success or strand a terminal owner.
            if state != "finished":
                error_snapshot = ErrorSnapshot.fallback(normalized)
        except BaseException as exc:
            # Publish a bounded unknown/refused outcome before propagating a
            # control exception to its owner. Never retain the exception itself.
            interruption = exc
            state = "failed"
            error_snapshot = ErrorSnapshot.fallback(
                _retained_error(operation, exc, preparation=preparation)
            )

        with self._lock:
            if not operation.terminal:
                # Cancellation can arrive during capture. Only this final
                # locked decision authorizes success, not the earlier snapshot.
                if operation.cancel_event.is_set() or isinstance(error, OperationCancelledError):
                    state = "cancelled"
                if state == "cancelled":
                    result_snapshot = None
                    # Registry ids are validated ASCII without JSON delimiters;
                    # cancellation publication needs no fallible serializer.
                    error_snapshot = ErrorSnapshot(
                        b'{"message":"operation was cancelled","details":{"operation_id":"'
                        + operation.operation_id.encode("ascii")
                        + b'"}}',
                        OperationCancelledError,
                    )
                operation._result = result_snapshot
                operation._error = error_snapshot
                operation._transient_result = (
                    result if state == "finished" and result_snapshot is None else None
                )
                operation.finished_at = time.time()
                if self._operations.get(operation.operation_id) is operation:
                    if (preparation and state != "cancelled") or (
                        state == "finished" and result_snapshot is None
                    ):
                        self._operations.pop(operation.operation_id)
                    else:
                        self._retain(operation)
                # Outcome and index/accounting are ready before terminal state
                # is visible. Both readiness paths observe the same publication.
                operation.state = state
                self._signal(operation)
                self._signal(operation, request_ready=True)
            final = operation.state
        if interruption is not None:
            raise interruption
        return final

    def get(self, operation_id: str) -> Operation | None:
        with self._lock:
            self._prune()
            return self._operations.get(operation_id)


def _wake_waiter(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _retained_error(
    operation: Operation, error: BaseException | None, *, preparation: bool = False
) -> Exception:
    """A retry must never inherit control exceptions from its owner's coroutine."""
    if operation.state == "cancelled":
        return OperationCancelledError(
            "operation was cancelled", operation_id=operation.operation_id
        )
    if isinstance(error, Exception):
        return error
    if preparation:
        return ProviderUnavailableError(
            "operation preparation was interrupted; retry later",
            operation_id=operation.operation_id,
        )
    return ProviderExecutionError(
        "operation owner was interrupted; execution outcome is unknown",
        operation_id=operation.operation_id,
    )


def ensure_not_cancelled(operation: CancellableOperation | None) -> None:
    """Raise once the operation's cooperative cancellation flag has been set."""
    if operation is not None and operation.cancel_requested:
        raise OperationCancelledError(
            "operation was cancelled", operation_id=operation.operation_id
        )


@dataclass
class ProviderCallEvidence:
    """What the executor proved about the provider call of one attempt.

    A durable owner creates one per attempt and exposes it as ``provider_call``
    on the operation it passes to the executor. The flags start ``False``, which
    means "outcome unknown". The evidence belongs to the attempt, never to an
    exception: an instance raised again by a later provider call proves nothing.
    """

    #: The executor ended, by failure or cache hit, without starting the provider call.
    not_entered: bool = False
    #: The provider execution call returned normally.
    returned: bool = False
    #: The provider execution call failed before any of its work was sent or started.
    never_started: bool = False
    #: The provider execution call failed after all the work it started had ended.
    ended: bool = False


def _provider_call(operation: CancellableOperation | None) -> ProviderCallEvidence | None:
    # Optional by design: process-local operations charge no durable slot.
    evidence = getattr(operation, "provider_call", None)
    return evidence if isinstance(evidence, ProviderCallEvidence) else None


def mark_provider_not_entered(operation: CancellableOperation | None) -> None:
    """Record that this attempt ended without starting its provider execution call.

    The executor marks its own pre-provider boundaries, a failure or a cache hit,
    so a caller arbitrating the outcome can distinguish "no execution call started" from "outcome
    unknown" without parsing exception types or messages.
    """
    evidence = _provider_call(operation)
    if evidence is not None:
        evidence.not_entered = True


def mark_provider_returned(operation: CancellableOperation | None) -> None:
    """Record that this attempt's provider execution call returned normally.

    An error or a timeout raised by the call must never reach this mark: it does
    not prove that remote computation stopped.
    """
    evidence = _provider_call(operation)
    if evidence is not None:
        evidence.returned = True


@dataclass
class _CallNotes:
    """What the adapter noted during one provider execution call."""

    work_started: bool = False
    #: The service gave a final answer to the last request it received.
    answered: bool = False
    #: A request was sent and nothing will tell whether its work ended.
    lost: bool = False
    never_started: list[BaseException] = field(default_factory=list)

    @property
    def all_work_ended(self) -> bool:
        """Whether every request got a final answer; a lost one outweighs the others."""
        return self.answered and not self.lost


#: The notes of the provider call running in this context.
_CALL_NOTES: ContextVar[_CallNotes | None] = ContextVar("toolbox_call_notes", default=None)


def note_work_started() -> None:
    """Record that the service received an execution request of this provider call.

    For adapters that send several. From here on a failure to send the next one says
    nothing about the work already done, so ``note_never_started`` no longer counts.
    """
    notes = _CALL_NOTES.get()
    if notes is not None:
        notes.work_started = True
        notes.answered = False


def note_work_ended() -> None:
    """Record that the service finished, or refused, the work it had received.

    For adapters, through ``providers.http_support``: a failure after it, such as an
    error answer or an unusable document, leaves nothing running.
    """
    notes = _CALL_NOTES.get()
    if notes is not None:
        notes.work_started = notes.answered = True


def note_work_lost() -> None:
    """Record that a request was sent and its outcome will never be known.

    It outweighs every other note of the same call, whatever a later request answers.
    """
    notes = _CALL_NOTES.get()
    if notes is not None:
        notes.work_started = notes.lost = True


def note_never_started(failure: BaseException) -> None:
    """Record that ``failure`` ended the provider call before any work started.

    For adapters: a request without a connection (``providers.http_support``) or a
    package that is not installed. Outside a provider call, or in a thread the
    adapter started itself, it does nothing.
    """
    notes = _CALL_NOTES.get()
    if notes is not None:
        notes.never_started.append(failure)


@contextlib.contextmanager
def provider_call(
    operation: CancellableOperation | None, *, in_process: bool = False
) -> Iterator[None]:
    """Run one provider execution call, collecting what its failure proves.

    ``never_started`` needs that no work started and that the error leaving the call
    was caused by a noted failure: an adapter that recovers from it and fails later
    proves nothing. ``ended`` needs a final answer to every request that was sent.
    An ``in_process`` provider has no other computation: when it raises, it ended.
    """
    notes = _CallNotes()
    token = _CALL_NOTES.set(notes)
    try:
        yield
    except BaseException as error:
        evidence = _provider_call(operation)
        cause: BaseException | None = error
        while cause is not None and not any(cause is noted for noted in notes.never_started):
            cause = cause.__cause__
        if evidence is not None:
            if cause is not None and not notes.work_started:
                evidence.never_started = True
            elif in_process or notes.all_work_ended:
                evidence.ended = True
        raise
    finally:
        _CALL_NOTES.reset(token)


def _validated(value: str | None, name: str) -> str:
    if value is None or not value:
        raise InvalidInputError(f"{name} is required with operation headers")
    if not _IDENTIFIER.fullmatch(value):
        raise InvalidInputError(f"{name} must be 1-200 log-safe characters", field=name)
    return value


__all__ = [
    "CancellableOperation",
    "Operation",
    "OperationRegistry",
    "OperationState",
    "ProviderCallEvidence",
    "ensure_not_cancelled",
    "mark_provider_not_entered",
    "mark_provider_returned",
    "note_never_started",
    "note_work_ended",
    "note_work_lost",
    "note_work_started",
    "provider_call",
]
