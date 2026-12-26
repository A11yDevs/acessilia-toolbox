"""veraPDF PDF/UA validation provider adapter.

Thin client of the out-of-process ``verapdf-validate`` sidecar, which owns the
pinned veraPDF release and reduces its report to the
``artifact/pdf-validation-report@1`` contract (``@2`` on request). A
non-compliant PDF is a successful result whose report lists the failed rules.

Two contract versions coexist (A11yDevs/acessilia-toolbox#124). ``@1`` is
unchanged: ``REPORT_KEYS``/``VERSION_KEYS`` keep the sidecar's extra
``supplement`` fields out of its document and cache key, so its schema and
result stay exactly as published. ``@2`` additionally reports the Acessilia
PDF/UA-1 supplement the sidecar runs next to the standard profile on ``ua1``:
a Matterhorn Protocol check the published PDF/UA-1 profile does not run
(``ListNumbering`` first). ``compliant`` stays the standard profile's own
verdict in both versions; the supplement is reported next to it, never merged
in. ``REPORT_KEYS_V2``/``VERSION_KEYS_V2`` add the sidecar's ``supplement``
field and its content hash, so a veraPDF-validate sidecar too old to report it
fails ``@2`` explicitly (``ProviderExecutionError``, "report lacks
['supplement']") instead of silently serving an incomplete contract; ``@1``
against the same old sidecar is unaffected.
"""

from __future__ import annotations

import logging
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
from acessilia_toolbox.providers.http_support import note_answer, note_if_never_connected

LOG = logging.getLogger(__name__)

VALIDATE_PATH = "/validate"
VERSION_PATH = "/version"

# Everything the sidecar reports that shapes the verdict; all of it enters the
# cache key, so a veraPDF upgrade never reuses a report made by older rules.
VERSION_KEYS = ("version", "verapdf")
# @2 additionally binds the cache key to the supplement profile's content
# hash, so editing it invalidates only @2 cache entries.
VERSION_KEYS_V2 = (*VERSION_KEYS, "supplement")

CAPABILITY_VERSIONS = (1, 2)
PROFILES = ("ua1", "ua2")
REPORT_KEYS = ("compliant", "profile", "profile_name", "statement", "summary", "failures")
# @2 additionally publishes the sidecar's supplement section.
REPORT_KEYS_V2 = (*REPORT_KEYS, "supplement")


