"""Policies, startup guards, errors, and fingerprints for the durable operation store.

Implements the Toolbox #255 single-host pilot policy pinned to the ratified
candidate ADR package (A11yDevs/acessilia@c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298):

- Upstream SQLite >= 3.51.3 startup guard inspecting the effective loaded library
  via explicit rejection (never ``assert``), blocking open/readiness/acquisition.
- Explicit retention policy separating (a) result payloads, (b) deduplication /
  outcome markers, (c) live input/output artifacts, and (d) operational states.
- Window-bounded deduplication without UUIDv7 or retention watermarks in 0.3.0.
- Conservative DO-03 physical termination evidence validation: lease or deadline
  expiration never confirms physical termination without explicit evidence.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from acessilia_toolbox.core.artifact import shards
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    ToolboxError,
)
from acessilia_toolbox.core.fingerprint import canonical_json, fingerprint_bytes

#: Upstream SQLite minimum carrying the WAL-reset corruption fix (2026-03-13).
MINIMUM_SQLITE_VERSION: tuple[int, int, int] = (3, 51, 3)
MINIMUM_SQLITE_VERSION_STR: str = "3.51.3"

#: Ratified candidate ADR reference SHA shared across Toolbox #255 and Core #639.
RATIFIED_CONTRACT_REF: str = "c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298"

#: Identifier formats aligned with ADR-0019 and candidate operation schemas.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_AUTHORITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SQLITE_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

DurableOperationState = Literal[
    "queued",
    "running",
    "reconciling",
    "finished",
    "failed",
    "cancelled",
]
TerminalOperationState = Literal["finished", "failed", "cancelled"]
ResultAvailability = Literal[
    "pending",
    "available",
    "withheld_cancelled",
    "none_failed",
    "expired",
]
PhysicalExecutionStatus = Literal["idle", "active", "possibly_active", "drained"]
AttemptPhysicalState = Literal["ACTIVE", "POSSIBLY_ACTIVE", "CONFIRMED_STOPPED", "COMPLETED"]
PhysicalTerminationEvidenceKind = Literal[
    "worker_exit_confirmed",
    "provider_termination_confirmed",
    "provider_not_entered",
    "worker_returned_after_fence",
    "operator_reconciled",
]
SqliteSynchronousMode = Literal["FULL", "EXTRA", "NORMAL"]
SqliteTempStoreMode = Literal["MEMORY", "DEFAULT", "FILE"]
WalCheckpointMode = Literal["PASSIVE", "FULL", "RESTART", "TRUNCATE"]

NON_TERMINAL_STATES: frozenset[str] = frozenset({"queued", "running", "reconciling"})
TERMINAL_STATES: frozenset[str] = frozenset({"finished", "failed", "cancelled"})
VALID_SYNCHRONOUS_MODES: frozenset[str] = frozenset({"FULL", "EXTRA", "NORMAL"})
VALID_TEMP_STORE_MODES: frozenset[str] = frozenset({"MEMORY", "DEFAULT", "FILE"})
VALID_CHECKPOINT_MODES: frozenset[str] = frozenset({"PASSIVE", "FULL", "RESTART", "TRUNCATE"})
VALID_TERMINATION_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {
        "worker_exit_confirmed",
        "provider_termination_confirmed",
        "provider_not_entered",
        "worker_returned_after_fence",
        "operator_reconciled",
    }
)

#: Core journal resume retention (``EXPIRY_SECONDS`` = 7 days) that the Toolbox
#: result retention must cover. ADR-0044 and Core #639/#640 define the journal
#: expiry; a Toolbox deployment must never retain results for less than the Core
#: can still resume, otherwise a resumed Core operation would find no result.
CORE_JOURNAL_RESUME_RETENTION_S: float = 604_800.0

#: Environment variables read by ``DurableStoreConfig.from_env`` (all declared in ``.env.example``).
DURABLE_STORE_ENV_DEFAULTS: dict[str, str] = {
    "TOOLBOX_DURABLE_OPERATIONS_DB": "",
    "TOOLBOX_DURABLE_AUTHORITY_ID": "",
    "TOOLBOX_DURABLE_SYNCHRONOUS": "FULL",
    "TOOLBOX_DURABLE_BUSY_TIMEOUT_MS": "5000",
    "TOOLBOX_DURABLE_JOURNAL_SIZE_LIMIT_BYTES": str(64 * 1024 * 1024),
    "TOOLBOX_DURABLE_MAX_PENDING_OPERATIONS": "1000",
    "TOOLBOX_DURABLE_RESULT_TTL_SECONDS": str(int(CORE_JOURNAL_RESUME_RETENTION_S)),
    "TOOLBOX_DURABLE_MARKER_TTL_SECONDS": "604800",
    "TOOLBOX_DURABLE_ARTIFACT_GRACE_SECONDS": "300",
    "TOOLBOX_DURABLE_MIN_FREE_DISK_BYTES": str(64 * 1024 * 1024),
}


# ---------------------------------------------------------------------------
# Domain errors aligned with candidate operational error taxonomy
# ---------------------------------------------------------------------------


class SqliteVersionUnsupportedError(ConfigurationError):
    """Raised explicitly when the effective loaded SQLite library is below 3.51.3."""


class AuthorityMismatchError(ToolboxError):
    """Target operational authority does not match the caller's or store's bound authority."""

    code = "authority_mismatch"
    http_status = 409


class OperationConflictError(ToolboxError):
    """Same (authority_id, operation_id) and task_id submitted with a different command."""

    code = "operation_conflict"
    http_status = 409


class OperationNotReadyError(ToolboxError):
    """Result requested while the durable operation is still non-terminal."""

    code = "operation_not_ready"
    http_status = 409


class OperationWaitTimeoutError(ToolboxError):
    """Synchronous waiting elapsed while the admitted operation remains non-terminal."""

    code = "operation_wait_timeout"
    http_status = 504


class OperationResultExpiredError(ToolboxError):
    """Terminal result payload expired while the outcome marker is still retained."""

    code = "operation_result_expired"
    http_status = 410


class OperationOutcomeUncertainError(ToolboxError):
    """Terminal uncertainty when execution effects could not be safely resolved."""

    code = "operation_outcome_uncertain"
    http_status = 409


class OperationInterruptedBeforeExecutionError(ToolboxError):
    """Terminal interruption proven to precede the provider execution call."""

    code = "operation_interrupted_before_execution"
    http_status = 409


class OperationAuthorityUnavailableError(ToolboxError):
    """Durable operational store is unavailable, full, read-only, or refusing pre-admission."""

    code = "operation_authority_unavailable"
    http_status = 503


class StaleOwnershipError(ToolboxError):
    """Fencing rejection for a superseded worker ownership generation or non-running state."""

    code = "operation_conflict"
    http_status = 409


# ---------------------------------------------------------------------------
# Startup guard: effective SQLite >= 3.51.3 (explicit rejection, never assert)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SqliteRuntimeInfo:
    """Observed effective SQLite library version loaded by Python's ``sqlite3`` module."""

    version: str
    version_info: tuple[int, int, int]
    engine_version: str
    meets_minimum: bool
    minimum_version: str = MINIMUM_SQLITE_VERSION_STR
    #: ``SELECT sqlite_source_id()`` on the same ephemeral connection: the exact
    #: upstream commit/timestamp the loaded library was built from. A vendor backport
    #: can report a spoofed ``engine_version`` string but cannot reproduce the
    #: upstream source_id of a genuine >= 3.51.3 release, so this is the provenance
    #: signal operators cross-check against sqlite.org's published release info.
    source_id: str = ""


