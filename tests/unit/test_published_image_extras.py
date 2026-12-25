"""The published image carries the client library of the default MP3 provider.

``deploy/providers-config.default.yaml`` offers ``edge-tts`` in process and the Core asks
for it by default; an image without the ``audio`` extra answers every MP3 request with
"edge-tts is not installed".
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/delivery.yml",
        ".github/workflows/release.yml",
        "docker-compose.yml",
    ],
)
def test_every_image_build_installs_the_audio_extra(path: str) -> None:
    builds = re.findall(
        r"TOOLBOX_EXTRAS[=:]\s*[\"']?([\w,-]+)", (ROOT / path).read_text(encoding="utf-8")
    )
    assert builds
    assert all("audio" in extras.split(",") for extras in builds), builds
