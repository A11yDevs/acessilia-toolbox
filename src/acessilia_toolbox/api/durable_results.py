"""Verified retained execution envelopes; no new public result representation."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

from acessilia_toolbox.api.schemas import ExecutionResponse
from acessilia_toolbox.core.artifact import ArtifactRef, shards
from acessilia_toolbox.core.errors import ProviderExecutionError
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes, fingerprint_stream
from acessilia_toolbox.core.input_memory import DEFAULT_MAX_IN_MEMORY_INPUT_BYTES
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled

MAX_RESULT_BYTES = DEFAULT_MAX_IN_MEMORY_INPUT_BYTES


@contextmanager
def verified_artifact(
    runner: CapabilityExecutor, artifact_id: str, *, max_bytes: int
) -> Iterator[tuple[BinaryIO, ArtifactRef]]:
    """Read bounded immutable content and verify bytes, identity and metadata."""
    canonical_id = "sha256:" + shards(artifact_id)[2]
    with tempfile.TemporaryFile() as stream:
        ref = runner.retrieve_artifact_to(canonical_id, stream, max_bytes=max_bytes)
        digest = fingerprint_stream(stream, max_bytes=max_bytes)
        size = stream.tell()
        if digest != canonical_id or ref.artifact_id.removeprefix("sha256:") != digest[7:]:
            raise ProviderExecutionError("durable artifact digest verification failed")
        if size != ref.size:
            raise ProviderExecutionError("durable artifact size verification failed")
        stream.seek(0)
        yield stream, ref


def serialize_response(response: ExecutionResponse) -> bytes:
    """Serialize the response envelope once, as canonical UTF-8 JSON."""
    return canonical_json(response.model_dump(mode="json"), allow_nan=False).encode("utf-8")


def retain_response(
    runner: CapabilityExecutor, response: ExecutionResponse,
    operation: CancellableOperation | None = None,
    *,
    payload: bytes | None = None,
) -> tuple[str, list[str]]:
    """Persist and read back the whole envelope before its terminal decision.

    Artifact collection must consult the operational store's protected IDs. No
    inline fallback is permitted here, even for inline-capable provider output.
    ``payload`` may carry the envelope already serialized once by the caller.
    """
    if payload is None:
        payload = serialize_response(response)
    if len(payload) > MAX_RESULT_BYTES:
        raise ProviderExecutionError("durable result exceeds the retained envelope limit")
    outputs: list[str] = []
    remaining = MAX_RESULT_BYTES
    for artifact in response.artifacts:
        ensure_not_cancelled(operation)
        with verified_artifact(runner, artifact.artifact_id, max_bytes=remaining) as (_, ref):
            remaining -= ref.size
        outputs.append(artifact.artifact_id)
    ensure_not_cancelled(operation)
    ref = runner.store_artifact(payload, media_type="application/json")
    if "sha256:" + shards(ref.artifact_id)[2] != fingerprint_bytes(payload):
        raise ProviderExecutionError("durable result publication returned a different identity")
    ensure_not_cancelled(operation)
    with verified_artifact(runner, ref.artifact_id, max_bytes=MAX_RESULT_BYTES):
        pass
    ensure_not_cancelled(operation)
    return ref.artifact_id, outputs


def restore_response(runner: CapabilityExecutor, artifact_id: str) -> ExecutionResponse:
    with verified_artifact(runner, artifact_id, max_bytes=MAX_RESULT_BYTES) as (stream, _):
        return ExecutionResponse.model_validate_json(stream.read(MAX_RESULT_BYTES + 1))
