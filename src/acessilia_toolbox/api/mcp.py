"""MCP server exposing capabilities as tools and resources.

Follows the Model Context Protocol so AI agents discover and invoke toolbox
capabilities through the same contract that REST serves.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from acessilia_toolbox import __version__
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import (
    CapabilityNotFoundError,
    ConfigurationError,
    InvalidInputError,
    ToolboxError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.parameters import decode_json_object, validate_parameters
from acessilia_toolbox.core.pddl import domain_fragment, predicates_list
from acessilia_toolbox.core.provider import ProviderRegistry

LOG = logging.getLogger(__name__)

TOOLBOX_PREFIX = "acessilia://"
TOOL_CAPABILITY_PREFIX = "document.structure.extract"
MCP_ERROR_META_KEY = "io.github.a11ydevs/error"

# Upstream and server-side error codes whose ``exc.message`` may contain raw
# transport diagnostics, internal endpoints or upstream response snippets.
# The MCP boundary replaces them with fixed public messages while logging the
# original exception internally.
_FIXED_PUBLIC_MESSAGES: dict[str, str] = {
    "configuration_error": "server configuration error",
    "dataset_provider_error": "dataset provider request failed",
    "internal_error": "internal server error",
    "provider_execution_failed": "provider execution failed",
    "provider_timeout": "provider request timed out",
    "provider_unavailable": "provider temporarily unavailable",
}


def public_error_message(exc: ToolboxError) -> str:
    """Return the MCP-public message for a ``ToolboxError``.

    Policy:
    - Upstream/internal error codes listed in ``_FIXED_PUBLIC_MESSAGES`` use
      fixed, sanitized public wording because provider adapters may include raw
      transport or response diagnostics in ``exc.message``; the original
      exception is logged internally.
    - Caller-facing domain errors (invalid input, unknown tool/capability,
      binding/selection errors, not-found resources) preserve ``exc.message``.
    - ``exc.details`` and chained causes are never serialized to MCP callers.
    """
    fixed = _FIXED_PUBLIC_MESSAGES.get(exc.code)
    if fixed is not None:
        LOG.warning("MCP %s error: %s", exc.code, exc.message)
        return fixed
    return exc.message


def format_tool_error(exc: ToolboxError) -> dict[str, Any]:
    """Format a controlled MCP tool error using the shared public-message policy.

    Preserves the existing ``Error: <message>`` text content while adding
    ``isError: True`` and ``_meta["io.github.a11ydevs/error"]`` as an
    incremental step toward proposed ADR-0027 (without claiming full HTTP MCP
    or JSON-content parity). Never includes ``exc.details`` or chained causes.
    """
    message = public_error_message(exc)
    return {
        "isError": True,
        "content": [{"type": "text", "text": f"Error: {message}"}],
        "_meta": {
            MCP_ERROR_META_KEY: {
                "code": exc.code,
                "message": message,
            }
        },
    }


def _parse_parameters(value: object) -> dict[str, Any] | None:
    """Preserve MCP's omitted/empty convention and legacy JSON-string input."""
    if value is None or (isinstance(value, str) and not value):
        return None
    if isinstance(value, str):
        return decode_json_object(value)
    return validate_parameters(value)


def _tool_from_capability(manifest: dict[str, Any], registered: list[str]) -> dict[str, Any]:
    """Convert a capability manifest to an MCP tool definition.

    The ``provider`` argument lists the providers registered in this deployment,
    not the ones the manifest binds: an opt-in provider that is not registered
    (teleocr) cannot execute, so it is not offered.
    """
    action = manifest["id"].replace(".", "_")

    properties: dict[str, Any] = {
        "provider": {
            "type": "string",
            "description": "Provider ID: " + ", ".join(registered),
        },
        "parameters": {
            "type": "object",
            "description": "Provider-specific parameters as a JSON object",
        },
        "no_cache": {
            "type": "boolean",
            "description": "Skip execution cache and force re-processing",
        },
    }
    if not manifest["id"].startswith("dataset."):
        properties.update({
            "file": {
                "type": "string",
                "description": "File path to the document (or artifact_id for stored content)",
            },
            "media_type": {
                "type": "string",
                "description": "MIME type of the file (e.g., 'application/pdf')",
            },
        })

    return {
        "name": action,
        "description": manifest.get("description", ""),
        "inputSchema": {
            "type": "object",
            "properties": properties,
        },
    }


