"""Six RV-07 scenarios using final Core processes and real Toolbox TCP servers."""

import json
import subprocess

import pytest
from tests.cross_project.test_core_durable_boundary import pytestmark as pytestmark
from tests.cross_project.test_core_durable_boundary import server as server
from tests.integration.test_durable_http_process import docker

SCENARIOS = ("isolation", "swap", "correlation", "inconclusive", "positive", "restart")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_final_core_cancellation_over_real_tcp(server, scenario):
    try:
        output = docker(
            "exec",
            "-e",
            "PYTHONPATH=/tmp/core-http-deps:/core/libs/sdk/src:/core/libs/core/src:"
            "/core/libs/docstruct/src:/core:/workspace/src:/workspace",
            server.container,
            "python",
            "/workspace/tests/fixtures/cancellation_boundary_client.py",
            scenario,
        )
    except subprocess.CalledProcessError as exc:
        pytest.fail(exc.output)
    result = json.loads(output.strip().splitlines()[-1])
    assert result["scenario"] == scenario
    assert result["passed"] is True
    print(json.dumps(result))
