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
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.providers.docling_code_lines import (
    CODE_LINES_VERSION,
    restore_code_lines,
)
from acessilia_toolbox.providers.docling_document import DoclingServeDocument
from acessilia_toolbox.providers.docling_symbol_fonts import (
    SYMBOL_FONTS_VERSION,
    name_symbol_characters,
)
from acessilia_toolbox.providers.http_support import (
    format_http_error,
    note_answer,
    note_if_never_connected,
)

CONVERT_PATH = "/v1/convert/file"

# docling-serve reports versions under its own package names.
VERSION_KEYS = ("docling-serve", "docling_serve_version", "version")
# Components whose upgrade changes extraction output, so they belong in the
# cache key: a new Docling build must not reuse an older result.
COMPONENT_KEYS = ("docling-serve", "docling", "docling-core", "docling-ibm-models", "docling-parse")


class DoclingProvider:
    """Calls docling-serve over REST and returns a raw extraction."""

    supports_streaming_input = True
    version_policy = "verified"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def effective_options(
        self, parameters: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Merge the adapter's defaults, descriptor config and request parameters.

        ``code_lines`` is the adapter's own step and is not sent to docling-serve.
        """
        return {
            **_effective_options(self.descriptor, parameters),
            "code_lines": CODE_LINES_VERSION,
            "symbol_fonts": SYMBOL_FONTS_VERSION,
        }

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

        cache_write_allowed = True
        if media_type == "application/pdf":
            # Both always run: the first one failing does not stop the other.
            cache_write_allowed = all(
                [restore_code_lines(document, payload), name_symbol_characters(document, payload)]
            )

        reported_version = _pick_version(versions, "")
        components = _components(versions)
        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document=DoclingServeDocument(document),
            backend="docling",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=round((perf_counter() - started_clock) * 1000),
            version=reported_version or self.descriptor.version,
            version_verified=bool(reported_version),
            reported_components=components if reported_version else {},
            configuration={
                "extractor": "docling-serve",
                "base_url": self.base_url,
                "capability": capability_id,
                "component_versions": components,
                **dict(parameters or {}),
                **effective,
            },
            cache_write_allowed=cache_write_allowed,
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
            note_answer(response)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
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
            note_if_never_connected(exc)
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
        versions: dict[str, str] = {}
        for key, value in data.items():
            key_str = str(key)
            if isinstance(value, str) and value.strip():
                versions[key_str] = value.strip()
            elif key_str in COMPONENT_KEYS:
                versions[key_str] = "unknown"
        return versions


def _pick_version(versions: dict[str, str], fallback: str) -> str:
    for key in VERSION_KEYS:
        val = versions.get(key)
        if val and val != "unknown":
            return val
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


_DOCLING_BOOL_PARAMS = frozenset({"do_table_structure", "do_formula_enrichment"})

# The options of a structural extraction (#169): table structure stays enabled
# until table.recognize@2 (#170), while formula enrichment remains off so
# specialized math.recognize providers compete. They are sent, not left to the
# sidecar: docling-serve has a configurable default pipeline, which could be
# "vlm", and the recorded options have to be the requested ones (#352).
_DOCLING_DEFAULT_OPTIONS: dict[str, Any] = {
    "do_table_structure": True,
    "do_formula_enrichment": False,
    "pipeline": "standard",
}

# Enrichments that recognize or describe content with a model. An extraction
# never asks for them, and neither a request nor a descriptor can (#352).
_DOCLING_DISABLED_ENRICHMENTS: dict[str, Any] = {
    "do_code_enrichment": False,
    "do_picture_classification": False,
    "do_picture_description": False,
    "do_chart_extraction": False,
}


def _resolve_explicit_options(
    descriptor: ProviderDescriptor,
    parameters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Canonical typed merge of allow-listed descriptor config and request params.

    Request parameters take precedence over descriptor config; explicit ``None``
    falls back to descriptor config (or default) rather than overriding with null.
    """
    config = descriptor.config or {}
    request_params = dict(parameters or {})
    explicit: dict[str, Any] = {}
    for key in _FORWARDABLE_PARAMS:
        value = request_params.get(key)
        if value is None:
            value = config.get(key)
        if value is None:
            continue
        if key in _DOCLING_BOOL_PARAMS and not isinstance(value, bool):
            raise InvalidInputError(f"parameter '{key}' must be a boolean")
        explicit[key] = value
    return explicit


def _effective_options(
    descriptor: ProviderDescriptor,
    parameters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Every option the extraction runs with: ours, then the descriptor's and the request's."""
    return {
        **_DOCLING_DEFAULT_OPTIONS,
        **_resolve_explicit_options(descriptor, parameters),
        **_DOCLING_DISABLED_ENRICHMENTS,
    }


def _convert_params(
    descriptor: ProviderDescriptor,
    parameters: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Serialize the effective options into docling-serve multipart fields."""
    merged: dict[str, str] = {}
    for key, value in _effective_options(descriptor, parameters).items():
        if isinstance(value, bool):
            merged[key] = "true" if value else "false"
        else:
            merged[key] = str(value)
    return merged


def _components(versions: dict[str, str]) -> dict[str, str]:
    return {key: versions[key] for key in COMPONENT_KEYS if key in versions}