def _parse_sqlite_version(version_str: str) -> tuple[int, int, int]:
    match = _SQLITE_VERSION_RE.match(version_str.strip())
    if match is None:
        raise SqliteVersionUnsupportedError(
            f"unable to parse effective SQLite version {version_str!r}",
            effective_sqlite_version=version_str,
            minimum_sqlite_version=MINIMUM_SQLITE_VERSION_STR,
        )
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def inspect_effective_sqlite_version() -> SqliteRuntimeInfo:
    """Query the effective loaded libsqlite3 without opening any filesystem database.

    Checks ``sqlite3.sqlite_version_info`` (C module initialization from
    ``sqlite3_libversion()``), ``SELECT sqlite_version()``, and
    ``SELECT sqlite_source_id()`` on the same ephemeral in-memory connection to
    verify the live SQLite engine runtime and its upstream provenance.
    """
    module_version = str(sqlite3.sqlite_version)
    module_info = tuple(int(part) for part in sqlite3.sqlite_version_info[:3])
    if len(module_info) != 3:
        raise SqliteVersionUnsupportedError(
            f"unexpected sqlite3.sqlite_version_info={sqlite3.sqlite_version_info!r}",
            effective_sqlite_version=module_version,
            minimum_sqlite_version=MINIMUM_SQLITE_VERSION_STR,
        )
    conn = sqlite3.connect(":memory:")
    try:
        row = conn.execute("SELECT sqlite_version();").fetchone()
        source_id_row = conn.execute("SELECT sqlite_source_id();").fetchone()
    finally:
        conn.close()
    if row is None or not isinstance(row[0], str):
        raise SqliteVersionUnsupportedError(
            "failed to query effective SQLite version via SELECT sqlite_version()",
            effective_sqlite_version=module_version,
            minimum_sqlite_version=MINIMUM_SQLITE_VERSION_STR,
        )
    engine_version = row[0]
    engine_info = _parse_sqlite_version(engine_version)
    source_id = (
        source_id_row[0]
        if source_id_row is not None and isinstance(source_id_row[0], str)
        else ""
    )
    # Use the conservative minimum of both observations so a partial spoof cannot pass.
    effective_info = min((module_info[0], module_info[1], module_info[2]), engine_info)
    meets_minimum = effective_info >= MINIMUM_SQLITE_VERSION
    return SqliteRuntimeInfo(
        version=module_version,
        version_info=effective_info,
        engine_version=engine_version,
        meets_minimum=meets_minimum,
        source_id=source_id,
    )


