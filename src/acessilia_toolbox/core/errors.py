"""Normalized error taxonomy.

Providers fail in provider-specific ways. Consumers must not have to learn
each of them, so every failure is mapped onto a stable code here.
"""

from __future__ import annotations

from typing import Any


class ToolboxError(Exception):
    """Base class for every error the toolbox reports to consumers."""

    code = "internal_error"
    http_status = 500

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ConfigurationError(ToolboxError):
    """Raised when manifests or provider topology cannot be loaded."""

    code = "configuration_error"
    http_status = 500


class CapabilityNotFoundError(ToolboxError):
    code = "capability_not_found"
    http_status = 404


class ProviderNotFoundError(ToolboxError):
    code = "provider_not_found"
    http_status = 404


class ProviderNotBoundError(ToolboxError):
    """The provider exists but does not implement the requested capability."""

    code = "provider_not_bound"
    http_status = 409


class InvalidInputError(ToolboxError):
    code = "invalid_input"
    http_status = 400


class RenderRejectedError(InvalidInputError):
    """A healthy renderer processed the document and refused its content.

    Distinct from a malformed or oversized body, which no change of the content's
    formulas can fix. Reported as any other ``invalid_input``.
    """


class UploadTooLargeError(InvalidInputError):
    code = "upload_too_large"
    http_status = 413


class PayloadTooLargeError(InvalidInputError):
    """A capability's own input ceiling, distinct from the deployment upload cap.

    ``upload_too_large`` stays the global barrier that stops an oversized
    upload before any capability sees it; a capability that publishes a
    tighter, versioned limit of its own reports ``payload_too_large`` so a
    consumer can tell the two apart.
    """

    code = "payload_too_large"
    http_status = 413


class UnsupportedMediaTypeError(ToolboxError):
    code = "unsupported_media_type"
    http_status = 415


class ArtifactNotFoundError(ToolboxError):
    code = "artifact_not_found"
    http_status = 404


class AuthorizationError(ToolboxError):
    """The request lacks valid authentication credentials."""

    code = "authorization_failed"
    http_status = 401


class OperationNotFoundError(ToolboxError):
    """The operation id is unknown to this replica, or belongs to another task."""

    code = "operation_not_found"
    http_status = 404


class OperationCancelledError(ToolboxError):
    """Cancellation was observed before the operation committed a successful response."""

    code = "operation_cancelled"
    http_status = 409


class ProviderUnavailableError(ToolboxError):
    code = "provider_unavailable"
    http_status = 503


class ProviderTimeoutError(ToolboxError):
    code = "provider_timeout"
    http_status = 504


class ProviderExecutionError(ToolboxError):
    """The provider was reached and refused or failed the work."""

    code = "provider_execution_failed"
    http_status = 502


class ProviderOutputInvalidError(ToolboxError):
    """The normalized provider output violates its declared contract."""

    code = "provider_output_invalid"
    http_status = 502


class DatasetNotFoundError(ToolboxError):
    """The requested dataset does not exist."""

    code = "dataset_not_found"
    http_status = 404


class SplitNotFoundError(ToolboxError):
    """The requested split does not exist in the dataset."""

    code = "split_not_found"
    http_status = 404


class ItemNotFoundError(ToolboxError):
    """The requested item does not exist in the split."""

    code = "item_not_found"
    http_status = 404


class DatasetProviderError(ToolboxError):
    """The dataset provider failed to fulfil the request."""

    code = "dataset_provider_error"
    http_status = 502
