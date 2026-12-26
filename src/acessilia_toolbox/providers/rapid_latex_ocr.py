"""rapid-latex-ocr math recognition adapter.

Uses a lightweight OCR service (e.g. RapidLaTeXOCR) to recognize mathematical
expressions from cropped formula images and return canonical LaTeX notation.

Two contract versions are served over the same ``/predict``, ``/health`` and
``/version`` API. ``math.recognize@1`` maps the reading onto
``artifact/latex@1`` exactly as published. ``math.recognize@2`` reports the
outcome, the ranked candidates, the separated equation number and the
provenance of ``artifact/math-recognition-result@2``, and it accepts only an
explicit sidecar statement of absence: this sidecar returns no such statement
today (``docker/math-ocr/server.py`` returns ``latex``, ``elapse`` and
``bbox``), so a formula-free crop reaches the Toolbox as empty LaTeX and is
refused with 502 rather than reported as a legitimate absence
(A11yDevs/acessilia-toolbox#118, A11yDevs/acessilia#1131 §3.3).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, BinaryIO, ClassVar

import httpx

from acessilia_toolbox.core.errors import (
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.operations.math_recognize import (
    CAPABILITY_ID,
    CAPABILITY_VERSION,
    DOCSTRUCT_VERSION,
    build_math_recognition_document,
    parse_math_recognize_v2_request,
)
from acessilia_toolbox.providers.http_support import (
    format_http_error,
    note_answer,
    note_if_never_connected,
)

PREDICT_PATH = "/predict"


class RapidLatexOcrProvider:
    """Calls a formula OCR service to extract LaTeX from formula images.

    Subclasses that reach a different service over the same ``/predict``,
    ``/health`` and ``/version`` API only override :attr:`backend`.
    """

    supports_streaming_input = True
    version_policy = "verified"
    #: What only the cache layer can assert truthfully about a stored result
    #: document, per ``(capability id, version)`` pair. ``math.recognize@2``
    #: publishes ``cache_hit`` and ``recognition_mode``; the provider writes
    #: them for the recognition it ran, and a cache hit is recorded by the
    #: layer that served the stored document (A11yDevs/acessilia#1131 §3.3).
    cache_hit_document_fields: ClassVar[Mapping[tuple[str, int], Mapping[str, Any]]] = {
        (CAPABILITY_ID, CAPABILITY_VERSION): {
            "provenance": {"cache_hit": True, "recognition_mode": "cache_only"},
        },
    }

    #: Identity reported in the extraction and in error messages.
    backend: ClassVar[str] = "rapid-latex-ocr"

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
        capability_version: int = 1,
    ) -> ExtractionResult:
        if capability_version == 2:
            return self._execute_v2(
                capability_id,
                payload,
                filename=filename,
                media_type=media_type,
                parameters=parameters,
            )
        if capability_version > 2:
            # Fail loudly rather than answer a newer contract with an older one.
            raise ProviderExecutionError(
                f"{capability_id}@{capability_version} is not implemented by "
                f"the {self.backend} provider",
                provider=self.descriptor.id,
            )
        return self._execute_v1(
            capability_id, payload, filename=filename, media_type=media_type,
            parameters=parameters,
        )

    def _execute_v1(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None,
    ) -> ExtractionResult:
        started_at = datetime.now(UTC)
        started_clock = perf_counter()

        with self._client() as client:
            raw = self._predict(client, payload, filename, media_type)
            versions = self._server_versions(client)

        completed_at = datetime.now(UTC)

        latex = raw.get("latex", "")
        raw_conf = raw.get("confidence")
        confidence = float(raw_conf) if raw_conf is not None else None
        bbox = raw.get("bbox")

        document_payload: dict[str, Any] = {
            "latex": latex,
        }
        if confidence is not None:
            document_payload["confidence"] = confidence
        if bbox is not None:
            document_payload["bbox"] = bbox

        reported_version = versions.get("version") or versions.get("rapid_latex_ocr") or ""
        server_version = reported_version or self.descriptor.version

        return ExtractionResult(
            document=document_payload,
            backend=self.backend,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=server_version,
            version_verified=bool(reported_version),
            reported_components=dict(versions) if reported_version else {},
            configuration={
                "extractor": self.backend,
                "base_url": self.base_url,
                "capability": capability_id,
                **dict(parameters or {}),
            },
        )

    def _execute_v2(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None,
    ) -> ExtractionResult:
        """One ``math.recognize@2`` recognition, mapped onto its result contract.

        The request contract is parsed before the call, so an invalid parameter
        set never reaches the service. The reading is mapped by
        ``operations.math_recognize``, which owns the outcome taxonomy: only an
        explicit sidecar statement of absence becomes ``legitimate_absence``.
        """
        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        request = parse_math_recognize_v2_request(
            media_type=media_type, parameters=parameters
        )

        with self._client() as client:
            raw = self._predict(client, payload, filename, media_type)
            versions = self._server_versions(client)

        reported_version = versions.get("version") or versions.get("rapid_latex_ocr") or ""
        server_version = reported_version or self.descriptor.version
        document_payload = build_math_recognition_document(
            raw, request, provider=self.backend, provider_version=server_version
        )

        return ExtractionResult(
            document=document_payload,
            backend=self.backend,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=server_version,
            version_verified=bool(reported_version),
            reported_components=(
                self._components(versions, capability_version=2) if reported_version else {}
            ),
            configuration={
                "extractor": self.backend,
                "base_url": self.base_url,
                "capability": capability_id,
                **dict(parameters or {}),
            },
        )

    def reported_versions(
        self,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str] | None:
        """The components the served contract version binds into its cache key.

        ``math.recognize@2`` also depends on the shared algorithm library, so
        its identity carries ``docstruct``; version 1 keeps exactly the
        components it published, so its cache entries are untouched.
        """
        with self._client(timeout=10.0) as client:
            reported = self._server_versions(client)
        server_version = reported.get("version") or reported.get("rapid_latex_ocr") or ""
        if not server_version:
            return None
        return {
            "provider": server_version,
            **self._components(reported, capability_version=capability_version),
        }

    def _components(
        self, versions: Mapping[str, str], *, capability_version: int
    ) -> dict[str, str]:
        """The reported components of a served version, as the cache binds them."""
        components = {str(key): value for key, value in versions.items()}
        if capability_version >= 2:
            components["docstruct"] = DOCSTRUCT_VERSION
        return components

    def versions(self) -> dict[str, str]:
        reported = self.reported_versions()
        return reported if reported is not None else {"provider": self.descriptor.version}

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=10.0) as client:
                response = client.get(self.descriptor.health_path)
                response.raise_for_status()
                is_json = response.headers.get("content-type", "").startswith("application/json")
                data = response.json() if is_json else {}
                version = (
                    data.get("version")
                    if isinstance(data, dict)
                    else None
                ) or self.descriptor.version
                return ProviderHealth(
                    provider=self.descriptor.id,
                    healthy=True,
                    version=version,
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

    def _predict(
        self, client: httpx.Client, payload: bytes | BinaryIO, filename: str, media_type: str
    ) -> dict[str, Any]:
        try:
            response = client.post(
                PREDICT_PATH,
                files={"file": (filename, payload, media_type)},
            )
            note_answer(response, unavailable_is_final=True)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"{self.backend} timed out after {self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderExecutionError(
                format_http_error(self.backend, exc.response),
                provider=self.descriptor.id,
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"{self.backend} unreachable at {self.base_url}",
                provider=self.descriptor.id,
            ) from exc

        result = response.json()
        if not isinstance(result, dict):
            raise ProviderExecutionError(
                f"{self.backend} returned unexpected payload",
                provider=self.descriptor.id,
            )
        return result

    def _server_versions(self, client: httpx.Client) -> dict[str, str]:
        try:
            response = client.get("/version")
            response.raise_for_status()
            data = response.json()
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(key): value.strip()
            for key, value in data.items()
            if isinstance(value, str) and value.strip()
        }