def require_supported_sqlite_version() -> SqliteRuntimeInfo:
    """Enforce upstream SQLite >= 3.51.3 before opening, acquiring, or reporting ready.

    Uses an explicit conditional raise (never ``assert``) so ``python -O`` cannot
    disable the guard. Vendor backports on older upstream versions are not accepted
    automatically.
    """
    info = inspect_effective_sqlite_version()
    if not info.meets_minimum:
        raise SqliteVersionUnsupportedError(
            "durable SQLite WAL operational store requires upstream SQLite "
            f">= {MINIMUM_SQLITE_VERSION_STR} (WAL-reset corruption fix), "
            f"but effective loaded library is {info.engine_version} "
            f"(module={info.version}, source_id={info.source_id!r}); "
            "vendor backports are not implicitly accepted",
            effective_sqlite_version=info.engine_version,
            module_sqlite_version=info.version,
            effective_sqlite_source_id=info.source_id,
            minimum_sqlite_version=MINIMUM_SQLITE_VERSION_STR,
        )
    return info


# ---------------------------------------------------------------------------
# Diagnostic build/OS fingerprint (non-authoritative; never used for admission)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiagnosticBuildFingerprint:
    """Observability-only process/build/OS signature.

    This is explicitly NOT part of the operational authority: two processes
    can share every one of these fields (same container image, same host
    kernel) while binding genuinely independent authority identities (see
    ``store_metadata.authority_id``), and two processes can serve the SAME
    authority after a rolling upgrade while reporting different fields here.
    Never compare this value for admission fail-closed/mismatch decisions;
    it exists only to help a human correlate replicas/incidents.
    """

    git_commit: str
    image_tag: str
    toolbox_version: str
    python_version: str
    platform: str
    effective_sqlite_version: str

    def as_dict(self) -> dict[str, str]:
        return {
            "git_commit": self.git_commit,
            "image_tag": self.image_tag,
            "toolbox_version": self.toolbox_version,
            "python_version": self.python_version,
            "platform": self.platform,
            "effective_sqlite_version": self.effective_sqlite_version,
        }


