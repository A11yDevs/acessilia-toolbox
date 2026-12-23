"""Registry membership complements, but cannot replace, static signature checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.typing.provider_adapters import BYTE_ONLY, STREAMING, VERSIONED, VERSIONED_STREAMING

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.provider import (
    ProviderAdapter,
    ProviderDescriptor,
    ProviderRegistry,
    StreamingProviderAdapter,
    VersionedProviderAdapter,
    VersionedStreamingProviderAdapter,
)
from acessilia_toolbox.providers import ADAPTERS
from acessilia_toolbox.providers.docling import DoclingProvider

ROOT = Path(__file__).resolve().parents[2]


def test_every_registered_factory_has_one_static_input_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    streaming, byte_only = set(STREAMING), set(BYTE_ONLY)
    assert not streaming & byte_only
    assert streaming | byte_only == set(ADAPTERS.values())
    descriptors = ProviderRegistry.from_file(ROOT / "providers-config.yaml")

    def refuse_network(self: httpx.Client, request: httpx.Request, **kwargs: object) -> None:
        pytest.fail("registry contract checks must not contact external services")

    monkeypatch.setattr(httpx.Client, "send", refuse_network)
    for provider_id, factory in ADAPTERS.items():
        if isinstance(factory, type):
            # Class lookup includes inherited flags (for example PP-FormulaNet)
            # without constructing optional engines or media dependencies.
            enabled = bool(getattr(factory, "supports_streaming_input", False))
        else:
            # Factory wrappers need their effective adapter metadata. The two
            # Dataset wrappers construct HTTP clients but perform no requests.
            adapter = factory(descriptors.get(provider_id))
            try:
                enabled = bool(getattr(adapter, "supports_streaming_input", False))
            finally:
                backend = getattr(adapter, "_provider", None)
                client = getattr(backend, "_http", None)
                if isinstance(client, httpx.Client):
                    client.close()
        assert enabled == (factory in streaming), provider_id


def test_every_non_class_registry_entry_publishes_the_class_it_builds() -> None:
    """The catalogue checks read factory metadata without constructing adapters."""
    for provider_id, entry in ADAPTERS.items():
        if not isinstance(entry, type):
            assert isinstance(getattr(entry, "adapter_class", None), type), provider_id


def test_newer_manifest_versions_are_covered_by_the_static_extensions() -> None:
    capabilities = CapabilityRegistry.from_directory(ROOT / "capabilities")
    providers = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
    versioned = set(VERSIONED)
    assert versioned <= set(ADAPTERS.values())
    assert set(VERSIONED_STREAMING) == set(STREAMING) & versioned
    for manifest in capabilities.manifests():
        if manifest.version <= 1:
            continue
        for descriptor in providers.for_capability(manifest.id):
            factory = ADAPTERS.get(descriptor.id)
            assert factory in versioned, (manifest.key, descriptor.id)


@pytest.mark.parametrize(
    "extension",
    [StreamingProviderAdapter, VersionedProviderAdapter, VersionedStreamingProviderAdapter],
)
def test_extension_protocols_cannot_be_used_for_runtime_signature_inference(
    extension: type[Any],
) -> None:
    adapter = DoclingProvider(ProviderDescriptor(
        id="docling", capabilities=["document.structure.extract"], endpoint="http://not-called"
    ))
    # The legacy check remains compatible, but is only a member-presence check.
    assert isinstance(adapter, ProviderAdapter)
    with pytest.raises(TypeError, match="runtime_checkable"):
        isinstance(adapter, extension)
