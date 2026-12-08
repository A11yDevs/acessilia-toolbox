"""Authenticated output diagnostics and sanitized failures use the real REST path."""

from dataclasses import replace

import pytest
from tests.fixtures.operation_requests import ENDPOINT, HEADERS, PAYLOAD, PDF
from tests.fixtures.operation_requests import client as client
from tests.unit.test_executor import DictCache

from acessilia_toolbox.core.output_validation import OutputValidator

pytestmark = pytest.mark.integration
DIAGNOSTICS = "/v1/diagnostics/output-validation"
AUTH = {"Authorization": HEADERS["Authorization"]}


@pytest.mark.parametrize("mode", ["observe", "enforce"])
@pytest.mark.parametrize("source", ["fresh", "cache"])
def test_output_failures_preserve_mode_and_safe_context(client, mode, source, caplog):
    runner = client.app.state.executor
    runner._cache = cache = DictCache()
    # Inline publication is enough for this boundary; no external writes needed.
    runner._store = None
    runner.output_validation = OutputValidator(mode=mode)
    factory = runner._adapter_factory
    calls = []

    def provider(descriptor):
        adapter = factory(descriptor)
        execute = adapter.execute

        def observe(*args, **kwargs):
            calls.append(True)
            result = execute(*args, **kwargs)
            return (replace(result, document={"PRIVATE": "secret"})
                    if source == "fresh" else result)

        adapter.execute = observe
        # CountingProvider.execute() reports descriptor.version; the probe
        # read before execution (for cache identity) must agree with it.
        adapter.versions = lambda: {"provider": descriptor.version}
        return adapter

    runner._adapter_factory = provider

    def post():
        return client.post(ENDPOINT, headers=AUTH, files={"file": ("doc.pdf", PAYLOAD, PDF)},
                           data={"provider": "stub", "version": "1"})

    if source == "cache":
        assert post().status_code == 200
        entry = next(iter(cache.data.values()))
        entry["document"] = {"PRIVATE": "secret"}
    response = post()
    assert response.status_code == (200 if mode == "observe" else 502), response.text
    if mode == "observe":
        assert response.json()["document"] == {"PRIVATE": "secret"}
    else:
        assert response.json()["code"] == "provider_output_invalid"
        details = response.json()["details"]
        assert details["source"] == source and details["provider"] == "stub"
        assert details["schema"] == "artifact/structured-document@1"
        assert "PRIVATE" not in response.text and "secret" not in response.text
    assert len(calls) == 1
    assert "PRIVATE" not in caplog.text and "secret" not in caplog.text
    snapshot = client.get(DIAGNOSTICS, headers=AUTH).json()
    assert snapshot["mode"] == mode
    failures = [point for point in snapshot["points"] if point["outcome"] == "invalid"]
    assert len(failures) == 1 and failures[0]["source"] == source
    assert "PRIVATE" not in str(snapshot)


def test_output_diagnostics_require_auth_and_start_empty(client):
    assert client.get(DIAGNOSTICS).status_code == 401
    response = client.get(DIAGNOSTICS, headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {
        "mode": "enforce", "metric": "toolbox_output_validation_total", "points": [],
    }