def diagnostic_build_fingerprint() -> DiagnosticBuildFingerprint:
    """Collect the non-authoritative diagnostic build/OS signature.

    Safe to call even when the effective SQLite library is below the
    supported minimum (unlike :func:`require_supported_sqlite_version`, this
    never raises): a diagnostic should remain available precisely when the
    startup guard is refusing to serve durable operations.
    """
    import platform
    import sys

    from acessilia_toolbox import __version__

    try:
        sqlite_version = inspect_effective_sqlite_version().engine_version
    except SqliteVersionUnsupportedError as exc:
        sqlite_version = str(exc.details.get("effective_sqlite_version", "unknown"))
    return DiagnosticBuildFingerprint(
        git_commit=os.getenv("GIT_COMMIT", ""),
        image_tag=os.getenv("IMAGE_TAG", ""),
        toolbox_version=__version__,
        python_version=sys.version.split()[0],
        platform=platform.platform(),
        effective_sqlite_version=sqlite_version,
    )


# ---------------------------------------------------------------------------
# Explicit retention policy and store configuration (Decisions 4 & 10)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetentionPolicy:
    """Explicit bounded retention windows for the durable operational store.

    Distinguishes four independent lifecycle domains:
    1. Result payloads (``result_ttl_s`` / ``T_result``): typed output retained
       after terminal ``finished``; expiry clears payload while preserving
       ``state == 'finished'`` and setting ``result_availability == 'expired'``.
    2. Deduplication and outcome markers (``marker_ttl_s`` / ``T_marker >= T_result``):
       preserves identity, immutable ``task_id``, ``command_fingerprint``, terminal
       ``state``, and error/cancel disposition. Deduplication is explicitly window-bounded
       without UUIDv7 or retention watermarks in 0.3.0.
    3. Live input/output artifacts (``artifact_grace_s`` / ``T_artifact >= T_result``):
       protects referenced artifacts throughout non-terminal states and at least
       through ``result_expires_at + artifact_grace_s`` without mutating shared storage
       on cancellation.
    4. Operational states: non-terminal operations (``queued``, ``running``,
       ``reconciling``) and operations with ``ACTIVE`` or ``POSSIBLY_ACTIVE`` physical
       attempts are never purged by retention.

    ``result_ttl_s`` defaults to :data:`CORE_JOURNAL_RESUME_RETENTION_S` (7 days),
    matching the Core journal ``EXPIRY_SECONDS``. Result retention MUST be greater
    than or equal to the Core resume retention for the deployment: when the Core
    journal retention increases, the Toolbox deployment must raise
    ``TOOLBOX_DURABLE_RESULT_TTL_SECONDS`` accordingly. ``marker_ttl_s`` is the
    deduplication window and must remain ``>= result_ttl_s``; configure
    ``marker_ttl_s > result_ttl_s`` to keep the HTTP ``410`` expired-marker window.
    """

    result_ttl_s: float = CORE_JOURNAL_RESUME_RETENTION_S
    marker_ttl_s: float = 604_800.0
    artifact_grace_s: float = 300.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.result_ttl_s) or self.result_ttl_s <= 0:
            raise ConfigurationError("retention result_ttl_s must be positive and finite")
        if not math.isfinite(self.marker_ttl_s) or self.marker_ttl_s < self.result_ttl_s:
            raise ConfigurationError(
                "retention marker_ttl_s must be finite and >= result_ttl_s (T_marker >= T_result)"
            )
        if not math.isfinite(self.artifact_grace_s) or self.artifact_grace_s < 0:
            raise ConfigurationError("retention artifact_grace_s must be nonnegative and finite")


