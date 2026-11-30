"""Provider versions agree with the manifests and adapters, or nothing starts (#190)."""

from __future__ import annotations

from pathlib import Path

import pytest

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.catalogue import _satisfies, catalogue_violations, check_catalogue
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderRegistry
from acessilia_toolbox.providers.docstruct_text import (
    DocstructRepetitionProvider,
    DocstructTextProvider,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = [
    ROOT / "providers-config.yaml",
    *sorted((ROOT / "deploy").glob("providers-config*.yaml")),
]


def capabilities() -> CapabilityRegistry:
    return CapabilityRegistry.from_directory(ROOT / "capabilities")


def providers(**versions: str) -> ProviderRegistry:
    registry = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
    return ProviderRegistry(
        [
            descriptor.model_copy(update={"version": versions[descriptor.id]})
            if descriptor.id in versions
            else descriptor
            for descriptor in registry.descriptors()
        ]
    )


@pytest.mark.parametrize("config", CONFIGS, ids=lambda path: path.name)
def test_every_published_configuration_is_consistent(config: Path) -> None:
    assert catalogue_violations(capabilities(), ProviderRegistry.from_file(config)) == []


def test_a_provider_below_the_manifest_minimum_never_starts(monkeypatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "catalogue-test-key")
    registry = providers(**{"docstruct-repetition": "0.9.0"})

    assert any(
        "requires docstruct-repetition 1.0.0+, configured 0.9.0" in item
        for item in catalogue_violations(capabilities(), registry)
    )
    with pytest.raises(ConfigurationError, match="docstruct-repetition"):
        create_app(capabilities(), registry)


def test_a_provider_must_be_the_version_its_adapter_implements() -> None:
    """``1.1.0`` satisfies ``1.0.0+``, but the adapter implements 1.0.0 and
    would report it in the provenance."""
    registry = providers(**{"docstruct-text": "1.1.0"})

    assert catalogue_violations(capabilities(), registry) == [
        "docstruct-text implements version 1.0.0, configured 1.1.0"
    ]
    with pytest.raises(ConfigurationError):
        check_catalogue(capabilities(), registry)
    with pytest.raises(ConfigurationError, match=r"implements version 1\.0\.0"):
        DocstructTextProvider(registry.get("docstruct-text"))
    assert DocstructRepetitionProvider(registry.get("docstruct-repetition"))


def test_an_unregistered_provider_is_not_checked() -> None:
    registry = ProviderRegistry(
        [item for item in providers().descriptors() if item.id != "docstruct-repetition"]
    )

    assert catalogue_violations(capabilities(), registry) == []


@pytest.mark.parametrize(
    ("configured", "constraint", "expected"),
    [
        ("1.0.0", "1.0.0+", True),
        ("1.37.0", "1.32+", True),
        ("1.1", "1.0+", True),
        ("1.0", "1.0.0+", True),
        ("0.9.9", "1.0+", False),
        ("1.0.0", "1.0.0", True),
        ("1.0.1", "1.0.0", False),
        ("unknown", "1.0+", False),
    ],
)
def test_version_constraints(configured: str, constraint: str, expected: bool) -> None:
    assert _satisfies(configured, constraint) is expected
