"""Opt-in internal asynchronous slice on the authoritative operational store.

The REST ``:submit`` route and the application startup hook are opt-in
(``TOOLBOX_DURABLE_ASYNC=1`` with a durable store): ``create_app`` then builds
this dispatcher in its lifespan and owns ``run(stop)`` (including shutdown/drain).
Hosts that embed the dispatcher directly keep constructing it themselves.
The only supported slice is math.recognize@2 (the call selected for G07,
A11yDevs/acessilia-toolbox#322) with immutable stored input; this chooses no
production provider and introduces no logical/Core effect authority. The
closed @2 parameter object is validated before admission, so a command that
its contract would refuse is never queued.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import threading
import uuid
from collections.abc import Mapping
from functools import partial
from typing import Any, BinaryIO

from acessilia_toolbox.api.blocking import run_blocking
from acessilia_toolbox.api.durable_results import verified_artifact
from acessilia_toolbox.api.durable_wiring import acquire_attempt, run_and_complete
from acessilia_toolbox.core.durable_operations import DurableOperationStore, OperationRecord
from acessilia_toolbox.core.durable_operations_policy import validate_identifier
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    OperationNotFoundError,
    ToolboxError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.fingerprint import canonical_json
from acessilia_toolbox.operations.math_recognize import (
    CAPABILITY_ID,
    CAPABILITY_VERSION,
    parse_math_recognize_v2_request,
)

LOG = logging.getLogger(__name__)
MAX_INPUT_BYTES = 200 * 1024 * 1024
_CANONICAL_ARTIFACT_ID = re.compile(r"sha256:[0-9a-f]{64}")


class DurableDispatcher:
    def __init__(
        self,
        durable: DurableOperationStore,
        runner: CapabilityExecutor,
        *,
        max_physical_concurrency: int,
        slots: threading.BoundedSemaphore | None = None,
        lease_ttl_s: float = 30.0,
        renewal_interval_s: float = 5.0,
    ) -> None:
        if isinstance(max_physical_concurrency, bool) or max_physical_concurrency < 1:
            raise ConfigurationError("dispatcher physical concurrency must be positive")
        if not (
            math.isfinite(lease_ttl_s)
            and math.isfinite(renewal_interval_s)
            and 0 < renewal_interval_s < lease_ttl_s
        ):
            raise ConfigurationError("dispatcher renewal interval must be below its positive lease")
        self.durable = durable
        self.runner = runner
        self.max_physical_concurrency = max_physical_concurrency
        self.slots = slots if slots is not None else threading.BoundedSemaphore(
            max_physical_concurrency
        )
        self.lease_ttl_s = lease_ttl_s
        self.renewal_interval_s = renewal_interval_s
        self.worker_id = f"dispatch-{uuid.uuid4().hex}"

    async def submit(
        self,
        *,
        operation_id: str,
        task_id: str,
        provider_id: str,
        input_artifact_id: str,
        expected_authority_id: str,
        parameters: Mapping[str, Any] | None = None,
        language: str = "pt-BR",
        no_cache: bool = False,
        max_attempts: int = 3,
    ) -> OperationRecord:
        """Verify recoverable input and @2 parameters, then admit; never execute.

        Matching retained submissions need neither input nor provider execution.
        A new submission whose parameters ``math.recognize@2`` refuses fails
        with its 400 before admission: inside the provider call that refusal
        could not prove physical termination and would keep a slot charged.
        Callers must not replay an expired identity, including after its marker
        was deleted: opaque IDs cannot establish that history server-side.
        """
        if not _CANONICAL_ARTIFACT_ID.fullmatch(input_artifact_id):
            raise InvalidInputError("artifact_id must be sha256:<64 lowercase hex>")
        await run_blocking(self.durable.operational_identity, expected_authority_id)
        validate_identifier(operation_id, "operation_id")
        validate_identifier(task_id, "task_id")
        manifest, descriptor = self.runner.operation_binding(
            CAPABILITY_ID, CAPABILITY_VERSION, provider_id
        )
        try:
            await run_blocking(self.durable.get_operation, operation_id, task_id=task_id)
        except OperationNotFoundError:
            def verify() -> None:
                with verified_artifact(
                    self.runner, input_artifact_id, max_bytes=MAX_INPUT_BYTES
                ) as (_, ref):
                    parse_math_recognize_v2_request(
                        media_type=ref.media_type, parameters=parameters
                    )

            await run_blocking(verify)
        return await run_blocking(
            self.durable.admit,
            operation_id=operation_id,
            task_id=task_id,
            capability_id=CAPABILITY_ID,
            capability_version=CAPABILITY_VERSION,
            contract_binding=manifest.identity_binding(),
            provider_id=descriptor.id,
            provider_binding=descriptor.model_dump(mode="json"),
            input_artifact_id=input_artifact_id,
            parameters=parameters,
            language=language,
            no_cache=no_cache,
            max_attempts=max_attempts,
            repeatable=manifest.execution.idempotent,
            expected_authority_id=expected_authority_id,
        )

    async def run_once(self) -> OperationRecord | None:
        """Acquire one recoverable command; share sync ownership and physical budgets.

        Expected toolbox errors from execution are arbitrated and suppressed. Any
        other exception propagates after its terminal commit; ``run`` survives it.
        """
        if not self.slots.acquire(blocking=False):
            return None
        try:
            await run_blocking(
                self.durable.reconcile,
                max_physical_concurrency=self.max_physical_concurrency,
            )
            work = await acquire_attempt(self.durable, partial(
                self.durable.acquire_next,
                worker_id=self.worker_id,
                lease_ttl_s=self.lease_ttl_s,
                max_physical_concurrency=self.max_physical_concurrency,
                capability_id=CAPABILITY_ID,
                capability_version=CAPABILITY_VERSION,
                recoverable_input_only=True,
            ))
            if work is None:
                return None
            with contextlib.ExitStack() as stack:
                async def prepare_input() -> tuple[bytes | BinaryIO, str, str]:
                    manifest, descriptor = self.runner.operation_binding(
                        work.capability_id, work.capability_version, work.provider_id
                    )
                    if (
                        canonical_json(manifest.identity_binding())
                        != canonical_json(work.contract_binding)
                        or descriptor.model_dump(mode="json") != work.provider_binding
                    ):
                        raise ConfigurationError(
                            "sealed operational binding is no longer available"
                        )

                    def open_input() -> tuple[BinaryIO, str, str]:
                        stream, ref = stack.enter_context(verified_artifact(
                            self.runner, work.command_payload["input_artifact_id"],
                            max_bytes=MAX_INPUT_BYTES,
                        ))
                        return stream, ref.filename or "artifact", ref.media_type

                    return await run_blocking(open_input)

                # Expected terminal/fenced errors are arbitrated by the common
                # executor; they never grant permission to redispatch.
                with contextlib.suppress(ToolboxError):
                    await run_and_complete(
                        self.durable, self.runner, work,
                        prepare_input=prepare_input,
                        parameters=work.command_payload["parameters"],
                        language=work.command_payload["language"],
                        no_cache=work.command_payload["no_cache"],
                        retain_by_reference=True,
                        lease_ttl_s=self.lease_ttl_s,
                        renewal_interval_s=self.renewal_interval_s,
                    )
            return await run_blocking(
                self.durable.get_operation, work.operation_id, task_id=work.task_id,
                expected_authority_id=work.authority_id,
            )
        finally:
            self.slots.release()

    async def run(self, stop: asyncio.Event, *, poll_interval_s: float = 0.1) -> None:
        """Poll with a fixed bound; stopping drains current work without cancelling it.

        Per-iteration failures, toolbox or not, are logged and the loop pauses
        for ``poll_interval_s`` before polling again; only ``stop`` ends it.
        """
        if not math.isfinite(poll_interval_s) or poll_interval_s <= 0:
            raise ConfigurationError("dispatcher poll interval must be positive and finite")
        last_error: str | None = None
        while not stop.is_set():
            try:
                await self.run_once()
                last_error = None
            except ToolboxError as exc:
                if exc.code != last_error:
                    LOG.warning("durable dispatcher suspended: code=%s", exc.code)
                last_error = exc.code
            except Exception as exc:
                # A non-toolbox error (adapter RuntimeError, HTTP client error)
                # has already been arbitrated by run_and_complete: the attempt
                # is committed failed, so it is never redispatched, and keeps its
                # physical reservation unless the provider call had returned or
                # never started. One bad provider reply must not stop the
                # worker: log, pause for the poll interval, continue.
                key = f"unexpected:{type(exc).__name__}"
                if key != last_error:
                    LOG.error(
                        "durable dispatcher iteration failed; pausing: %s",
                        type(exc).__name__, exc_info=exc,
                    )
                last_error = key
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll_interval_s)
