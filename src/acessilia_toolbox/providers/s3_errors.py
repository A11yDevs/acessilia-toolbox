"""Runtime S3 failure classification; recovery remains with the store/consumer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    ProviderExecutionError,
    ProviderUnavailableError,
    ToolboxError,
)

FailureKind = Literal[
    "configuration",
    "invalid_request",
    "timeout",
    "throttling",
    "precondition",
    "conflict",
    "service_unavailable",
    "service_rejected",
    "communication",
    "internal",
]

MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
# Conditional publication: the classifier and PutObject recovery consume these
# same subsets, so a service code or generic HTTP status cannot be recognized in
# one place and ignored in the other. 412 reads the winner; 409 is retried.
PRECONDITION_CODES = frozenset({"412", "PreconditionFailed"})
CONFLICT_CODES = frozenset({"409", "ConditionalRequestConflict", "OperationAborted"})
CONDITIONAL_CODES = PRECONDITION_CODES | CONFLICT_CODES
CONFIGURATION_CODES = frozenset(
    {
        "401",
        "403",
        "AccessDenied",
        "AllAccessDisabled",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "AuthorizationHeaderMalformed",
        "AuthorizationQueryParametersError",
        "InvalidSecurity",
        "InvalidToken",
        "ExpiredToken",
        "TokenRefreshRequired",
        "NoSuchBucket",
        "InvalidBucketName",
        "IncorrectEndpoint",
        "PermanentRedirect",
        "RequestTimeTooSkewed",
        "AccountProblem",
        "InvalidPayer",
    }
)
TIMEOUT_CODES = frozenset({"408", "504", "RequestTimeout", "RequestTimeoutException"})
THROTTLING_CODES = frozenset(
    {
        "429",
        "SlowDown",
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
    }
)
SERVICE_CODES = frozenset({"500", "502", "503", "ServiceUnavailable", "InternalError"})
INVALID_REQUEST_CODES = frozenset(
    {
        "InvalidArgument",
        "InvalidRequest",
        "InvalidDigest",
        "BadDigest",
        "EntityTooLarge",
        "EntityTooSmall",
        "InvalidRange",
    }
)
DIAGNOSTIC_CODES = frozenset().union(
    MISSING_CODES,
    CONDITIONAL_CODES,
    CONFIGURATION_CODES,
    TIMEOUT_CODES,
    THROTTLING_CODES,
    SERVICE_CODES,
    INVALID_REQUEST_CODES,
)


def error_fields(exc: Exception) -> tuple[str | None, int | None]:
    """Read only supported scalar fields; malformed driver metadata is absent."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    metadata = response.get("ResponseMetadata") if isinstance(response, dict) else None
    raw_code = error.get("Code") if isinstance(error, dict) else None
    code = (
        raw_code
        if isinstance(raw_code, str)
        else (str(raw_code) if type(raw_code) is int and 100 <= raw_code <= 599 else None)
    )
    raw_status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    return code, status


def is_service_error(exc: Exception) -> bool:
    # The optional SDK is imported only on the S3 path. Response-shaped
    # attributes on a Python programming error are not proof of an S3 response.
    from botocore.exceptions import ClientError

    return isinstance(exc, ClientError)


@dataclass(frozen=True)
class S3Failure:
    kind: FailureKind
    error_type: type[ToolboxError]


def classify(exc: Exception, *, bucket_check: bool = False) -> S3Failure:
    """Classify a driver failure.

    ``bucket_check`` marks a bucket-level probe (readiness's ``HeadBucket``),
    not an object read/lookup. A generic/unrecognized 404 there means the
    bucket itself is missing or misconfigured, so it is a configuration
    failure; the same generic 404 on an object operation keeps its
    missing-object meaning, handled by the caller via ``MISSING_CODES``
    before ``classify`` is ever reached.
    """
    from botocore import exceptions as sdk

    if isinstance(exc, sdk.ClientError):
        code, status = error_fields(exc)
        # Known permanent service codes take precedence over a contradictory
        # generic status (for example AccessDenied with 409/412/503).
        if code in CONFIGURATION_CODES:
            return S3Failure("configuration", ConfigurationError)
        if code in INVALID_REQUEST_CODES:
            return S3Failure("invalid_request", ProviderExecutionError)
        if code in TIMEOUT_CODES:
            return S3Failure("timeout", ProviderUnavailableError)
        if code in THROTTLING_CODES:
            return S3Failure("throttling", ProviderUnavailableError)
        if code in PRECONDITION_CODES:
            return S3Failure("precondition", ProviderUnavailableError)
        if code in CONFLICT_CODES:
            return S3Failure("conflict", ProviderUnavailableError)
        if code in SERVICE_CODES:
            return S3Failure("service_unavailable", ProviderUnavailableError)
        if status in {401, 403}:
            return S3Failure("configuration", ConfigurationError)
        if status in {408, 504}:
            return S3Failure("timeout", ProviderUnavailableError)
        if status == 429:
            return S3Failure("throttling", ProviderUnavailableError)
        # An otherwise unknown code with a conditional status is only meaningful
        # for the operation that consumes it; PutObject applies the bounded
        # precondition/conflict recovery described in docs/s3-failure-policy.md.
        if status == 409:
            return S3Failure("conflict", ProviderUnavailableError)
        if status == 412:
            return S3Failure("precondition", ProviderUnavailableError)
        if status is not None and 500 <= status <= 599:
            return S3Failure("service_unavailable", ProviderUnavailableError)
        if bucket_check and (status == 404 or code in MISSING_CODES):
            return S3Failure("configuration", ConfigurationError)
        return S3Failure("service_rejected", ProviderExecutionError)
    if isinstance(
        exc,
        (
            sdk.NoCredentialsError,
            sdk.PartialCredentialsError,
            sdk.CredentialRetrievalError,
            sdk.SSOError,
            sdk.TokenRetrievalError,
            sdk.UnknownCredentialError,
            sdk.ProfileNotFound,
            sdk.ConfigNotFound,
            sdk.ConfigParseError,
            sdk.InvalidConfigError,
            sdk.NoRegionError,
            sdk.InvalidRegionError,
            sdk.ParamValidationError,
            sdk.ValidationError,
            sdk.UnknownEndpointError,
            sdk.UnknownSignatureVersionError,
            sdk.UnsupportedSignatureVersionError,
            sdk.InvalidDNSNameError,
            sdk.InvalidS3AddressingStyleError,
            sdk.SSLError,
        ),
    ):
        return S3Failure("configuration", ConfigurationError)
    if isinstance(exc, (sdk.ReadTimeoutError, sdk.ConnectTimeoutError, TimeoutError)):
        # Keep the established 503 storage-outage/inline-publication behavior.
        # This classification is not a promise of transience or permission to retry.
        return S3Failure("timeout", ProviderUnavailableError)
    if isinstance(
        exc,
        (
            sdk.EndpointConnectionError,
            sdk.ConnectionClosedError,
            sdk.ProxyConnectionError,
            sdk.ResponseStreamingError,
            sdk.IncompleteReadError,
            ConnectionError,
        ),
    ):
        return S3Failure("communication", ProviderUnavailableError)
    # Unknown SDK errors, generic OSError (including local copy destinations),
    # malformed responses and Python bugs must not become successful failover.
    # Bare HTTPClientError is the SDK's catch-all for unexpected exceptions during
    # the HTTP send; without a recognized cause it is not evidence of an outage,
    # so it stays internal instead of becoming an availability failure.
    return S3Failure("internal", ToolboxError)
