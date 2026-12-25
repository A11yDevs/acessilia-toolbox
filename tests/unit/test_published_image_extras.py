"""The published image carries the client library of the default MP3 provider.

``deploy/providers-config.default.yaml`` offers ``edge-tts`` in process and the Core asks
for it by default; an image without the ``audio`` extra answers every MP3 request with
"edge-tts is not installed".
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _read(path: str) -> Any:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


def _extras(text: str) -> str | None:
    match = re.search(r"TOOLBOX_EXTRAS=([\w,-]+)", text)
    return match and match[1]


def _image_builds(path: str) -> list[str | None]:
    """The extras of each step that builds the Toolbox image, None for a step without them."""
    steps = [step for job in _read(path)["jobs"].values() for step in job.get("steps", [])]
    builds = [
        _extras(step["with"].get("build-args", ""))
        for step in steps
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    return builds + [
        _extras(step["run"]) for step in steps if "docker build " in step.get("run", "")
    ]


@pytest.mark.parametrize(("workflow", "builds"), [("ci", 1), ("delivery", 2), ("release", 2)])
def test_every_workflow_build_installs_the_audio_extra(workflow: str, builds: int) -> None:
    extras = _image_builds(f".github/workflows/{workflow}.yml")
    assert len(extras) == builds
    assert all(names and "audio" in names.split(",") for names in extras), extras


def test_the_local_compose_build_installs_the_audio_extra() -> None:
    args = _read("docker-compose.yml")["services"]["toolbox"]["build"]["args"]
    assert "audio" in args["TOOLBOX_EXTRAS"].split(",")
