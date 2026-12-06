"""Offline validation of published documents, before publication and on cache hits."""

from __future__ import annotations

import json
import os
import sysconfig
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any, Literal, NoReturn

from jsonschema import Draft202012Validator, SchemaError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from pydantic import BaseModel, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    ProviderOutputInvalidError,
    ToolboxError,
)
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.normalization.models import ProcessingManifest
from acessilia_toolbox.core.operations import CancellableOperation, ensure_not_cancelled
from acessilia_toolbox.core.schema_refs import DESCRIPTORS, EXTERNAL, schema_filename
from acessilia_toolbox.operations.text_normalization import NormalizationResult
from acessilia_toolbox.operations.text_repetition import RepetitionGuardResult

Source = Literal["fresh", "cache"]
Mode = Literal["observe", "enforce"]
_SEMANTICS: dict[str, type[BaseModel]] = {
    "artifact/structured-document@1": ProcessingManifest,
    "artifact/text-normalization-result@1": NormalizationResult,
    "artifact/repetition-guard-result@1": RepetitionGuardResult,
}


def _default_schemas_dir() -> Path:
    configured = os.getenv("TOOLBOX_SCHEMAS_DIR")
    if configured:
        return Path(configured)
    source = Path(__file__).resolve().parents[3] / "schemas"
    if source.is_dir():
        return source
    return Path(sysconfig.get_path("data")) / "share/acessilia-toolbox/schemas"


def _property_names(schema: Any) -> frozenset[str]:
    names: set[str] = set()
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            names.update(properties)
        for value in schema.values():
            names.update(_property_names(value))
    elif isinstance(schema, list):
        for value in schema:
            names.update(_property_names(value))
    return frozenset(names)


def _safe_path(path: Any, names: frozenset[str]) -> str:
    # Object keys can be private provider data. Reflect only schema-declared names.
    parts = [str(part) if isinstance(part, int) or part in names else "*"
             for part in list(path)[:32]]
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1")[:80]
                          for part in parts) if parts else ""


@dataclass(frozen=True)
class _Contract:
    validator_type: type[Validator]
    schema: dict[str, Any]
    names: frozenset[str]


@dataclass(frozen=True)
class CheckedOutput:
    document: Any
    serialized: bytes


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object contains duplicate keys")
        result[key] = value
    return result


def _reject_constant(value: str) -> NoReturn:
    raise ValueError("JSON must not contain nonfinite constants")


@lru_cache(maxsize=128)
def _load_contract(schemas_dir: Path, ref: str) -> _Contract | None:
    """Cache immutable schema metadata; never share a mutable validator instance."""
    if ref in DESCRIPTORS or ref in EXTERNAL:
        return None
    path = (schemas_dir / schema_filename(ref)).resolve()
    if path.parent != schemas_dir:
        raise ValueError("schema path is outside its configured directory")
    schema = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys,
                        parse_constant=_reject_constant)
    if not isinstance(schema, dict):
        raise ValueError("output schema must be an object declaring its draft")
    declared = schema.get("$schema", "")
    if not isinstance(declared, str) or not declared:
        raise ValueError("output schema must declare a supported draft")
    cls = validator_for(schema, default=Draft202012Validator)
    expected = cls.META_SCHEMA.get("$id", cls.META_SCHEMA.get("id", ""))
    if (not isinstance(expected, str)
            or declared.removesuffix("#") != expected.removesuffix("#")):
        raise ValueError("output schema must declare a supported draft")
    cls.check_schema(schema)
    return _Contract(cls, schema, _property_names(schema))