class ToolboxMCPServer:
    """MCP server exposing capabilities as tools and resources."""

    def __init__(
        self,
        capabilities: CapabilityRegistry,
        providers: ProviderRegistry,
        executor: CapabilityExecutor,
    ) -> None:
        self._capabilities = capabilities
        self._providers = providers
        self._executor = executor
        self._tool_manifests_by_name = self._build_tool_manifests()

    def get_server_info(self) -> dict[str, Any]:
        """Return server metadata for MCP protocol negotiation."""
        return {
            "name": "acessilia-toolbox",
            "version": __version__,
            "description": "Deterministic, stateless capability layer for agentic systems",
        }

    def list_tools(self) -> list[dict[str, Any]]:
        tools = []
        # One tool per capability: call_tool executes the latest version.
        for manifest in self._tool_manifests_by_name.values():
            tools.append(
                _tool_from_capability(
                    manifest.model_dump(mode="json", by_alias=True),
                    self._registered(manifest.id),
                )
            )
        return tools

    def _build_tool_manifests(self) -> dict[str, CapabilityManifest]:
        manifests: dict[str, CapabilityManifest] = {}
        for manifest in self._capabilities.latest():
            name = manifest.id.replace(".", "_")
            if name in manifests:
                raise ConfigurationError(f"ambiguous MCP tool name: {name}", tool=name)
            manifests[name] = manifest
        return manifests

    def _registered(self, capability_id: str) -> list[str]:
        """Providers registered here for a capability; what an agent can execute."""
        return sorted(d.id for d in self._providers.for_capability(capability_id))

    def _catalogue_entry(self, manifest: CapabilityManifest) -> dict[str, Any]:
        """A manifest as the catalogue publishes it, matching GET /v1/capabilities:
        ``providers`` lists the registered providers, ``declared_providers`` the
        ones the manifest binds, and ``latest`` whether a request without a
        version executes this one."""
        entry = manifest.model_dump(mode="json", by_alias=True)
        entry["providers"] = self._registered(manifest.id)
        entry["declared_providers"] = [binding.id for binding in manifest.providers]
        entry["latest"] = manifest.version == self._capabilities.get(manifest.id).version
        return entry

    def call_tool(self, name: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
        """Execute a tool and return the results."""
        manifest = self._tool_manifests_by_name.get(name)
        if manifest is None:
            raise CapabilityNotFoundError(f"unknown MCP tool {name}", tool=name)
        capability_id = manifest.id

        # Dataset capabilities use parameters, not file uploads.
        if capability_id.startswith("dataset."):
            return self._call_dataset_tool(manifest, arguments)

        file_path = arguments.get("file", "")
        media_type = arguments.get("media_type", "application/pdf")
        provider = arguments.get("provider")
        raw_params = arguments.get("parameters")
        no_cache = arguments.get("no_cache", False)

        try:
            if not isinstance(file_path, str) or "\x00" in file_path:
                raise InvalidInputError("file must be a valid path string")
            if not isinstance(media_type, str):
                raise InvalidInputError("media_type must be a string")
            if provider is not None and not isinstance(provider, str):
                raise InvalidInputError("provider must be a string")
            if not isinstance(no_cache, bool):
                raise InvalidInputError("no_cache must be a boolean")
            parameters = _parse_parameters(raw_params)
            if not file_path:
                raise InvalidInputError("file path is required")
            try:
                payload = Path(file_path).read_bytes()
            except FileNotFoundError as exc:
                raise InvalidInputError(f"file not found: {file_path}") from exc
            except OSError as exc:
                raise InvalidInputError("file could not be read") from exc
            result = self._executor.execute(
                manifest.id,
                payload,
                filename=Path(file_path).name,
                media_type=media_type,
                provider_id=provider,
                parameters=parameters,
                no_cache=no_cache,
            )
            return [
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                result.document, ensure_ascii=False, indent=2
                            ),
                        }
                    ]
                }
            ]
        except ToolboxError as exc:
            return [format_tool_error(exc)]

    def _call_dataset_tool(
        self,
        manifest: CapabilityManifest,
        arguments: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Execute a dataset capability via parameters (no file upload)."""
        try:
            provider = arguments.get("provider")
            no_cache = arguments.get("no_cache", False)
            if provider is not None and not isinstance(provider, str):
                raise InvalidInputError("provider must be a string")
            if not isinstance(no_cache, bool):
                raise InvalidInputError("no_cache must be a boolean")
            controls = {"provider", "parameters", "no_cache"}
            params = {k: v for k, v in arguments.items() if k not in controls}
            nested = _parse_parameters(arguments.get("parameters"))
            if nested is not None:
                if params.keys() & nested.keys():
                    raise InvalidInputError(
                        "duplicate flat and nested dataset parameters"
                    )
                params.update(nested)
            params = validate_parameters(params)
            result = self._executor.execute(
                manifest.id,
                b"{}",
                filename="query.json",
                media_type="application/json",
                provider_id=provider,
                parameters=params,
                no_cache=no_cache,
            )
            return [
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                result.document, ensure_ascii=False, indent=2
                            ),
                        }
                    ]
                }
            ]
        except ToolboxError as exc:
            return [format_tool_error(exc)]

    def list_resources(self) -> list[dict[str, Any]]:
        """Return MCP resources that agents can read."""
        resources = [
            {
                "uri": f"{TOOLBOX_PREFIX}capabilities",
                "name": "Available Capabilities",
                "description": "All capabilities exposed by the toolbox",
                "mimeType": "application/json",
            },
            {
                "uri": f"{TOOLBOX_PREFIX}providers",
                "name": "Registered Providers",
                "description": "All registered providers and their capabilities",
                "mimeType": "application/json",
            },
            {
                "uri": f"{TOOLBOX_PREFIX}planning/domain",
                "name": "PDDL Domain Fragment",
                "description": "PDDL domain fragment for planning integration",
                "mimeType": "application/vnd.pddl+text",
            },
            {
                "uri": f"{TOOLBOX_PREFIX}planning/predicates",
                "name": "PDDL Predicates",
                "description": "Available predicates for planning",
                "mimeType": "application/json",
            },
        ]

        for manifest in self._capabilities.latest():
            resources.append(
                {
                    "uri": f"{TOOLBOX_PREFIX}planning/capabilities/{manifest.id}",
                    "name": f"PDDL Action for {manifest.id}",
                    "description": f"PDDL action fragment for {manifest.id}",
                    "mimeType": "application/vnd.pddl+text",
                }
            )

        # Dataset resources
        resources.append(
            {
                "uri": f"{TOOLBOX_PREFIX}datasets",
                "name": "Available Datasets",
                "description": "All datasets available through the toolbox",
                "mimeType": "application/json",
            }
        )

        return resources

    def read_resource(self, uri: str) -> str:
        """Return the content of an MCP resource."""
        if uri == f"{TOOLBOX_PREFIX}capabilities":
            return json.dumps(
                [self._catalogue_entry(m) for m in self._capabilities.manifests()],
                indent=2,
                ensure_ascii=False,
            )

        if uri == f"{TOOLBOX_PREFIX}providers":
            return json.dumps(
                [d.public_payload() for d in self._providers.descriptors()],
                indent=2,
                ensure_ascii=False,
            )

        if uri == f"{TOOLBOX_PREFIX}planning/domain":
            return domain_fragment(self._capabilities.latest())

        if uri == f"{TOOLBOX_PREFIX}planning/predicates":
            return json.dumps(
                predicates_list(self._capabilities), indent=2, ensure_ascii=False
            )

        if uri.startswith(f"{TOOLBOX_PREFIX}planning/capabilities/"):
            capability_id = uri[len(f"{TOOLBOX_PREFIX}planning/capabilities/"):]
            manifest = self._capabilities.get(capability_id)
            from acessilia_toolbox.core.pddl import capability_action

            return capability_action(manifest)

        if uri == f"{TOOLBOX_PREFIX}datasets":
            datasets: list[dict[str, Any]] = []
            seen: set[str] = set()
            # Match REST discovery: all registered providers in sorted order,
            # one entry per dataset ID, first provider wins duplicate IDs.
            for provider in self._providers.for_capability("dataset.list"):
                result = self._executor.execute(
                    "dataset.list",
                    b"{}",
                    filename="query.json",
                    media_type="application/json",
                    provider_id=provider.id,
                )
                for dataset in result.document:
                    dataset_id = dataset.get("id")
                    if dataset_id not in seen:
                        seen.add(dataset_id)
                        datasets.append(dataset)
            return json.dumps(datasets, indent=2, ensure_ascii=False)

        return f"Unknown resource: {uri}"


def create_mcp_app(
    capabilities: CapabilityRegistry,
    providers: ProviderRegistry,
    executor: CapabilityExecutor,
) -> ToolboxMCPServer:
    return ToolboxMCPServer(capabilities, providers, executor)