@dataclass(frozen=True)
class DurableStoreConfig:
    """Configuration for the single-host Toolbox SQLite WAL operational store."""

    db_path: Path | str
    authority_id: str | None = None
    synchronous: SqliteSynchronousMode = "FULL"
    busy_timeout_ms: int = 5000
    wal_autocheckpoint: int = 1000
    journal_size_limit_bytes: int = 64 * 1024 * 1024
    mmap_size: int = 0
    temp_store: SqliteTempStoreMode = "MEMORY"
    max_pending_operations: int = 1000
    max_inline_result_bytes: int = 64 * 1024
    min_free_disk_bytes: int = 64 * 1024 * 1024
    retention: RetentionPolicy = field(default_factory=RetentionPolicy)
    contended_tx_threshold_ms: float = 50.0

    def __post_init__(self) -> None:
        raw_path = str(self.db_path).strip()
        if not raw_path or raw_path == ":memory:":
            raise ConfigurationError(
                "durable operational store requires a persistent local POSIX filesystem path"
            )
        if self.authority_id is not None:
            validate_authority_id(self.authority_id)
        if self.synchronous not in VALID_SYNCHRONOUS_MODES:
            raise ConfigurationError(
                f"synchronous must be one of {sorted(VALID_SYNCHRONOUS_MODES)}"
            )
        if self.temp_store not in VALID_TEMP_STORE_MODES:
            raise ConfigurationError(f"temp_store must be one of {sorted(VALID_TEMP_STORE_MODES)}")
        for name, value in (
            ("busy_timeout_ms", self.busy_timeout_ms),
            ("max_pending_operations", self.max_pending_operations),
            ("max_inline_result_bytes", self.max_inline_result_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ConfigurationError(f"durable store {name} must be a positive integer")
        for name, value in (
            ("wal_autocheckpoint", self.wal_autocheckpoint),
            ("journal_size_limit_bytes", self.journal_size_limit_bytes),
            ("mmap_size", self.mmap_size),
            ("min_free_disk_bytes", self.min_free_disk_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigurationError(f"durable store {name} must be a nonnegative integer")
        if not math.isfinite(self.contended_tx_threshold_ms) or self.contended_tx_threshold_ms < 0:
            raise ConfigurationError("contended_tx_threshold_ms must be nonnegative and finite")

    @property
    def resolved_db_path(self) -> Path:
        return Path(self.db_path)

    @classmethod
    def from_env(cls) -> DurableStoreConfig | None:
        """Build configuration from environment variables when opt-in DB path is set.

        Returns ``None`` when ``TOOLBOX_DURABLE_OPERATIONS_DB`` is unset or blank so
        the default runtime stays on the legacy process-local ``OperationRegistry``.
        """
        db_path = os.environ.get("TOOLBOX_DURABLE_OPERATIONS_DB", "").strip()
        if not db_path:
            return None

        authority_raw = os.environ.get("TOOLBOX_DURABLE_AUTHORITY_ID", "").strip()
        authority_id = authority_raw or None
        synchronous_raw = (
            os.environ.get(
                "TOOLBOX_DURABLE_SYNCHRONOUS",
                DURABLE_STORE_ENV_DEFAULTS["TOOLBOX_DURABLE_SYNCHRONOUS"],
            )
            .strip()
            .upper()
        )
        if synchronous_raw not in VALID_SYNCHRONOUS_MODES:
            raise ConfigurationError("TOOLBOX_DURABLE_SYNCHRONOUS must be FULL, EXTRA or NORMAL")
        synchronous: SqliteSynchronousMode = synchronous_raw  # type: ignore[assignment]

        def _int_env(name: str) -> int:
            raw = os.environ.get(name, DURABLE_STORE_ENV_DEFAULTS[name]).strip()
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigurationError(f"{name} must be an integer") from exc

        def _float_env(name: str) -> float:
            raw = os.environ.get(name, DURABLE_STORE_ENV_DEFAULTS[name]).strip()
            try:
                return float(raw)
            except ValueError as exc:
                raise ConfigurationError(f"{name} must be a finite number") from exc

        retention = RetentionPolicy(
            result_ttl_s=_float_env("TOOLBOX_DURABLE_RESULT_TTL_SECONDS"),
            marker_ttl_s=_float_env("TOOLBOX_DURABLE_MARKER_TTL_SECONDS"),
            artifact_grace_s=_float_env("TOOLBOX_DURABLE_ARTIFACT_GRACE_SECONDS"),
        )
        return cls(
            db_path=Path(db_path),
            authority_id=authority_id,
            synchronous=synchronous,
            busy_timeout_ms=_int_env("TOOLBOX_DURABLE_BUSY_TIMEOUT_MS"),
            journal_size_limit_bytes=_int_env("TOOLBOX_DURABLE_JOURNAL_SIZE_LIMIT_BYTES"),
            max_pending_operations=_int_env("TOOLBOX_DURABLE_MAX_PENDING_OPERATIONS"),
            min_free_disk_bytes=_int_env("TOOLBOX_DURABLE_MIN_FREE_DISK_BYTES"),
            retention=retention,
        )


# ---------------------------------------------------------------------------
# Validators and sealed canonical command fingerprint
# ---------------------------------------------------------------------------


def validate_identifier(value: str | None, name: str) -> str:
    if value is None or not value:
        raise InvalidInputError(f"{name} is required", field=name)
    if not _IDENTIFIER_RE.fullmatch(value):
        raise InvalidInputError(f"{name} must be 1-200 log-safe characters", field=name)
    return value


def validate_authority_id(value: str | None) -> str:
    if value is None or not value:
        raise ConfigurationError("authority_id must be a non-empty identifier")
    if not _AUTHORITY_ID_RE.fullmatch(value):
        raise ConfigurationError(
            "authority_id must be 1-128 log-safe characters starting with an alphanumeric character"
        )
    return value


def canonical_artifact_id(artifact_id: str) -> str:
    """Normalize a bare or prefixed SHA-256 artifact identifier to ``sha256:<64-hex>``."""
    return "sha256:" + shards(artifact_id)[2]


def validate_termination_evidence(
    evidence_kind: str,
    evidence_detail: str,
) -> tuple[PhysicalTerminationEvidenceKind, str]:
    """Validate explicit physical termination evidence under conservative DO-03.

    Lease expiration and upstream deadline expiration are explicitly NOT valid
    evidence of physical termination.
    """
    if evidence_kind not in VALID_TERMINATION_EVIDENCE_KINDS:
        raise InvalidInputError(
            "physical termination requires verifiable evidence kind "
            f"in {sorted(VALID_TERMINATION_EVIDENCE_KINDS)}; "
            "lease or deadline expiration never confirms physical stop",
            field="evidence_kind",
            evidence_kind=evidence_kind,
        )
    detail = evidence_detail.strip()
    if not detail:
        raise InvalidInputError(
            "physical termination evidence_detail must be a non-empty description",
            field="evidence_detail",
        )
    return (evidence_kind, detail)  # type: ignore[return-value]


def durable_command_fingerprint(
    *,
    capability_id: str,
    capability_version: int,
    contract_binding: Mapping[str, Any],
    provider_binding: Mapping[str, Any],
    input_artifact_id: str,
    parameters: Mapping[str, Any],
    language: str = "pt-BR",
    no_cache: bool = False,
) -> str:
    """Compute the sealed canonical SHA-256 fingerprint for the durable profile.

    Includes normalized route ``"capability.invoke"``, resolved capability and
    contract binding, resolved provider binding, canonical immutable input
    ``artifact_id``, effective parameters, ``language``, and ``no_cache``.

    Explicitly excludes wait parameters, transport ``attempt_id``,
    ``execution_attempt_id``/``number``, ``ownership_generation``, ``worker_id``,
    ``lease_expires_at``, transport mode, and timestamps.
    """
    if isinstance(capability_version, bool) or capability_version < 1:
        raise InvalidInputError(
            "capability_version must be an integer >= 1", field="capability_version"
        )
    canonical_input = canonical_artifact_id(input_artifact_id)
    context = {
        "durable_command_identity_version": 1,
        "route": "capability.invoke",
        "capability": f"{capability_id}@{capability_version}",
        "contract": dict(contract_binding),
        "provider": dict(provider_binding),
        "input": {"kind": "artifact", "artifact_id": canonical_input},
        "parameters": dict(parameters),
        "language": language,
        "no_cache": bool(no_cache),
    }
    try:
        material = canonical_json(context, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise InvalidInputError("durable command must be finite UTF-8 JSON") from exc
    return fingerprint_bytes(material.encode("utf-8"))
