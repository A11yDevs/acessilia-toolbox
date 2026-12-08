"""One real REST app with observable execution for identity and validation tests."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from tests.fixtures.execution import CAPABILITY, MANIFEST, StubProvider
from tests.fixtures.execution import PDF as PDF

HEADERS = {
    "Authorization": "Bearer operation-test",
    "X-Acessilia-Task-Id": "task-identity",
    "X-Acessilia-Operation-Id": "op-identity",
    "X-Acessilia-Attempt-Id": "attempt-1",
}
PAYLOAD = b"%PDF-identity"
ENDPOINT = f"/v1/capabilities/{CAPABILITY}:execute"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "operation-test")
    capabilities = CapabilityRegistry(
        [
            CapabilityManifest.model_validate(MANIFEST),
            CapabilityManifest.model_validate({**MANIFEST, "version": 2}),
        ]
    )
    providers = ProviderRegistry(
        [
            ProviderDescriptor(id=name, version="1.0", capabilities=[CAPABILITY])
            for name in ("stub", "other")
        ]
    )
    calls = []

    class CountingProvider(StubProvider):
        def execute(self, *args, **kwargs):
            version = kwargs.pop("capability_version", 1)
            calls.append((self.descriptor.id, version))
            return replace(super().execute(*args, **kwargs), version=self.descriptor.version)

    app = create_app(capabilities, providers)
    app.state.executor = CapabilityExecutor(capabilities, providers, CountingProvider)
    app.state.test_calls = calls
    with TestClient(app) as transport:
        yield transport


