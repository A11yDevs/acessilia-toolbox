"""Provider descriptors, environment expansion and capability resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from acessilia_toolbox.core.errors import (
    ConfigurationError,
    ProviderNotBoundError,
    ProviderNotFoundError,
)
from acessilia_toolbox.core.provider import (
    REDACTED,
    ProviderDescriptor,
    ProviderRegistry,
    expand_env,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def descriptor(**overrides: object) -> ProviderDescriptor:
    base = {
        "id": "docling",
        "version": "1.32",
        "endpoint": "http://docling-serve:5001",
        "capabilities": ["document.structure.extract"],
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def test_provider_must_declare_a_capability() -> None:
    with pytest.raises(ValueError):
        descriptor(capabilities=[])


def test_resolve_returns_the_only_provider_for_a_capability() -> None:
    registry = ProviderRegistry([descriptor()])
    assert registry.resolve("document.structure.extract").id == "docling"


def test_resolve_refuses_to_guess_between_providers() -> None:
    """Choosing between interchangeable providers is the agent's decision."""
    registry = ProviderRegistry([descriptor(), descriptor(id="mineru")])
    with pytest.raises(ProviderNotBoundError):
        registry.resolve("document.structure.extract")

    assert registry.resolve("document.structure.extract", "mineru").id == "mineru"


def test_resolve_rejects_a_provider_that_lacks_the_capability() -> None:
    registry = ProviderRegistry([descriptor()])
    with pytest.raises(ProviderNotBoundError):
        registry.resolve("document.ocr", "docling")


def test_resolve_reports_when_no_provider_implements_the_capability() -> None:
    registry = ProviderRegistry([descriptor()])
    with pytest.raises(ProviderNotFoundError):
        registry.resolve("speech.synthesize")


def test_registry_rejects_duplicate_providers() -> None:
    registry = ProviderRegistry([descriptor()])
    with pytest.raises(ConfigurationError):
        registry.register(descriptor())


def test_public_payload_redacts_credentials() -> None:
    entry = descriptor(
        id="minio",
        capabilities=["artifact.store"],
        config={"access_key": "AKIA123", "secret_key": "s3cr3t", "bucket": "acessilia"},
    )
    payload = entry.public_payload()

    assert payload["config"]["access_key"] == REDACTED
    assert payload["config"]["secret_key"] == REDACTED
    assert payload["config"]["bucket"] == "acessilia"
    assert "s3cr3t" not in str(payload)


def test_expand_env_resolves_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCLING_SERVE_URL", "http://localhost:5001")
    assert expand_env("${DOCLING_SERVE_URL}/v1") == "http://localhost:5001/v1"
    assert expand_env({"a": ["${DOCLING_SERVE_URL}"]}) == {"a": ["http://localhost:5001"]}
    assert expand_env(600) == 600


def test_expand_env_preserves_placeholders_for_unset_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing variables are kept as-is so the registry stays loadable."""
    monkeypatch.delenv("TOOLBOX_ABSENT", raising=False)
    assert expand_env("${TOOLBOX_ABSENT}") == "${TOOLBOX_ABSENT}"
    assert expand_env({"a": ["${TOOLBOX_ABSENT}"]}) == {"a": ["${TOOLBOX_ABSENT}"]}


def test_expand_env_uses_the_inline_default_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`${VAR:-default}` keeps a provider usable without a deployment override."""
    monkeypatch.delenv("RAPIDOCR_ORIENT_URL", raising=False)
    assert (
        expand_env("${RAPIDOCR_ORIENT_URL:-http://rapidocr-orient:5006}")
        == "http://rapidocr-orient:5006"
    )


def test_expand_env_uses_the_inline_default_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `KEY=` line left in an env file keeps the default, as in the shell."""
    monkeypatch.setenv("VLM_TIMEOUT_SECONDS", "")
    assert expand_env("${VLM_TIMEOUT_SECONDS:-600}") == "600"
    assert expand_env("${VLM_TIMEOUT_SECONDS}") == ""


def test_expand_env_prefers_the_environment_over_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RAPIDOCR_ORIENT_URL", "http://localhost:5006")
    assert (
        expand_env("${RAPIDOCR_ORIENT_URL:-http://rapidocr-orient:5006}")
        == "http://localhost:5006"
    )


def test_shipped_provider_config_has_no_unresolved_default_placeholders() -> None:
    """A literal `${VAR:-default}` would reach httpx and raise UnsupportedProtocol."""
    registry = ProviderRegistry.from_file(PROJECT_ROOT / "providers-config.yaml")
    for descriptor in registry.descriptors():
        endpoint = descriptor.endpoint
        if endpoint is not None:
            assert ":-" not in endpoint, descriptor.id


def test_from_mapping_requires_a_providers_list() -> None:
    with pytest.raises(ConfigurationError):
        ProviderRegistry.from_mapping({"provider": []})


def test_from_file_reports_missing_configuration(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        ProviderRegistry.from_file(tmp_path / "absent.yaml")


def test_shipped_provider_topology_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCLING_SERVE_URL", "http://localhost:5001")
    registry = ProviderRegistry.from_file(PROJECT_ROOT / "providers-config.yaml")

    docling = registry.get("docling")
    assert docling.endpoint == "http://localhost:5001"
    assert docling.implements("document.structure.extract")


def test_shipped_config_declares_each_storage_backend_once() -> None:
    """Artifact storage is resolved by transport, not by provider id.

    ``_store_from`` picks the S3 descriptor as primary and any other transport as
    the failover, so a second S3 descriptor adds nothing but a duplicate entry in
    ``GET /providers``. A vestigial ``artifact-store`` descriptor once did exactly
    that, and it also made ``artifact.store`` look ambiguous.
    """
    registry = ProviderRegistry.from_file(PROJECT_ROOT / "providers-config.yaml")

    storage = [
        descriptor
        for descriptor in registry.descriptors()
        if descriptor.implements("artifact.store")
    ]
    transports = [descriptor.transport for descriptor in storage]

    assert len(transports) == len(set(transports)), (
        f"duplicate storage transports in providers-config.yaml: {transports}"
    )
    assert "s3" in transports, "the S3 artifact store must stay configured"
    assert "in_process" in transports, "the filesystem failover must stay configured"


@pytest.mark.parametrize(
    ("value", "served"), [(None, False), ("", False), ("false", False), ("true", True)]
)
@pytest.mark.parametrize(
    "path", ["providers-config.yaml", "deploy/providers-config.default.yaml"]
)
def test_edge_tts_is_served_only_when_the_deployment_turns_it_on(
    monkeypatch: pytest.MonkeyPatch, path: str, value: str | None, served: bool
) -> None:
    """edge-tts sends the text to Microsoft; piper-tts is always there."""
    monkeypatch.delenv("TOOLBOX_EDGE_TTS_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("TOOLBOX_EDGE_TTS_ENABLED", value)
    registry = ProviderRegistry.from_file(PROJECT_ROOT / path)
    ids = {d.id for d in registry.for_capability("audio.synthesize")}
    assert ids == ({"edge-tts", "piper-tts"} if served else {"piper-tts"})


def test_invalid_enabled_switch_is_refused() -> None:
    entry = {"id": "x", "capabilities": ["audio.synthesize"], "enabled": "maybe"}
    with pytest.raises(ConfigurationError, match="'enabled' must be true or false"):
        ProviderRegistry.from_mapping({"providers": [entry]})
