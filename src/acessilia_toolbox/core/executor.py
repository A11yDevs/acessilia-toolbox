"""Capability execution.

Validates the request against the capability manifest, resolves a provider,
validates the request body before the cache is read, runs the provider,
normalizes the output and records provenance.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any, BinaryIO, cast

from acessilia_toolbox.core.admission import admission
from acessilia_toolbox.core.artifact import (
    ArtifactRef,
    ArtifactStore,
    ExecutionCache,
    NullCache,
    require_store,
    shards,
)
from acessilia_toolbox.core.cache_observed_fields import (
    apply as apply_cache_observed_fields,
)
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.dispatch import AdapterFactory, invoke_provider, resolve_provider
from acessilia_toolbox.core.errors import (
    ConfigurationError,
    InvalidInputError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.execution_cache import read_cached, write_cached
from acessilia_toolbox.core.execution_input import prepare_execution_input
from acessilia_toolbox.core.input_memory import check_in_memory_size, read_in_memory
from acessilia_toolbox.core.loggers import EXECUTOR_LOGGER
from acessilia_toolbox.core.operations import (
    CancellableOperation,
    ensure_not_cancelled,
    mark_provider_not_entered,
    mark_provider_returned,
    provider_call,
)
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.pre_cache_validation import (
    execute_validated,
    validate_before_cache,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.core.request_validation import validate_input
from acessilia_toolbox.core.result_builder import CapabilityResult, build_result
from acessilia_toolbox.core.version_constraints import (
    has_unverified_components,
    normalize_version_value,
    verify_runtime_version,
)

LOG = EXECUTOR_LOGGER


class CapabilityExecutor:
    def __init__(
        self,
        capabilities: CapabilityRegistry,
        providers: ProviderRegistry,
        adapter_factory: AdapterFactory,
        *,
        cache: ExecutionCache | None = None,
        store: ArtifactStore | None = None,
        output_validation: OutputValidator | None = None,
    ) -> None:
        self._capabilities = capabilities
        self._providers = providers
        self._adapter_factory = adapter_factory
        self._cache = cache or NullCache()
        self._store = store
        self.output_validation = (
            output_validation if output_validation is not None else OutputValidator()
        )

    def operation_binding(
        self, capability_id: str, capability_version: int, provider_id: str
    ) -> tuple[CapabilityManifest, ProviderDescriptor]:
        """Resolve explicit durable bindings against this executor's actual configuration."""
        manifest = self._capabilities.get(capability_id, capability_version)
        return manifest, self._providers.resolve(manifest.id, provider_id)

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        provider_id: str | None = None,
        capability_version: int | None = None,
        parameters: Mapping[str, Any] | None = None,
        language: str = "pt-BR",
        no_cache: bool = False,
        operation: CancellableOperation | None = None,
    ) -> CapabilityResult:
        # Outlives the call below, whose frame keeps the request and its output.
        with ExitStack() as admitted:
            return self._execute(
                capability_id,
                payload,
                filename=filename,
                media_type=media_type,
                provider_id=provider_id,
                capability_version=capability_version,
                parameters=parameters,
                language=language,
                no_cache=no_cache,
                operation=operation,
                admitted=admitted,
            )

    def _execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        provider_id: str | None = None,
        capability_version: int | None = None,
        parameters: Mapping[str, Any] | None = None,
        language: str = "pt-BR",
        no_cache: bool = False,
        operation: CancellableOperation | None = None,
        admitted: ExitStack[bool | None],
    ) -> CapabilityResult:
        # Everything in this guard happens before any provider call: the
        # manifest, input and cache preparation, the cache read and the final
        # cancellation checkpoint. A failure proven here started no provider
        # execution call, so the durable caller can confirm that no execution
        # is running instead of charging a physical slot forever. This is not
        # a claim that nothing reached the provider: adapter hooks run here
        # (request validation, reported-version probes) may contact a live
        # endpoint, but they start no execution. The provider call itself is
        # outside the guard: an exception raised by it never proves remote
        # termination, and the error keeps its original type and message.
        try:
            ensure_not_cancelled(operation)
            manifest = self._capabilities.get(capability_id, capability_version)
            validate_input(manifest, payload, filename, media_type)

            if manifest.output.by_reference:
                # Fail before the provider runs: its output could not be kept anyway.
                self._require_store()

            dispatch = resolve_provider(
                self._providers, self._adapter_factory, manifest.id, provider_id
            )
            try:
                self.output_validation.prepare(manifest, dispatch.descriptor.id)
            except ConfigurationError:
                ensure_not_cancelled(operation)
                raise
            ensure_not_cancelled(operation)
            admitted.enter_context(admission(dispatch, manifest, payload, operation))
            # Before any cache access: a hit must not outlive the request contract.
            payload, validated = validate_before_cache(
                dispatch,
                manifest,
                payload,
                media_type=media_type,
                parameters=parameters,
                operation=operation,
                filename=filename,
            )
            prepared = prepare_execution_input(
                payload,
                manifest=manifest,
                dispatch=dispatch,
                providers=self._providers,
                adapter_factory=self._adapter_factory,
                filename=filename,
                media_type=media_type,
                parameters=parameters,
                language=language,
            )

            if manifest.execution.cacheable and not no_cache and prepared.cache_eligible:
                cached = read_cached(
                    self._cache,
                    prepared.cache_key,
                    store=self._store,
                    allow_inline_json=not manifest.output.by_reference,
                    manifest=manifest,
                    descriptor=dispatch.descriptor,
                    expected_version=prepared.queried_version,
                    expected_model_versions=prepared.versions,
                    enforce_version_match=(
                        prepared.uses_reported_probe or prepared.version_trust == "fixed"
                    ),
                    validate_document=lambda result: self.output_validation.check(
                        manifest, dispatch.descriptor.id, result.document, source="cache",
                        operation=operation,
                    ).document,
                )
                if cached is not None:
                    ensure_not_cancelled(operation)
                    # Members only the cache can answer (a hit, a served mode) are
                    # recorded in the stored document the adapter declares them for.
                    served = apply_cache_observed_fields(dispatch.adapter, manifest, cached)
                    # The owner's task can be interrupted and never see this result.
                    mark_provider_not_entered(operation)
                    return served

            ensure_not_cancelled(operation)
        except BaseException:
            mark_provider_not_entered(operation)
            raise
        in_process = dispatch.descriptor.transport == "in_process"
        with provider_call(operation, in_process=in_process):
            if validated is None:
                extraction = invoke_provider(
                    dispatch,
                    manifest,
                    prepared.payload,
                    filename=filename,
                    media_type=media_type,
                    parameters=parameters,
                )
            else:
                extraction = execute_validated(dispatch, validated, operation)
        # The provider call returned, so its execution is over. Whatever fails from
        # here on (a cancellation checkpoint, an invalid document, a version
        # mismatch, storage or cache writes) is ours and does not undo that
        # evidence: the durable caller may release the physical slot. An error raised
        # by the call never reaches this line; ``provider_call`` records what it proves.
        mark_provider_returned(operation)
        # The provider may have completed after the cancel arrived: its result
        # must not be normalized, stored, cached or returned.
        ensure_not_cancelled(operation)

        reported_version = (
            normalize_version_value(extraction.version)
            if getattr(extraction, "version_verified", True)
            else None
        )
        reported_verified = reported_version is not None
        if reported_version is not None:
            verify_runtime_version(
                manifest,
                dispatch.descriptor,
                reported_version,
                stage="post_execution_result",
            )
        version_changed = (
            prepared.uses_reported_probe
            and prepared.queried_version is not None
            and reported_version is not None
            and reported_version != prepared.queried_version
        )
        raw_post_components = getattr(extraction, "reported_components", None)
        post_provider_components = (
            dict(raw_post_components)
            if isinstance(raw_post_components, Mapping)
            else dict(prepared.provider_components)
        )
        components_changed = (
            isinstance(raw_post_components, Mapping)
            and post_provider_components != prepared.provider_components
        )
        components_unverified = has_unverified_components(post_provider_components)
        if version_changed:
            LOG.warning(
                "provider %s version changed between pre-execution query (%s) "
                "and execution result (%s); skipping cache write",
                dispatch.descriptor.id,
                prepared.queried_version,
                reported_version,
            )
        if components_changed:
            LOG.warning(
                "provider %s component versions changed between pre-execution query "
                "(%s) and execution result (%s); skipping cache write",
                dispatch.descriptor.id,
                prepared.provider_components,
                post_provider_components,
            )
        cache_write_allowed = (
            extraction.cache_write_allowed
            and prepared.cache_eligible
            and reported_verified
            and not version_changed
            and not components_changed
            and not components_unverified
        )
        result_cache_key = prepared.cache_key if cache_write_allowed else None
        result_versions = {**post_provider_components, **prepared.normalization_components}

        result = build_result(
            store=self._store,
            manifest=manifest,
            descriptor=dispatch.descriptor,
            extraction=extraction,
            execution_payload=prepared.payload,
            filename=filename,
            language=language,
            input_fingerprint=prepared.input_fingerprint,
            parameters=parameters,
            versions=result_versions,
            orientation=prepared.orientation,
            cache_key=result_cache_key,
            operation=operation,
            output_validation=self.output_validation,
        )

        ensure_not_cancelled(operation)
        if manifest.execution.cacheable and cache_write_allowed:
            try:
                write_cached(self._cache, prepared.cache_key, result)
            except (ProviderUnavailableError, ProviderTimeoutError):
                ensure_not_cancelled(operation)
                raise
        # Cancellation can arrive during an external cache write; keep its data
        # but withhold the result. REST still arbitrates the final transition.
        ensure_not_cancelled(operation)
        return result

    def store_artifact(
        self, payload: bytes, *, media_type: str, filename: str | None = None
    ) -> ArtifactRef:
        return self._require_store().put(payload, media_type=media_type, filename=filename)

    def store_artifact_stream(
        self, stream: BinaryIO, *, media_type: str, filename: str | None = None
    ) -> ArtifactRef:
        store = self._require_store()
        put_stream = getattr(store, "put_stream", None)
        if callable(put_stream):
            return cast(ArtifactRef, put_stream(stream, media_type=media_type, filename=filename))
        return store.put(read_in_memory(stream), media_type=media_type, filename=filename)

    def stat_artifact(self, artifact_id: str) -> ArtifactRef:
        shards(artifact_id)
        return self._require_store().stat(artifact_id)

    def retrieve_artifact(
        self, artifact_id: str, *, max_bytes: int | None = None
    ) -> tuple[bytes, ArtifactRef]:
        shards(artifact_id)
        store = self._require_store()
        ref = store.stat(artifact_id)
        if max_bytes is not None and ref.size > max_bytes:
            raise InvalidInputError(f"artifact exceeds {max_bytes} bytes")
        return store.get(artifact_id), ref

    def retrieve_artifact_to(
        self, artifact_id: str, destination: BinaryIO, *, max_bytes: int
    ) -> ArtifactRef:
        shards(artifact_id)
        store = self._require_store()
        ref = store.stat(artifact_id)
        if ref.size > max_bytes:
            raise InvalidInputError(f"artifact exceeds {max_bytes} bytes")
        copy_to = getattr(store, "copy_to", None)
        if callable(copy_to):
            copy_to(artifact_id, destination, max_bytes=max_bytes)
        else:
            check_in_memory_size(ref.size)
            payload = store.get(artifact_id)
            check_in_memory_size(len(payload))
            if len(payload) > max_bytes:
                raise InvalidInputError(f"artifact exceeds {max_bytes} bytes")
            destination.write(payload)
        destination.seek(0)
        return ref

    def _require_store(self) -> ArtifactStore:
        return require_store(self._store)
