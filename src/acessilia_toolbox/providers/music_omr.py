"""Optical Music Recognition (OMR) adapters.

Two providers back the ``music.omr`` capability:

- ``homr``: pure-Python, runs the ``homr`` package in-process to convert
  sheet-music images into MusicXML/Mei.
- ``audiveris``: HTTP adapter for the ``audiveris-serve`` sidecar container
  that wraps the Java Audiveris CLI.

Both return a canonical dict matching ``artifact/music-score@1``.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import shutil
import stat
import sys
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter
from typing import Any, BinaryIO

import httpx

from acessilia_toolbox.core.errors import (
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.fingerprint import (
    canonical_json,
    fingerprint_bytes,
    fingerprint_stream,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.operations import note_never_started
from acessilia_toolbox.core.provider import (
    ProviderDescriptor,
    ProviderHealth,
    require_implemented_version,
)
from acessilia_toolbox.providers.http_support import (
    format_http_error,
    note_answer,
    note_if_never_connected,
)

# Adapter implementation identity, independent of the optional homr engine.
HOMR_ADAPTER_VERSION = "0.1.0"
HOMR_CHECKPOINT_SUFFIXES = frozenset({".onnx", ".pth", ".pt", ".safetensors"})
_HOMR_HASH_CACHE_LIMIT = 256
_HOMR_HASH_CACHE: OrderedDict[tuple[str, int, int, int, int, int], str] = OrderedDict()
_HOMR_HASH_LOCK = Lock()

SCORE_MEDIA_TYPES = ("application/vnd.recordare.musicxml+xml", "application/xml")


def _homr_engine_version() -> str:
    """Read the installed homr distribution version without importing it.

    Returns ``"unavailable"`` when the optional dependency is absent and
    ``"unknown"`` when a module is present without distribution metadata.
    """
    try:
        installed = importlib.metadata.version("homr").strip()
        if installed:
            return installed
    except importlib.metadata.PackageNotFoundError:
        pass
    loaded = sys.modules.get("homr")
    if loaded is not None:
        module_version = getattr(loaded, "__version__", None)
        if isinstance(module_version, str) and module_version.strip():
            return module_version.strip()
        return "unknown"
    try:
        spec = importlib.util.find_spec("homr")
    except (ImportError, ValueError):
        spec = None
    return "unknown" if spec is not None else "unavailable"


def _homr_checkpoint_roots() -> list[Path] | None:
    """Installed homr package directories that may hold package-local checkpoints.

    Only inspects roots owned by the installed ``homr`` package (never an
    unbound descriptor path that ``homr.main.run`` does not consume). Returns
    ``None`` when any declared package root is symlinked, missing, or
    inaccessible so callers fail conservatively to ``"unknown"`` instead of
    publishing a partial fingerprint (#224).
    """
    candidates: list[Path] = []
    try:
        spec = importlib.util.find_spec("homr")
    except (ImportError, ValueError, OSError):
        return None
    if spec is None:
        return []
    if spec.submodule_search_locations:
        candidates.extend(Path(loc) for loc in spec.submodule_search_locations)
    elif spec.origin:
        candidates.append(Path(spec.origin).parent)
    seen: set[Path] = set()
    existing: list[Path] = []
    for candidate in candidates:
        try:
            if candidate.is_symlink():
                return None
            resolved = candidate.resolve(strict=True)
            if not resolved.is_dir():
                return None
        except OSError:
            return None
        if resolved not in seen:
            seen.add(resolved)
            existing.append(resolved)
    return existing


def _stat_fingerprint_token(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _memoized_file_fingerprint(file_path: Path) -> str:
    """SHA-256 of ``file_path``, memoized by path, device/inode, size, mtime, and ctime.

    Re-stats before and after hashing so mid-read replacement never caches or
    publishes a torn digest.
    """
    stat_before = file_path.lstat()
    if stat.S_ISLNK(stat_before.st_mode) or not stat.S_ISREG(stat_before.st_mode):
        raise OSError(f"checkpoint path is not a regular file: {file_path}")
    resolved = str(file_path.resolve(strict=True))
    token_before = _stat_fingerprint_token(stat_before)
    key = (resolved, *token_before)
    with _HOMR_HASH_LOCK:
        cached = _HOMR_HASH_CACHE.get(key)
        if cached is not None:
            _HOMR_HASH_CACHE.move_to_end(key)
            return cached
    with file_path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != (stat_before.st_dev, stat_before.st_ino):
            raise OSError(f"checkpoint file replaced before read: {file_path}")
        digest = fingerprint_stream(handle)
    stat_after = file_path.lstat()
    if _stat_fingerprint_token(stat_after) != token_before:
        raise OSError(f"checkpoint file mutated during hashing: {file_path}")
    with _HOMR_HASH_LOCK:
        _HOMR_HASH_CACHE[key] = digest
        _HOMR_HASH_CACHE.move_to_end(key)
        while len(_HOMR_HASH_CACHE) > _HOMR_HASH_CACHE_LIMIT:
            _HOMR_HASH_CACHE.popitem(last=False)
    return digest


def _homr_model_identity(engine_version: str) -> str:
    """Fingerprint already-present local homr checkpoints without downloading.

    Directory scanning of installed ``homr`` package roots is a conservative
    local approximation (``homr`` exposes no static checkpoint manifest API
    without importing or running the model). Any root access error,
    ``os.walk`` enumeration error, symlinked subdirectory or weight file, or
    unreadable/mutated checkpoint aborts immediately and returns ``"unknown"``
    so a partial digest is never published as complete (#224).
    """
    entries: list[list[str]] = []
    roots = _homr_checkpoint_roots()
    if roots is None:
        return "unknown"

    def _abort_walk(exc: OSError) -> None:
        raise exc

    for root_index, root in enumerate(roots):
        matched: list[tuple[str, Path]] = []
        try:
            for dirpath, dirnames, filenames in os.walk(
                root, followlinks=False, onerror=_abort_walk
            ):
                dirnames.sort()
                for dirname in dirnames:
                    if (Path(dirpath) / dirname).is_symlink():
                        return "unknown"
                for filename in sorted(filenames):
                    file_path = Path(dirpath) / filename
                    if file_path.suffix.lower() not in HOMR_CHECKPOINT_SUFFIXES:
                        continue
                    if file_path.is_symlink():
                        # Do not follow symlinks or emit an incomplete digest.
                        return "unknown"
                    rel = file_path.relative_to(root).as_posix()
                    matched.append((rel, file_path))
        except OSError:
            return "unknown"
        for rel, file_path in matched:
            try:
                digest = _memoized_file_fingerprint(file_path)
            except OSError:
                return "unknown"
            prefix = f"{root_index}:" if len(roots) > 1 else ""
            entries.append([f"{prefix}{rel}", digest])
    if entries:
        return fingerprint_bytes(canonical_json(entries).encode("utf-8"))
    loaded = sys.modules.get("homr")
    if loaded is not None:
        for attr in ("MODEL_VERSION", "CHECKPOINT_VERSION"):
            value = getattr(loaded, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return "unavailable" if engine_version == "unavailable" else "unknown"


# ---------------------------------------------------------------------------
# homr (in-process)
# ---------------------------------------------------------------------------


class HomrProvider:
    """In-process OMR via the homr package (or its CLI if installed).

    The homr library is optional; without it the provider reports unhealthy
    and ``execute`` raises a clear error instead of failing obscurely.
    """

    implemented_version = HOMR_ADAPTER_VERSION
    version_policy = "fixed"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        require_implemented_version(descriptor, self.implemented_version)
        self.descriptor = descriptor

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        if capability_id != "music.omr":
            raise ValueError(f"Unsupported capability: {capability_id}")

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        params = dict(parameters or {})
        output_format = str(params.get("output_format", "musicxml")).lower()
        if output_format not in ("musicxml", "mei"):
            raise ProviderExecutionError(
                f"unsupported output_format: {output_format}",
                provider=self.descriptor.id,
            )

        try:
            import homr  # type: ignore[import,unused-ignore]  # noqa: F401
        except ImportError as exc:
            note_never_started(exc)
            raise ProviderUnavailableError(
                "homr is not installed; install the 'music' extra "
                "(pip install .[music])",
                provider=self.descriptor.id,
            ) from exc

        score = self._run_homr(payload, filename, output_format)
        engine_version = _homr_engine_version()
        model_identity = _homr_model_identity(engine_version)
        components = {
            "homr.engine": engine_version,
            "homr.model": model_identity,
        }
        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document=score,
            backend="homr",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=HOMR_ADAPTER_VERSION,
            reported_components=components,
            configuration={
                "capability": capability_id,
                "output_format": output_format,
                "component_versions": dict(components),
                **params,
            },
        )

    def _run_homr(self, payload: bytes, filename: str, output_format: str) -> dict[str, Any]:
        """Write the image to a temp dir and invoke the homr pipeline."""
        with TemporaryDirectory(prefix="toolbox-homr-") as tmp:
            workdir = Path(tmp)
            image_path = workdir / filename
            image_path.write_bytes(payload)

            try:
                from homr.main import run  # type: ignore[import,unused-ignore]
            except ImportError as exc:
                raise ProviderUnavailableError(
                    "homr package layout changed; cannot import homr.main.run",
                    provider=self.descriptor.id,
                ) from exc

            try:
                result_path = run(str(image_path))
            except Exception as exc:
                raise ProviderExecutionError(
                    f"homr failed: {type(exc).__name__}: {exc}",
                    provider=self.descriptor.id,
                ) from exc

            score_path = Path(str(result_path))
            if not score_path.is_file():
                # homr may return a directory of artifacts; pick the score.
                candidates = sorted(score_path.rglob(f"*.{output_format}"))
                if not candidates:
                    raise ProviderExecutionError(
                        f"homr produced no {output_format} output",
                        provider=self.descriptor.id,
                    )
                score_path = candidates[0]

            notation = score_path.read_text(encoding="utf-8", errors="replace")

        return {
            "notation": notation,
            "format": output_format,
            "media_type": SCORE_MEDIA_TYPES[0],
            "confidence": None,
            "source_filename": filename,
        }

    def versions(self) -> dict[str, str]:
        engine_version = _homr_engine_version()
        return {
            "provider": HOMR_ADAPTER_VERSION,
            "homr.engine": engine_version,
            "homr.model": _homr_model_identity(engine_version),
        }

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            import homr  # noqa: F401

            available = True
            detail = None
        except ImportError:
            available = False
            detail = "homr package not installed"
        return ProviderHealth(
            provider=self.descriptor.id,
            healthy=available,
            version=HOMR_ADAPTER_VERSION,
            detail=detail,
            checked_at=checked_at,
        )


# ---------------------------------------------------------------------------
# Audiveris (HTTP sidecar)
# ---------------------------------------------------------------------------

CONVERT_PATH = "/convert"


class AudiverisProvider:
    """Calls the audiveris-serve sidecar (POST /convert multipart)."""

    supports_streaming_input = True
    version_policy = "verified"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        if capability_id != "music.omr":
            raise ValueError(f"Unsupported capability: {capability_id}")

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        params = dict(parameters or {})
        data = {"output_format": str(params.get("output_format", "musicxml"))}

        try:
            with self._client() as client:
                response = client.post(
                    CONVERT_PATH,
                    files={"files": (filename, payload, media_type)},
                    data=data,
                )
                note_answer(response, unavailable_is_final=True)
                response.raise_for_status()
                body = response.json()
                version = self._server_version(client)
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"audiveris-serve timed out after "
                f"{self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderExecutionError(
                format_http_error("audiveris-serve", exc.response),
                provider=self.descriptor.id,
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"audiveris-serve unreachable at {self.base_url}",
                provider=self.descriptor.id,
            ) from exc

        if not isinstance(body, dict):
            raise ProviderExecutionError(
                "audiveris-serve returned an unexpected payload",
                provider=self.descriptor.id,
            )

        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document={
                "notation": body.get("notation", ""),
                "format": body.get("format", "musicxml"),
                "media_type": SCORE_MEDIA_TYPES[0],
                "confidence": body.get("confidence"),
                "source_filename": filename,
            },
            backend="audiveris",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=version or self.descriptor.version,
            version_verified=bool(version),
            configuration={"capability": capability_id, **params},
        )

    def reported_versions(self) -> dict[str, str] | None:
        with self._client(timeout=10.0) as client:
            version = self._server_version(client)
        return {"provider": version} if version else None

    def versions(self) -> dict[str, str]:
        reported = self.reported_versions()
        return reported if reported is not None else {"provider": self.descriptor.version}

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=10.0) as client:
                response = client.get(self.descriptor.health_path)
                response.raise_for_status()
                return ProviderHealth(
                    provider=self.descriptor.id,
                    healthy=True,
                    version=self._server_version(client)
                    or self.descriptor.version,
                    checked_at=checked_at,
                )
        except Exception as exc:
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=False,
                detail=f"{type(exc).__name__}: {exc}",
                checked_at=checked_at,
            )

    def _client(self, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.descriptor.timeout_seconds,
        )

    def _server_version(self, client: httpx.Client) -> str | None:
        try:
            response = client.get("/version")
            response.raise_for_status()
            data = response.json()
        except Exception:
            return None
        if isinstance(data, dict):
            version = data.get("version") or data.get("audiveris")
            return version.strip() if isinstance(version, str) and version.strip() else None
        return None


# ---------------------------------------------------------------------------
# Shared: MusicXML sanity helper used by tests and sidecars
# ---------------------------------------------------------------------------


def looks_like_music_document(notation: str, output_format: str) -> bool:
    """Cheap structural check that the OMR output parses as XML."""
    if not notation.strip():
        return False
    try:
        import xml.etree.ElementTree as ET

        ET.fromstring(notation)
    except ET.ParseError:
        return False
    return True


def audiveris_cli_available() -> bool:
    """True when the Audiveris CLI exists on PATH (for sidecar dev checks)."""
    return shutil.which("Audiveris") is not None


__all__ = [
    "AudiverisProvider",
    "HomrProvider",
    "audiveris_cli_available",
    "looks_like_music_document",
]
