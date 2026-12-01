"""Exercise runtime output contracts in enforce mode unless a case tests rollout."""

import os

import pytest

os.environ.setdefault("TOOLBOX_OUTPUT_VALIDATION", "enforce")


@pytest.fixture(autouse=True)
def enforce_output_contracts(monkeypatch):
    monkeypatch.setenv("TOOLBOX_OUTPUT_VALIDATION", "enforce")
