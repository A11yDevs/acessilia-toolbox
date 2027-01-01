"""HTTP adapter for MinerU 4's self-hosted V1 parsing API.

The Compose sidecar runs ``mineru-kit api-server --tier basic`` (ONNX on CPU,
Torch on GPU). On MinerU 4, ``/v1/file_parse`` is tier-driven rather than
accepting legacy 2.1 boolean switches: the ``basic`` tier runs small-model
layout detection, OCR, table HTML extraction, and equation recognition (LaTeX).

To keep ``document.structure.extract`` structural so specialized
``math.recognize`` providers compete on formulas (#169), ``MineruProvider``
defaults ``formula_enable`` to ``False`` as a normalization retention policy:
MinerU 4's basic tier still executes formula recognition on the server, and the
adapter omits recognized LaTeX from block-level ``formula`` elements while
preserving their detected region geometry and reading order. Inline
``equation_inline`` spans embedded inside prose paragraphs remain in text and
are marked for canonical inline-math parsing only for structural extraction,
because they lack standalone crop geometry for ``math.recognize``. OCR and
layout outputs keep those spans plain. Pass
``formula_enable=True`` in descriptor config or request parameters to retain
block-level LaTeX. Sibling layout and OCR adapters (``MineruLayoutProvider``,
``MineruOcrProvider``) keep ``default_formula_enable = True`` to preserve their
own contracts. Table structure (``table_enable=True``) remains on until
``table.recognize@2`` (#170); requesting ``table_enable=False`` is explicitly
rejected.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from time import perf_counter, sleep
from typing import Any, BinaryIO, ClassVar
from urllib.parse import quote

import httpx

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.operations import note_work_lost, note_work_started
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.providers.http_support import (
    format_http_error,
    note_answer,
    note_if_never_connected,
)
from acessilia_toolbox.providers.mineru_document import (
    INLINE_MATH_NORMALIZATION_VERSION,
    MineruDocument,
)

#: mineru-api parses in a background task that outlives the request, and gives these only
#: when the task is over (``409`` when it failed). Any other answer to a poll, and a server
#: error to the submission, may come while the task runs.
FINAL_STATUSES = frozenset({200, 409})
PARSE_PATH = "/v1/file_parse"
HEALTH_PATH = "/v1/health"


def _bool_option(value: Any, *, name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise InvalidInputError(f"parameter '{name}' must be a boolean")


def _int_option(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInputError(f"parameter '{name}' must be an integer")
    return value


class MineruProvider:
    """Call MinerU's isolated API; normalize its MiddleJson into the shared contract."""

    supports_streaming_input = True
    version_policy: ClassVar[str] = "verified"
    default_formula_enable: ClassVar[bool] = False

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")
        self.config: dict[str, Any] = dict(descriptor.config)

    def effective_options(
        self, parameters: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Merge descriptor config and request parameters into effective options."""
        options = {**self.config, **dict(parameters or {})}
        table_enable = _bool_option(
            options.get("table_enable"), name="table_enable", default=True
        )
        if not table_enable:
            raise InvalidInputError(
                "MinerU 4 basic tier does not support disabling table_enable (tracked in #170)"
            )
        effective: dict[str, Any] = {
            "tier": str(options.get("tier", "basic")),
            "ocr_mode": str(options.get("ocr_mode", "auto")),
            "formula_enable": _bool_option(
                options.get("formula_enable"),
                name="formula_enable",
                default=self.default_formula_enable,
            ),
            "table_enable": True,
        }
        if "page_range" in options and options["page_range"] is not None:
            effective["page_range"] = str(options["page_range"])
        elif "start_page_id" in options or "end_page_id" in options:
            start = _int_option(
                options.get("start_page_id"), name="start_page_id", default=0
            ) + 1
            end = _int_option(
                options.get("end_page_id"), name="end_page_id", default=99999
            ) + 1
            effective["page_range"] = f"{start}-{end}" if end < 99999 else f"{start}-r1"
        if not self.default_formula_enable:
            # Local structure shaping participates in both the extraction cache
            # key and the recorded effective configuration.
            effective["inline_math_normalization"] = INLINE_MATH_NORMALIZATION_VERSION
        return effective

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
        clock = perf_counter()
        effective = self.effective_options(parameters)
        with self._client() as client:
            document = self._parse(client, payload, filename, media_type, effective)
            metadata = document.get("metadata")
            producer = metadata.get("producer") if isinstance(metadata, Mapping) else None
            raw_version = producer.get("version") if isinstance(producer, Mapping) else None
            reported_version = (
                raw_version.strip()
                if isinstance(raw_version, str) and raw_version.strip()
                else ""
            )
            version = reported_version or self.descriptor.version

        return ExtractionResult(
            document=MineruDocument(
                document,
                include_formula_latex=bool(effective["formula_enable"]),
                include_inline_math=capability_id == "document.structure.extract",
            ),
            backend="mineru",
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_ms=round((perf_counter() - clock) * 1000),
            version=str(version),
            version_verified=bool(reported_version),
            reported_components={},
            configuration={
                "extractor": "mineru-v1",
                "base_url": self.base_url,
                "capability": capability_id,
                "component_versions": (
                    {"mineru": reported_version} if reported_version else {}
                ),
                **dict(parameters or {}),
                **effective,
            },
        )

    def reported_versions(self) -> dict[str, str] | None:
        """Query MinerU's live version, returning None when the probe fails."""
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
                response = client.get(HEALTH_PATH)
                response.raise_for_status()
                version = self._server_version(client, response=response)
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=True,
                version=version or self.descriptor.version,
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

    def _parse(
        self,
        client: httpx.Client,
        payload: bytes | BinaryIO,
        filename: str,
        media_type: str,
        effective: Mapping[str, Any],
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "tier": str(effective["tier"]),
            "ocr_mode": str(effective["ocr_mode"]),
            "output_formats": "middle_json",
            "response_format": "json",
            "wait_timeout": min(3600, max(1, int(self.descriptor.timeout_seconds))),
        }
        if "page_range" in effective:
            query["page_range"] = str(effective["page_range"])

        try:
            response = client.post(
                PARSE_PATH,
                params=query,
                files={"files": (filename, payload, media_type)},
            )
            # MinerU may parse in the background: a refused poll says nothing about it.
            note_work_started()
            accepted = response.status_code == 202
            deadline = perf_counter() + self.descriptor.timeout_seconds
            while response.status_code == 202:
                task_id = response.json().get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise ProviderExecutionError(
                        "MinerU returned 202 without a task ID",
                        provider=self.descriptor.id,
                    )
                if perf_counter() >= deadline:
                    raise ProviderTimeoutError(
                        "MinerU parse job exceeded the timeout",
                        provider=self.descriptor.id,
                    )
                sleep(min(1, max(0, deadline - perf_counter())))
                response = client.get(
                    f"/v1/tasks/{quote(task_id, safe='')}/result",
                    params={"response_format": "json"},
                )
            if response.status_code in FINAL_STATUSES or (
                not accepted and response.status_code < 500
            ):
                note_answer(response)
            else:
                note_work_lost()
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"MinerU timed out after {self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise ProviderExecutionError(
                format_http_error(
                    "mineru-api",
                    exc.response,
                    action="rejected the document",
                ),
                provider=self.descriptor.id,
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"MinerU is unreachable at {self.base_url}",
                provider=self.descriptor.id,
            ) from exc

        try:
            result = response.json()
        except ValueError as exc:
            raise ProviderExecutionError(
                "MinerU returned invalid JSON", provider=self.descriptor.id
            ) from exc
        files = result.get("files") if isinstance(result, dict) else None
        if (
            not isinstance(result, dict)
            or result.get("status") != "completed"
            or not isinstance(files, list)
            or len(files) != 1
        ):
            raise ProviderExecutionError(
                "MinerU returned an incomplete or malformed parsing result",
                provider=self.descriptor.id,
            )
        file_result = files[0]
        if not isinstance(file_result, dict) or file_result.get("status") != "completed":
            raise ProviderExecutionError(
                "MinerU failed to parse the document",
                provider=self.descriptor.id,
            )
        artifacts = file_result.get("content") or {}
        middle_json = artifacts.get("middle_json") if isinstance(artifacts, dict) else None

        if middle_json is None:
            output = file_result.get("output_files") or {}
            artifact = output.get("middle_json") or {}
            file_id = artifact.get("file_id") if isinstance(artifact, dict) else None
            if not isinstance(file_id, str) or not file_id:
                raise ProviderExecutionError(
                    "MinerU did not return a middle_json artifact",
                    provider=self.descriptor.id,
                )
            try:
                download = client.get(
                    f"/v1/files/{quote(file_id, safe='')}/content",
                    follow_redirects=True,
                )
                download.raise_for_status()
                middle_json = download.json()
            except httpx.HTTPError as exc:
                raise ProviderExecutionError(
                    "MinerU middle_json artifact could not be downloaded",
                    provider=self.descriptor.id,
                ) from exc

        if isinstance(middle_json, str):
            try:
                middle_json = json.loads(middle_json)
            except json.JSONDecodeError as exc:
                raise ProviderExecutionError(
                    "MinerU returned invalid middle_json",
                    provider=self.descriptor.id,
                ) from exc
        if (
            not isinstance(middle_json, dict)
            or middle_json.get("schema") != "docvortex.middle"
            or not isinstance(middle_json.get("pages"), list)
        ):
            raise ProviderExecutionError(
                "MinerU returned an unsupported middle_json schema",
                provider=self.descriptor.id,
            )
        return middle_json

    def _server_version(
        self, client: httpx.Client, *, response: httpx.Response | None = None
    ) -> str:
        try:
            response = response or client.get(HEALTH_PATH)
            response.raise_for_status()
            info = response.json()
            raw = info.get("version") if isinstance(info, dict) else None
            return raw.strip() if isinstance(raw, str) and raw.strip() else ""
        except (httpx.HTTPError, ValueError):
            return ""


__all__ = ["MineruProvider"]
