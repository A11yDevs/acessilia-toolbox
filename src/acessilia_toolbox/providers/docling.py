"""docling-serve provider adapter.

Thin by design: transport plus shape mapping. Docling itself runs in its own
container, so the toolbox image carries no ML runtime.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, BinaryIO

import httpx

from acessilia_toolbox.core.errors import (
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.providers.docling_document import DoclingServeDocument
from acessilia_toolbox.providers.http_support import format_http_error

CONVERT_PATH = "/v1/convert/file"

# docling-serve reports versions under its own package names.
VERSION_KEYS = ("docling-serve", "docling_serve_version", "version")
# Components whose upgrade changes extraction output, so they belong in the
# cache key: a new Docling build must not reuse an older result.
COMPONENT_KEYS = ("docling-serve", "docling", "docling-core", "docling-ibm-models", "docling-parse")


class DoclingProvider:
    """Calls docling-serve over REST and returns a raw extraction."""

    supports_streaming_input = True

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def effective_options(
        self, parameters: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Merge docling-serve defaults, descriptor config and request parameters."""
        return _effective_options(self.descriptor, parameters)

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> ExtractionResult:
        started_at = datetime.now(UTC)
        started_clock = perf_counter()

        effective = self.effective_options(parameters)
        params = _convert_params(self.descriptor, parameters)

        with self._client() as client:
            document = self._convert(client, payload, filename, media_type, params)
            versions = self._server_versions(client)

        reported_version = _pick_version(versions, "")
        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document=DoclingServeDocument(document),
            backend="docling",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=reported_version or self.descriptor.version,
            version_verified=bool(reported_version),
            configuration={
                "extractor": "docling-serve",
                "base_url": self.base_url,
                "capability": capability_id,
                "component_versions": _components(versions),
                **dict(parameters or {}),
                **effective,
            },
        )

    def reported_versions(self) -> dict[str, str] | None:
        """Query docling-serve's live versions, returning None when unavailable."""
        with self._client(timeout=10.0) as client:
            reported = self._server_versions(client)
        picked = _pick_version(reported, "")
        if not picked:
            return None
        return {
            "provider": picked,
            **_components(reported),
        }

    def versions(self) -> dict[str, str]:
        reported = self.reported_versions()
        if reported is not None:
            return reported
        return {"provider": self.descriptor.version}

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=10.0) as client:
                response = client.get(self.descriptor.health_path)
                response.raise_for_status()
                return ProviderHealth(
                    provider=self.descriptor.id,
                    healthy=True,
                    version=_pick_version(
                        self._server_versions(client), self.descriptor.version
                    ),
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

    def _convert(
        self,
        client: httpx.Client,
        payload: bytes | BinaryIO,
        filename: str,
        media_type: str,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            response = client.post(
                CONVERT_PATH,
                files={"files": (filename, payload, media_type)},
                data={"to_formats": ["json"], **(params or {})},
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"docling-serve timed out after {self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 504:
                raise ProviderTimeoutError(
                    "docling-serve conversion exceeded its gateway deadline",
                    provider=self.descriptor.id,
                ) from exc
            if exc.response.status_code == 503:
                raise ProviderUnavailableError(
                    "docling-serve is temporarily unavailable",
                    provider=self.descriptor.id,
                ) from exc
            raise ProviderExecutionError(
                format_http_error(
                    "docling-serve",
                    exc.response,
                    action="rejected the document",
                ),
                provider=self.descriptor.id,
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                f"docling-serve is unreachable at {self.base_url}",
                provider=self.descriptor.id,
            ) from exc

        result = response.json()
        if not isinstance(result, dict):
            raise ProviderExecutionError(
                "docling-serve returned an unexpected payload",
                provider=self.descriptor.id,
            )

        # Newer builds wrap the document; older ones return it directly. An
        # empty wrapper is an error rather than a reason to fall back, which
        # would yield a silently empty document.
        if "document" in result:
            document = (result.get("document") or {}).get("json_content")
        else:
            document = result

        if not isinstance(document, dict) or not document:
            raise ProviderExecutionError(
                "docling-serve returned no document content",
                provider=self.descriptor.id,
            )
        return document

    def _server_versions(self, client: httpx.Client) -> dict[str, str]:
        try:
            response = client.get("/version")
            response.raise_for_status()
            data = response.json()
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items()}


def _pick_version(versions: dict[str, str], fallback: str) -> str:
    for key in VERSION_KEYS:
        if versions.get(key):
            return versions[key]
    return fallback


# Parameters forwarded to docling-serve /v1/convert/file. Values come from
# the request parameters, falling back to the provider descriptor config
# (providers-config.yaml). Only allow-listed keys reach the wire so callers
# cannot inject arbitrary pipeline options.
_FORWARDABLE_PARAMS = (
    "table_mode",              # TableFormer mode: "fast" | "accurate"
    "do_table_structure",      # enable table structure model
    "do_formula_enrichment",   # formula enrichment pass
    "images_scale",            # picture/table image resolution
    "pipeline",                # "standard" | "vlm" (Granite Vision backend)
    "vlm_engine",              # vlm pipeline engine, e.g. granitedocling
)


# docling-serve defaults relevant to structural extraction (#169): table
# structure stays enabled until table.recognize@2 (#170), while formula
# enrichment remains off so specialized math.recognize providers compete.
_DOCLING_DEFAULT_OPTIONS: dict[str, Any] = {
    "do_table_structure": True,
    "do_formula_enrichment": False,
}


def _effective_options(
    descriptor: ProviderDescriptor,
    parameters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge docling-serve defaults, descriptor config and request overrides."""
    config = descriptor.config or {}
    request_params = dict(parameters or {})
    merged: dict[str, Any] = dict(_DOCLING_DEFAULT_OPTIONS)
    for key in _FORWARDABLE_PARAMS:
        value = request_params.get(key, config.get(key))
        if value is not None:
            merged[key] = value
    return merged


def _convert_params(
    descriptor: ProviderDescriptor,
    parameters: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Merge descriptor config with request parameters into multipart data.

    Request parameters take precedence over provider descriptor config.
    Unknown keys are ignored; only allow-listed options are forwarded.
    """
    config = descriptor.config or {}
    request_params = dict(parameters or {})
    merged: dict[str, str] = {}
    for key in _FORWARDABLE_PARAMS:
        value = request_params.get(key, config.get(key))
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        merged[key] = str(value)
    return merged


def _components(versions: dict[str, str]) -> dict[str, str]:
    return {key: versions[key] for key in COMPONENT_KEYS if key in versions}
