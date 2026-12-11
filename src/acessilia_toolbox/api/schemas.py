"""Wire schemas for the REST facade.

Versioned independently from provider APIs, and derived from capability
manifests so REST, MCP and PDDL keep describing the same contract.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from acessilia_toolbox.core.artifact import ArtifactRef
from acessilia_toolbox.core.capability import (
    CapabilityExecution,
    CapabilityIO,
    CapabilityManifest,
)
from acessilia_toolbox.core.provenance import ExecutionProvenance
from acessilia_toolbox.core.provider import ProviderHealth


class HealthResponse(BaseModel):
    status: str
    version: str
    git_commit: str = ""
    image_tag: str = ""


class ReadinessChecks(BaseModel):
    catalog: bool
    structure: bool
    storage: bool


class StorageReadinessDetails(BaseModel):
    """Write-policy diagnosis from the same cached evaluation as checks.storage."""

    write_backend: str | None = Field(
        default=None, description="Backend able to serve writes, or null when unavailable."
    )
    fallback_mode: Literal["disabled", "local", "shared"] | None = Field(
        default=None, description="Policy of the effective failover store; null for a single store."
    )
    unavailability_code: (
        Literal["not_configured", "write_unavailable", "probe_unsupported"] | None
    ) = Field(default=None, description="Stable write-unavailability code; null when writable.")


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {
            "status": "ready",
            "checks": {"catalog": True, "structure": True, "storage": True},
            "storage": {
                "write_backend": "s3", "fallback_mode": "disabled", "unavailability_code": None,
            },
        },
        {
            "status": "unavailable",
            "checks": {"catalog": True, "structure": True, "storage": False},
            "storage": {
                "write_backend": None,
                "fallback_mode": "disabled",
                "unavailability_code": "write_unavailable",
            },
        },
    ]})

    status: Literal["ready", "unavailable"]
    checks: ReadinessChecks
    storage: StorageReadinessDetails | None = Field(
        default=None,
        description="Optional cached write-policy diagnosis; does not assert read availability.",
    )


class UploadLimitResponse(BaseModel):
    detail: str


class CapabilitySummary(BaseModel):
    id: str
    version: int
    description: str
    input_schema: str
    output_schema: str
    #: The **input** media types, kept with its original meaning; the output
    #: media types are in ``output.media_types``.
    media_types: list[str]
    deterministic: bool
    cacheable: bool
    #: The manifest's binding blocks, typed with the manifest's own models so
    #: the OpenAPI document describes them. Serialized by alias (``schema``)
    #: with every default, they equal ``CapabilityManifest.binding_data``, the
    #: projection the static contract and the MCP resource publish
    #: (tests/unit/test_binding_data.py). The flat fields above stay for
    #: existing clients.
    input: CapabilityIO = Field(
        description="Input binding: schema reference, accepted media types, by_reference."
    )
    output: CapabilityIO = Field(
        description=(
            "Output binding: schema reference, media types and by_reference. For a "
            "by-reference output, media_types describe the referenced binary."
        )
    )
    execution: CapabilityExecution = Field(
        description=(
            "deterministic, idempotent (repeating the same operation has no effect "
            "beyond the first execution), cacheable, timeout_hint_seconds (a hint "
            "about the expected duration, not a timeout the client must use), and "
            "pre_cache_validation (the request body has a contract every provider of "
            "this version validates before the execution cache is read)."
        )
    )
    #: Providers registered in this deployment that implement the capability:
    #: what a client can execute. The executor resolves any registered provider
    #: that implements the capability, so this may include providers the
    #: manifest does not bind; it is not a subset of ``declared_providers``.
    providers: list[str]
    #: Providers the manifest binds, including opt-in ones not registered here.
    declared_providers: list[str]
    #: Whether this is the highest version of the capability: the one a request
    #: without a version executes.
    latest: bool = True

    @classmethod
    def of(
        cls,
        manifest: CapabilityManifest,
        registered: list[str] | None = None,
        *,
        latest: bool = True,
    ) -> CapabilitySummary:
        declared = [binding.id for binding in manifest.providers]
        return cls(
            id=manifest.id,
            version=manifest.version,
            latest=latest,
            description=manifest.description,
            input_schema=manifest.input.schema_ref,
            output_schema=manifest.output.schema_ref,
            media_types=manifest.input.media_types,
            deterministic=manifest.execution.deterministic,
            cacheable=manifest.execution.cacheable,
            input=manifest.input,
            output=manifest.output,
            execution=manifest.execution,
            providers=sorted(registered) if registered is not None else declared,
            declared_providers=declared,
        )


class CapabilityDetail(CapabilitySummary):
    requires: list[str]
    produces: list[str]
    timeout_hint_seconds: int

    @classmethod
    def of(
        cls,
        manifest: CapabilityManifest,
        registered: list[str] | None = None,
        *,
        latest: bool = True,
    ) -> CapabilityDetail:
        summary = CapabilitySummary.of(manifest, registered, latest=latest)
        return cls(
            **summary.model_dump(),
            requires=manifest.semantics.requires,
            produces=manifest.semantics.produces,
            timeout_hint_seconds=manifest.execution.timeout_hint_seconds,
        )


class ExecutionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    capability: str
    provider: str
    artifacts: list[ArtifactRef]
    document: Any
    provenance: ExecutionProvenance


class OperationCancelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    state: Literal["running", "cancel_requested", "cancelled", "finished", "failed"]
    cancel_requested: bool


class ErrorResponse(BaseModel):
    """Machine-readable error; never carries provider credentials."""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class OutputValidationPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    capability: str
    provider: str
    schema_ref: str = Field(alias="schema")
    source: Literal["fresh", "cache"]
    outcome: Literal["valid", "invalid", "exempt", "schema_error"]
    count: int = Field(ge=0)


class OutputValidationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["observe", "enforce"]
    metric: Literal["toolbox_output_validation_total"]
    points: list[OutputValidationPoint]


class OpenAiError(BaseModel):
    message: str
    type: str
    code: str | None = None


class OpenAiErrorResponse(BaseModel):
    """Error of the VLM chat gateway, in the shape OpenAI-compatible clients read."""

    error: OpenAiError


class VlmHealthResponse(BaseModel):
    """Health of the OpenAI-compatible VLM providers behind the chat gateway."""

    status: Literal["healthy", "unhealthy"]
    providers: list[ProviderHealth]
