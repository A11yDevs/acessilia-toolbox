"""Measure synthetic operation retention, waiters and upload hashing locally.

Run before/after a resource-policy change with the same Python and arguments.
tracemalloc measures Python allocations, not RSS, page cache or production load.
"""

from __future__ import annotations

import asyncio
import gc
import json
import platform
import sys
import tempfile
import threading
import time
import tracemalloc
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi import UploadFile

from acessilia_toolbox.api.blocking import run_blocking
from acessilia_toolbox.api.operation_identity import upload_identity
from acessilia_toolbox.api.schemas import ExecutionResponse
from acessilia_toolbox.core.errors import ProviderUnavailableError
from acessilia_toolbox.core.operations import OperationRegistry
from acessilia_toolbox.core.provenance import ExecutionProvenance

MIB = 1024 * 1024


def response(blocks: int) -> ExecutionResponse:
    stamp = datetime(2026, 11, 30, tzinfo=UTC)
    return ExecutionResponse(
        status="succeeded",
        capability="document.structure.extract@1",
        provider="synthetic",
        artifacts=[],
        document={"blocks": [{"id": str(i), "text": f"{i}: " + "x" * 256} for i in range(blocks)]},
        provenance=ExecutionProvenance(
            capability="document.structure.extract",
            capability_version=1,
            provider="synthetic",
            provider_version="1",
            parameters_hash="fixture",
            started_at=stamp,
            completed_at=stamp,
            duration_ms=0,
        ),
    )


def retention(kind: str, count: int) -> dict[str, Any]:
    gc.collect()
    tracemalloc.start()
    registry = OperationRegistry()
    sample_bytes = 0
    for index in range(count):
        operation, _ = registry.begin(
            str(index), task_id="bench", attempt_id=None, capability_id="demo.run"
        )
        if kind == "error-8MiB-frame":
            try:
                fail_with_frame()
            except ProviderUnavailableError as error:
                registry.finish(operation, "failed", error=error)
        else:
            result = response(2048 if kind == "structured-2048-blocks" else 0)
            sample_bytes = len(result.model_dump_json().encode())
            registry.finish(operation, "finished", result=result)
            del result
    del operation
    gc.collect()
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "entries_offered": count,
        "entries_retained": len(registry._operations),
        "sample_wire_bytes": sample_bytes,
        "retained_python_bytes": current,
        "peak_python_bytes": peak,
    }


def fail_with_frame() -> None:
    retained_local = bytearray(8 * MIB)
    assert len(retained_local) == 8 * MIB
    raise ProviderUnavailableError("synthetic failure")


async def waiters() -> dict[str, int]:
    gc.collect()
    tracemalloc.start()
    registry = OperationRegistry()
    operation, _ = registry.begin(
        "waiters", task_id="bench", attempt_id=None, capability_id="demo.run"
    )
    pending = [asyncio.create_task(registry.wait_for(operation)) for _ in range(256)]
    await asyncio.sleep(0)
    accepted = len(operation.waiters)
    registry.finish(operation, "finished", result={"ok": True})
    outcomes = await asyncio.gather(*pending, return_exceptions=True)
    refused = sum(isinstance(value, Exception) for value in outcomes)
    del pending, outcomes
    gc.collect()
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "attempts": 256,
        "waiters_accepted": accepted,
        "refused": refused,
        "retained_python_bytes": current,
        "peak_python_bytes": peak,
    }


async def uploads() -> dict[str, int]:
    registry = OperationRegistry()
    release = threading.Event()
    arrived = asyncio.Event()
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    active = 0
    peak_active = 0
    arrivals = 0
    streams: list[Any] = []

    def mark() -> None:
        nonlocal arrivals
        arrivals += 1
        if arrivals == 16:
            arrived.set()

    class GatedFile:
        def __init__(self) -> None:
            # All streams outlive their hash tasks and close together below.
            self.file = tempfile.TemporaryFile()  # noqa: SIM115
            for _ in range(4):
                self.file.write(b"x" * MIB)
            self.file.seek(0)
            self.first = True

        def seek(self, *args: Any) -> int:
            return self.file.seek(*args)

        def read(self, size: int) -> bytes:
            nonlocal active, peak_active
            chunk = self.file.read(size)
            if self.first:
                self.first = False
                with lock:
                    active += 1
                    peak_active = max(peak_active, active)
                loop.call_soon_threadsafe(mark)
                assert release.wait(30)
            return chunk

    async def hash_upload(stream: Any) -> bool:
        nonlocal active
        preparing = getattr(registry, "preparing", nullcontext)
        try:
            with preparing():
                await run_blocking(
                    upload_identity,
                    UploadFile(stream, filename="fixture.bin"),
                    max_bytes=4 * MIB,
                    default_filename="upload",
                )
            return True
        except ProviderUnavailableError:
            mark()
            return False
        finally:
            if not stream.first:
                with lock:
                    active -= 1

    for _ in range(16):
        streams.append(GatedFile())
    gc.collect()
    tracemalloc.start()
    tasks = [asyncio.create_task(hash_upload(stream)) for stream in streams]
    try:
        await asyncio.wait_for(arrived.wait(), 30)
    finally:
        release.set()
    accepted = sum(await asyncio.gather(*tasks))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    for stream in streams:
        stream.file.close()
    return {
        "attempts": 16,
        "upload_bytes_each": 4 * MIB,
        "accepted": accepted,
        "refused": 16 - accepted,
        "peak_hash_workers": peak_active,
        "peak_python_bytes": peak,
    }


async def serialization_latency(blocks: int, mode: str) -> dict[str, Any]:
    """Compare caller-loop work with the worker path, including GIL contention."""
    result = response(blocks)
    durations: list[float] = []
    delays: list[float] = []
    for _ in range(3):
        registry = OperationRegistry()
        operation, _ = registry.begin(
            "latency", task_id="bench", attempt_id=None, capability_id="demo.run"
        )
        if mode == "replay":
            registry.finish(operation, "finished", result=result)
        stopped = asyncio.Event()

        async def heartbeat(stopped: asyncio.Event) -> None:
            while not stopped.is_set():
                start = time.perf_counter()
                await asyncio.sleep(0.001)
                delays.append(max(0, time.perf_counter() - start - 0.001) * 1000)

        pending = asyncio.create_task(heartbeat(stopped))
        await asyncio.sleep(0)
        start = time.perf_counter()
        try:
            if mode == "worker":
                await run_blocking(registry.finish, operation, "finished", result=result)
            elif mode == "replay":
                _ = operation.result
            else:
                registry.finish(operation, "finished", result=result)
            durations.append((time.perf_counter() - start) * 1000)
            await asyncio.sleep(0.001)
        finally:
            stopped.set()
            await pending
    return {
        "blocks": blocks,
        "wire_bytes": len(result.model_dump_json().encode()),
        "mode": mode,
        "median_work_ms": median(durations),
        "max_loop_delay_ms": max(delays),
    }


async def main() -> None:
    result = {
        "python": platform.python_version(),
        "platform": platform.system(),
        "small_results": retention("small", 64),
        "structured_results": retention("structured-2048-blocks", 64),
        "frame_errors": retention("error-8MiB-frame", 4),
        "waiters": await waiters(),
        "uploads": await uploads(),
        "serialization_latency": [
            await serialization_latency(blocks, mode)
            for blocks in [2048, 16384]
            for mode in ["direct", "worker", "replay"]
        ],
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
