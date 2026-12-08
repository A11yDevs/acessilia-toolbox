"""Stacked PRs must run the same CI as PRs targeting develop."""

from pathlib import Path

import yaml


def test_ci_covers_pull_requests_to_any_base() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
    config = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)
    trigger = config["on"]["pull_request"]
    assert not trigger or not any(
        key in trigger for key in ("branches", "branches-ignore", "paths", "paths-ignore")
    )
    assert "tests" in config["jobs"]


def test_http_and_sdk_jobs_pin_final_core_cancellation_revision() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
    jobs = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)["jobs"]
    for name in ("sdk-output-contract", "core-durable-boundary"):
        companion = [
            step["with"]
            for step in jobs[name]["steps"]
            if step.get("with", {}).get("repository") == "A11yDevs/acessilia"
        ]
        assert len(companion) == 1
        assert companion[0]["ref"] == "00a4da21ba64c1d7abf6889633dc4a9b9d77ace8"
    boundary = jobs["core-durable-boundary"]
    assert any(
        "test_core_cancellation_boundary.py" in step.get("run", "") for step in boundary["steps"]
    )
