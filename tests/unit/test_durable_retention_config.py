"""Retention windows are configurable Toolbox-local pilot parameters (#322 step 3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from acessilia_toolbox.core.durable_operations_policy import DurableStoreConfig
from acessilia_toolbox.core.errors import ConfigurationError


def _config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> DurableStoreConfig:
    monkeypatch.setenv("TOOLBOX_DURABLE_OPERATIONS_DB", str(tmp_path / "ops.sqlite3"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = DurableStoreConfig.from_env()
    assert config is not None
    return config


def test_pilot_defaults_are_7d_results_and_7d_markers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("TOOLBOX_DURABLE_RESULT_TTL_SECONDS", "TOOLBOX_DURABLE_MARKER_TTL_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    retention = _config(monkeypatch, tmp_path).retention
    assert retention.result_ttl_s == 7 * 24 * 3600
    assert retention.marker_ttl_s >= retention.result_ttl_s


def test_windows_are_overridable_and_marker_never_shorter_than_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    retention = _config(
        monkeypatch,
        tmp_path,
        TOOLBOX_DURABLE_RESULT_TTL_SECONDS="60",
        TOOLBOX_DURABLE_MARKER_TTL_SECONDS="120",
    ).retention
    assert (retention.result_ttl_s, retention.marker_ttl_s) == (60.0, 120.0)
    with pytest.raises(ConfigurationError):
        _config(
            monkeypatch,
            tmp_path,
            TOOLBOX_DURABLE_RESULT_TTL_SECONDS="120",
            TOOLBOX_DURABLE_MARKER_TTL_SECONDS="60",
        )
