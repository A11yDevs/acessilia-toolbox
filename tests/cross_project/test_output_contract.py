"""Real Toolbox HTTP -> isolated SDK, with invalid provider and cached output."""

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.fixtures.http_server import toolbox_server
from tests.unit.test_executor import DictCache

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.output_validation import OutputValidator
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry

pytestmark = [pytest.mark.e2e, pytest.mark.skipif(
    not os.getenv("ACESSILIA_SDK_PYTHON"), reason="requires an isolated SDK environment",
)]
KEY = "output-contract-test"
VALID = {"items": [{"text": "PRIVATE OCR text", "label": "paragraph", "confidence": 1,
                    "page": 1, "bbox": [0, 0, 1, 1]}],
         "item_count": 1, "full_text": "PRIVATE OCR text", "language": "en"}

SDK_CHECK = """
import asyncio, json, sys
from acessilia_sdk.toolbox import (
    ToolboxCapabilityClient, ToolboxEndpoint, ToolboxProviderOutputInvalid,
)

class Client(ToolboxCapabilityClient):
    provider_key = 'toolbox_ocr_provider'

async def main():
    first, second, expected = sys.argv[1:]
    failovers = []
    client = Client(
        endpoints=(ToolboxEndpoint(first, 'output-contract-test'),
                   ToolboxEndpoint(second, 'output-contract-test')),
        retries=3, retry_backoff_seconds=0,
        on_failover=lambda endpoint, error: failovers.append(endpoint.base_url),
    )
    try:
        try:
            _, result = await client._execute_on(
                'document.ocr', upload=('page.png', b'png', 'image/png'),
            )
            assert expected == 'success'
            assert result['document']['items'][0]['text'] == 'PRIVATE OCR text'
            outcome = 'success'
        except ToolboxProviderOutputInvalid as error:
            assert expected == 'invalid'
            assert 'PRIVATE' not in str(error)
            outcome = 'invalid'
        assert failovers == []
        print(json.dumps({'outcome': outcome, 'failovers': failovers}))
    finally:
        await client.close()

asyncio.run(main())
"""


class Provider:
    def __init__(self, *, invalid):
        self.invalid = invalid
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        document = json.loads(json.dumps(VALID))
        if self.invalid:
            document["items"][0]["bbox"] = []
        now = datetime.now(UTC)
        return ExtractionResult(document=document, backend="docling-ocr", version="1.37.0",
                                started_at=now, completed_at=now, duration_ms=1)

    def versions(self):
        return {"provider": "1.37.0"}


def app_for(provider):
    app = create_app(
        CapabilityRegistry.from_directory(Path("capabilities")),
        ProviderRegistry([ProviderDescriptor(id="docling-ocr", version="1.37.0",
                                            capabilities=["document.ocr"])]),
        cache=DictCache(),
    )
    app.state.executor._adapter_factory = lambda _: provider
    app.state.executor.output_validation = OutputValidator(mode="enforce")
    return app


@pytest.mark.parametrize("source", ["fresh", "cache", "valid"])
def test_invalid_output_stops_before_retry_or_a_healthy_secondary(monkeypatch, source):
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", KEY)
    provider = Provider(invalid=source == "fresh")
    backup = Provider(invalid=False)
    primary, secondary = app_for(provider), app_for(backup)
    if source == "cache":
        runner = primary.state.executor
        first = runner.execute("document.ocr", b"png", filename="page.png", media_type="image/png",
                               provider_id="docling-ocr", capability_version=1)
        runner._cache.data[first.provenance.cache_key]["document"]["items"][0]["bbox"] = []
    env = dict(os.environ)
    # Local-only source override; CI installs the immutable companion SDK wheel.
    if path := env.get("ACESSILIA_SDK_PYTHONPATH"):
        env["PYTHONPATH"] = path
    else:
        env.pop("PYTHONPATH", None)
    with toolbox_server(primary) as first_url, toolbox_server(secondary) as second_url:
        completed = subprocess.run(
            [os.environ["ACESSILIA_SDK_PYTHON"], "-c", SDK_CHECK, first_url, second_url,
             "success" if source == "valid" else "invalid"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["failovers"] == []
    assert provider.calls == 1 and backup.calls == 0