class OutputValidator:
    """One immutable deployment policy with bounded, process-local counters.

    Counter labels come only from resolved manifests/providers plus fixed enums;
    no input keys, error paths, filenames or request identifiers become labels.
    """

    def __init__(self, *, mode: str | None = None, schemas_dir: Path | None = None) -> None:
        selected = mode if mode is not None else os.getenv("TOOLBOX_OUTPUT_VALIDATION", "observe")
        if selected not in {"observe", "enforce"}:
            raise ConfigurationError("TOOLBOX_OUTPUT_VALIDATION must be observe or enforce")
        self.mode = selected
        self.schemas_dir = (
            schemas_dir if schemas_dir is not None else _default_schemas_dir()
        ).resolve()
        self._contracts: dict[str, _Contract | None] = {}
        self._counts: Counter[tuple[str, str, str, str, str]] = Counter()
        self._lock = Lock()

    def prepare(self, manifest: CapabilityManifest, provider: str) -> _Contract | None:
        ref = manifest.output.schema_ref
        with self._lock:
            if ref in self._contracts:
                return self._contracts[ref]
            try:
                contract = _load_contract(self.schemas_dir, ref)
            except (OSError, ValueError, SchemaError, RecursionError) as exc:
                self._counts[(manifest.key, provider, ref, "fresh", "schema_error")] += 1
                raise ConfigurationError(
                    "capability output schema could not be loaded",
                    capability=manifest.id, version=manifest.version, provider=provider, schema=ref,
                ) from exc
            self._contracts[ref] = contract
            return contract

    def check(
        self, manifest: CapabilityManifest, provider: str, document: Any, *, source: Source,
        operation: CancellableOperation | None = None,
    ) -> CheckedOutput:
        """Validate a private snapshot of the JSON that will actually be published."""
        ensure_not_cancelled(operation)
        try:
            contract = self.prepare(manifest, provider)
        except ConfigurationError:
            ensure_not_cancelled(operation)
            raise
        details: dict[str, Any] | None = None
        try:
            serialized = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
            document = json.loads(serialized, object_pairs_hook=_unique_keys)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            details = {"path": "", "validator": "json"}
            serialized = b""  # Unserializable output cannot succeed even in observe.
        ensure_not_cancelled(operation)
        if contract is not None and details is None:
            validator = contract.validator_type(contract.schema, registry=Registry())
            try:
                error = next(validator.iter_errors(document), None)
            except (Unresolvable, RecursionError) as exc:
                ensure_not_cancelled(operation)
                self._record(manifest, provider, source, "schema_error")
                raise ConfigurationError(
                    "capability output schema could not be evaluated offline",
                    capability=manifest.id, version=manifest.version, provider=provider,
                    schema=manifest.output.schema_ref,
                ) from exc
            if error is not None:
                details = {"path": _safe_path(error.absolute_path, contract.names),
                           "validator": str(error.validator)}
            elif model := _SEMANTICS.get(manifest.output.schema_ref):
                try:
                    model.model_validate(document)
                except ValidationError as exc:
                    first = exc.errors(include_input=False, include_url=False)[0]
                    details = {"path": _safe_path(first["loc"], contract.names),
                               "validator": "semantic"}
        outcome = "invalid" if details else ("valid" if contract is not None else "exempt")
        self._record(manifest, provider, source, outcome)
        ensure_not_cancelled(operation)
        if details is None:
            return CheckedOutput(document, serialized)
        context = {
            "capability": manifest.id, "version": manifest.version, "provider": provider,
            "schema": manifest.output.schema_ref, "source": source, **details,
        }
        # Schema/Pydantic exception messages can echo the document. Never log them.
        EXECUTOR_LOGGER.warning(
            "provider output invalid (capability=%s; version=%s; provider=%s; "
            "schema=%s; source=%s; validator=%s; path=%s)",
            manifest.id, manifest.version, provider, manifest.output.schema_ref, source,
            details["validator"], details["path"],
        )
        if self.mode == "enforce":
            raise ProviderOutputInvalidError(
                "provider output violates its declared contract", **context,
            )
        if details["validator"] == "json":
            # Observe cannot publish non-JSON. Preserve the pre-existing 500
            # classification so old SDKs do not mistake this for an outage.
            raise ToolboxError("provider output could not be serialized", **context)
        return CheckedOutput(document, serialized)

    def _record(
        self, manifest: CapabilityManifest, provider: str, source: Source, outcome: str,
    ) -> None:
        with self._lock:
            self._counts[(manifest.key, provider, manifest.output.schema_ref, source, outcome)] += 1

    def snapshot(self) -> dict[str, Any]:
        """Counter export for diagnostics; values reset on restart and differ per replica."""
        with self._lock:
            points = [
                {"capability": capability, "provider": provider, "schema": schema,
                 "source": source, "outcome": outcome, "count": count}
                for (capability, provider, schema, source, outcome), count
                in sorted(self._counts.items())
            ]
        return {"mode": self.mode, "metric": "toolbox_output_validation_total", "points": points}
