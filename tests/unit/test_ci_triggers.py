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
