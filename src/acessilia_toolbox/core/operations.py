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
from dataclasses import dataclass, field
from typing import Any, Literal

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
        def setting(name: str, default: int) -> int:
            variable = f"TOOLBOX_OPERATION_{name.upper()}"
            try:
                return int(os.environ.get(variable, str(default)))
            except ValueError as exc:
                raise ConfigurationError(f"{variable} must be a positive integer") from exc

        return cls(
            max_terminal_entries=setting("max_terminal_entries", 64),
            max_terminal_bytes=setting("max_terminal_bytes", 32 * 1024 * 1024),
            ttl_seconds=setting("ttl_seconds", 900),
            max_joiners=setting("max_joiners", 16),
            max_total_joiners=setting("max_total_joiners", 128),
            max_preparations=setting("max_preparations", 8),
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
        """Commit and return the authoritative terminal decision under the lock."""
        with self._lock:
            if operation.terminal:
                return operation.state
            if operation.cancel_event.is_set() or isinstance(error, OperationCancelledError):
                state = "cancelled"
            operation.state = state
            operation.finished_at = time.time()
            if state == "finished":
                operation._result = ResultSnapshot.capture(result, self._max_terminal_bytes)
                if operation._result is None:
                    # Deliver the owner's response to already-attached callers,
                    # but never retain an oversized/unserializable result by id.
                    operation._transient_result = result
                    self._operations.pop(operation.operation_id, None)
            else:
                operation._error = ErrorSnapshot.capture(_retained_error(operation, error))
            if self._operations.get(operation.operation_id) is operation:
                self._retain(operation)
            self._signal(operation)
            self._signal(operation, request_ready=True)
            return state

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
        with self._lock:
            if operation.terminal:
                return
            cancelled = operation.cancel_event.is_set()
            operation.state = "cancelled" if cancelled else "failed"
            operation.finished_at = time.time()
            operation._error = ErrorSnapshot.capture(
                _retained_error(operation, error, preparation=True)
            )
            self._signal(operation)
            self._signal(operation, request_ready=True)
            if not cancelled:
                self._operations.pop(operation.operation_id, None)
                return
            self._retain(operation)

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


def ensure_not_cancelled(operation: Operation | None) -> None:
    """Raise once the operation's cooperative cancellation flag has been set."""
    if operation is not None and operation.cancel_requested:
        raise OperationCancelledError(
            "operation was cancelled", operation_id=operation.operation_id
        )


def _validated(value: str | None, name: str) -> str:
    if value is None or not value:
        raise InvalidInputError(f"{name} is required with operation headers")
    if not _IDENTIFIER.fullmatch(value):
        raise InvalidInputError(f"{name} must be 1-200 log-safe characters", field=name)
    return value


__all__ = [
    "Operation",
    "OperationRegistry",
    "OperationState",
    "ensure_not_cancelled",
]