class VeraPdfProvider:
    """Calls the verapdf-validate sidecar to check a PDF against PDF/UA."""

    supports_streaming_input = True
    version_policy = "verified"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def _client(self, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.descriptor.timeout_seconds,
        )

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
        params = dict(parameters or {})
        profile = params.get("profile", "ua1")
        if profile not in PROFILES:
            raise InvalidInputError(
                f"parameter 'profile' must be one of {list(PROFILES)}, got {profile!r}"
            )
        if capability_version not in CAPABILITY_VERSIONS:
            raise ProviderExecutionError(
                f"{capability_id}@{capability_version} is not implemented by the veraPDF "
                "provider",
                provider=self.descriptor.id,
            )
        report_keys = REPORT_KEYS_V2 if capability_version == 2 else REPORT_KEYS
        version_keys = VERSION_KEYS_V2 if capability_version == 2 else VERSION_KEYS

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        with self._client() as client:
            report = self._validate(client, payload, filename, profile, report_keys)
            toolchain = self._server_versions(client, version_keys)
        completed_at = datetime.now(UTC)
        duration_ms = int((perf_counter() - started_clock) * 1000)

        document = {key: report[key] for key in report_keys}
        document["validator"] = {"name": "veraPDF", **toolchain}
        reported_version = toolchain.get("version")
        return ExtractionResult(
            document=document,
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            version=reported_version or self.descriptor.version,
            version_verified=bool(reported_version),
            reported_components=dict(toolchain) if reported_version else {},
            configuration={"provider": self.descriptor.id, "profile": profile},
            cache_write_allowed=not _supplement_did_not_run(document),
        )

    def _validate(
        self,
        client: httpx.Client,
        payload: bytes | BinaryIO,
        filename: str,
        profile: str,
        report_keys: tuple[str, ...] = REPORT_KEYS,
    ) -> dict[str, Any]:
        try:
            response = client.post(
                VALIDATE_PATH,
                files={"file": (filename, payload, "application/pdf")},
                data={"profile": profile},
            )
            note_answer(response, unavailable_is_final=True)
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"PDF/UA validation timed out after {self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.RequestError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"veraPDF validator is not reachable at {self.base_url}: {exc}",
                provider=self.descriptor.id,
            ) from exc

        if response.status_code in (400, 413, 422):
            # The file itself could not be validated: a caller error, not an outage.
            raise InvalidInputError(
                f"veraPDF rejected the PDF: {_detail(response)}",
                provider=self.descriptor.id,
            )
        if response.status_code == 504:
            raise ProviderTimeoutError(
                f"PDF/UA validation timed out in the validator: {_detail(response)}",
                provider=self.descriptor.id,
            )
        if response.status_code == 503:
            raise ProviderUnavailableError(
                f"veraPDF validator is not ready: {_detail(response)}",
                provider=self.descriptor.id,
            )
        if response.status_code != 200:
            raise ProviderExecutionError(
                f"PDF/UA validation failed with status {response.status_code}: {_detail(response)}",
                provider=self.descriptor.id,
                status_code=response.status_code,
            )
        try:
            report = response.json()
        except ValueError as exc:
            raise ProviderExecutionError(
                "veraPDF validator returned a body that is not JSON",
                provider=self.descriptor.id,
            ) from exc
        if not isinstance(report, dict):
            report = {}
        missing = [key for key in report_keys if key not in report]
        if missing:
            raise ProviderExecutionError(
                f"veraPDF validator report lacks {missing}",
                provider=self.descriptor.id,
            )
        return dict(report)

    def reported_versions(
        self,
        *,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str] | None:
        version_keys = VERSION_KEYS_V2 if capability_version == 2 else VERSION_KEYS
        try:
            with self._client(timeout=5.0) as client:
                reported = self._server_versions(client, version_keys)
        except Exception:
            LOG.debug("verapdf-validate version probe failed", exc_info=True)
            return None
        version = reported.get("version")
        if not version:
            return None
        return {"provider": version, **reported}

    def versions(self) -> dict[str, str]:
        reported = self.reported_versions()
        return reported if reported is not None else {"provider": self.descriptor.version}

    def _server_versions(
        self, client: httpx.Client, version_keys: tuple[str, ...] = VERSION_KEYS
    ) -> dict[str, str]:
        """Version fields the sidecar reports, filtered to verdict identity."""
        response = client.get(VERSION_PATH)
        if response.status_code != 200:
            return {}
        data = response.json()
        if not isinstance(data, dict):
            return {}
        return {
            k: v.strip()
            for k, v in data.items()
            if k in version_keys and isinstance(v, str) and v.strip()
        }

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=10.0) as client:
                response = client.get(self.descriptor.health_path or "/health")
                response.raise_for_status()
                data = response.json()
            version = (data.get("version") if isinstance(data, dict) else None) or (
                self.descriptor.version
            )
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


def _supplement_did_not_run(document: Mapping[str, Any]) -> bool:
    """Whether the result reports an applicable supplement that did not run.

    Only version 2 carries ``supplement`` in its document, so version 1 never
    opts out of the cache and keeps its published behaviour unchanged. On
    ``ua2`` the supplement is not applicable, which is not a failure.
    """
    supplement = document.get("supplement")
    return (
        isinstance(supplement, Mapping)
        and supplement.get("applicable") is True
        and supplement.get("ran") is not True
    )


def _detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])[:2000]
    return response.text[:500]
