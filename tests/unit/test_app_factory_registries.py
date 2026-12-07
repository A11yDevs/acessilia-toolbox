"""Application factories preserve explicitly injected empty registries (#225)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.api.gateway_app import create_gateway_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry

KEY = "factory-registry-test-key"


@pytest.fixture(autouse=True)
def api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", KEY)


def _fallback_registry() -> ProviderRegistry:
    return ProviderRegistry([
        ProviderDescriptor(
            id="fallback-only",
            version="1.0.0",
            capabilities=["document.structure.extract"],
        )
    ])


def test_create_app_preserves_explicitly_empty_registries_without_loading_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_loads = 0
    capability_loads = 0

    def forbid_providers(path: Path) -> ProviderRegistry:
        nonlocal provider_loads
        provider_loads += 1
        return _fallback_registry()

    def forbid_capabilities(path: Path) -> CapabilityRegistry:
        nonlocal capability_loads
        capability_loads += 1
        raise AssertionError(f"unexpected capability directory load: {path}")

    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(forbid_providers))
    monkeypatch.setattr(CapabilityRegistry, "from_directory", staticmethod(forbid_capabilities))

    empty_caps = CapabilityRegistry([])
    empty_providers = ProviderRegistry([])
    app = create_app(capabilities=empty_caps, providers=empty_providers)

    assert provider_loads == 0
    assert capability_loads == 0
    assert app.state.capabilities is empty_caps
    assert app.state.providers is empty_providers
    assert len(app.state.capabilities) == 0
    assert len(app.state.providers) == 0

    with TestClient(app) as client:
        # Authentication remains enforced.
        assert client.get("/v1/providers").status_code == 401
        headers = {"Authorization": f"Bearer {KEY}"}
        assert client.get("/v1/providers", headers=headers).json() == []
        assert client.get("/v1/capabilities", headers=headers).json() == []
        vlm_health = client.get("/v1/vlm/health", headers=headers)
        assert vlm_health.status_code == 503
        assert vlm_health.json() == {"status": "unhealthy", "providers": []}


def test_create_app_nonempty_injected_providers_skip_file_loader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def record_load(path: Path) -> ProviderRegistry:
        nonlocal calls
        calls += 1
        return _fallback_registry()

    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(record_load))
    injected = ProviderRegistry([
        ProviderDescriptor(
            id="pure-text",
            version="1.0.0",
            transport="in_process",
            capabilities=["text.postprocess"],
        )
    ])

    app = create_app(capabilities=CapabilityRegistry([]), providers=injected)

    assert calls == 0
    assert app.state.providers is injected
    assert [d.id for d in app.state.providers.descriptors()] == ["pure-text"]


def test_create_app_omitted_registries_load_configured_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_paths: list[Path] = []
    capability_paths: list[Path] = []
    loaded_providers = _fallback_registry()
    loaded_caps = CapabilityRegistry([])

    def load_providers(path: Path) -> ProviderRegistry:
        provider_paths.append(path)
        return loaded_providers

    def load_caps(path: Path) -> CapabilityRegistry:
        capability_paths.append(path)
        return loaded_caps

    monkeypatch.setenv("TOOLBOX_PROVIDERS_CONFIG", "/tmp/custom-providers.yaml")
    monkeypatch.setenv("TOOLBOX_CAPABILITIES_DIR", "/tmp/custom-capabilities")
    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(load_providers))
    monkeypatch.setattr(CapabilityRegistry, "from_directory", staticmethod(load_caps))

    app = create_app()

    assert provider_paths == [Path("/tmp/custom-providers.yaml")]
    assert capability_paths == [Path("/tmp/custom-capabilities")]
    assert app.state.providers is loaded_providers
    assert app.state.capabilities is loaded_caps


def test_create_gateway_app_preserves_explicitly_empty_providers_without_loading_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def forbid_load(path: Path) -> ProviderRegistry:
        nonlocal calls
        calls += 1
        return _fallback_registry()

    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(forbid_load))
    empty = ProviderRegistry([])

    app = create_gateway_app(providers=empty)

    assert calls == 0
    assert app.state.providers is empty
    assert len(app.state.providers) == 0

    assert set(app.openapi()["paths"]) == {
        "/v1/health",
        "/v1/vlm/health",
        "/v1/vlm/chat/completions",
        "/v1/vlm/v1/chat/completions",
    }

    async def probe() -> tuple[httpx.Response, httpx.Response, httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://gateway"
        ) as client:
            health = await client.get("/v1/health")
            unauth = await client.get("/v1/vlm/health")
            vlm_health = await client.get(
                "/v1/vlm/health", headers={"Authorization": f"Bearer {KEY}"}
            )
            docs = await client.get("/v1/docs", headers={"Authorization": f"Bearer {KEY}"})
            return health, unauth, vlm_health, docs

    health, unauth, vlm_health, docs = asyncio.run(probe())
    assert health.status_code == 200
    assert unauth.status_code == 401
    assert docs.status_code == 404
    assert vlm_health.status_code == 503
    assert vlm_health.json() == {"status": "unhealthy", "providers": []}


def test_create_gateway_app_nonempty_injected_providers_preserve_identity_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def forbid_load(path: Path) -> ProviderRegistry:
        nonlocal calls
        calls += 1
        return _fallback_registry()

    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(forbid_load))

    valid = ProviderRegistry([
        ProviderDescriptor(
            id="pure-text",
            version="1.0.0",
            transport="in_process",
            capabilities=["text.postprocess"],
        )
    ])
    app = create_gateway_app(providers=valid)
    assert calls == 0
    assert app.state.providers is valid

    invalid = ProviderRegistry([
        ProviderDescriptor(
            id="pure-text",
            version="9.9.9",
            transport="in_process",
            capabilities=["text.postprocess"],
        )
    ])
    with pytest.raises(ConfigurationError, match=r"pure-text implements version 1\.0\.0"):
        create_gateway_app(providers=invalid)
    assert calls == 0


def test_create_gateway_app_omitted_providers_loads_configured_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[Path] = []
    loaded = _fallback_registry()

    def load_providers(path: Path) -> ProviderRegistry:
        seen_paths.append(path)
        return loaded

    monkeypatch.setenv("TOOLBOX_PROVIDERS_CONFIG", "/tmp/gateway-providers.yaml")
    monkeypatch.setattr(ProviderRegistry, "from_file", staticmethod(load_providers))

    app = create_gateway_app()

    assert seen_paths == [Path("/tmp/gateway-providers.yaml")]
    assert app.state.providers is loaded
