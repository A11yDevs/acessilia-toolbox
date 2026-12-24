"""Admission of a request by its adapter, for everything the request keeps in memory.

An adapter whose requests need much more memory than their size may let only some of
them in at a time. Holding that inside ``validate_request`` and ``execute_validated``
is not enough: between the two the parsed body waits for the cache, and after them the
output waits for the store. The executor therefore enters the admission before it reads
the body and leaves it once the result is stored, on a cache hit, an error and a
cancellation too.

An adapter takes part by defining ``admission(capability_id, version, input_bytes,
check)``, a context manager. ``check`` raises once the operation is cancelled; an
adapter that waits calls it meanwhile. It is looked up on the class, so a double that
answers every attribute does not claim one.
"""

from __future__ import annotations

import os
from contextlib import AbstractContextManager, nullcontext
from functools import partial
from typing import BinaryIO, cast

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.dispatch import ProviderDispatch
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled


def admission(
    dispatch: ProviderDispatch,
    manifest: CapabilityManifest,
    payload: bytes | BinaryIO,
    operation: CancellableOperation | None,
) -> AbstractContextManager[None]:
    """The adapter's admission for this request, or one that always lets it in."""
    enter = getattr(type(dispatch.adapter), "admission", None)
    if not callable(enter):
        return nullcontext()
    return cast(
        AbstractContextManager[None],
        enter(
            dispatch.adapter,
            manifest.id,
            manifest.version,
            _size(payload),
            partial(ensure_not_cancelled, operation),
        ),
    )


def _size(payload: bytes | BinaryIO) -> int:
    if isinstance(payload, bytes):
        return len(payload)
    size = payload.seek(0, os.SEEK_END)
    payload.seek(0)
    return size


__all__ = ["admission"]
