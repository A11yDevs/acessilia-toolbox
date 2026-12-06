"""Deterministic real-process REST fixture; no SQLite guard mocks or pytest imports."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers.storage import FilesystemArtifactStore
from tests.fixtures.execution import CAPABILITY, MANIFEST, StubProvider


def create_test_app():
    directory = Path(os.environ["DURABLE_HTTP_STATE"])
    capabilities = CapabilityRegistry([CapabilityManifest.model_validate(MANIFEST)])
    providers = ProviderRegistry(
        [ProviderDescriptor(id="stub", version="1.0", capabilities=[CAPABILITY])]
    )

    class Provider(StubProvider):
        def execute(self, *args, **kwargs):
            with (directory / "calls").open("a") as stream:
                stream.write("executed\n")
            parameters = kwargs.get("parameters") or {}
            if parameters.get("blocked"):
                (directory / "entered").touch()
                deadline = time.monotonic() + 45
                while not (directory / "release").exists():
                    if time.monotonic() > deadline:
                        raise RuntimeError("HTTP fixture gate timed out")
                    time.sleep(0.05)
            result = super().execute(*args, **kwargs)
            return (
                replace(result, document={"invalid": True}) if parameters.get("invalid") else result
            )

    artifacts = FilesystemArtifactStore(directory / "artifacts")
    app = create_app(capabilities, providers, store=artifacts)
    app.state.executor = CapabilityExecutor(capabilities, providers, Provider, store=artifacts)

    class ForbiddenRegistry:
        def __getattr__(self, name):
            raise AssertionError(f"durable REST consulted volatile registry: {name}")

    app.state.operations = ForbiddenRegistry()
    return app
