"""Dataset filenames remain data when used in raw-content and tree URLs."""

from __future__ import annotations

import httpx
import pytest

from acessilia_toolbox.core.errors import (
    DatasetProviderError,
    InvalidInputError,
    ItemNotFoundError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers.dataset_github import GitHubDatasetProvider
from acessilia_toolbox.providers.dataset_huggingface import HuggingFaceDatasetProvider


@pytest.mark.parametrize(
    "path",
    [
        "input/plain.pdf",
        "input/lesson#1.pdf",
        "input/lesson?1.pdf",
        "input/literal%2F.pdf",
        "input/a b.pdf",
        "input/álgebra.pdf",
    ],
)
def test_github_artifact_path_is_encoded_without_changing_filename(path: str) -> None:
    provider = GitHubDatasetProvider(
        ProviderDescriptor(id="dataset-github", capabilities=["dataset.get_artifact"])
    )
    provider._http.close()
    seen: list[httpx.URL] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, content=b"fixture")

    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    try:
        assert provider.get_artifact("acessilia-dataset", path)[0] == b"fixture"
    finally:
        provider._http.close()
    assert seen[0].path == "/A11yDevs/acessilia-dataset/main/" + path
    assert not seen[0].query
    assert not seen[0].fragment


@pytest.mark.parametrize(
    ("path", "expected_raw_suffix"),
    [
        ("dev/plain.pdf", b"/dev/plain.pdf"),
        ("dev/lesson#1.pdf", b"/dev/lesson%231.pdf"),
        ("dev/lesson?1.pdf", b"/dev/lesson%3F1.pdf"),
        ("dev/lesson#1?.pdf", b"/dev/lesson%231%3F.pdf"),
        ("dev/literal%2F.pdf", b"/dev/literal%252F.pdf"),
        ("dev/100%25.pdf", b"/dev/100%2525.pdf"),
        ("dev/a b.pdf", b"/dev/a%20b.pdf"),
        ("dev/álgebra.pdf", b"/dev/%C3%A1lgebra.pdf"),
    ],
)
def test_huggingface_artifact_path_is_encoded_without_changing_filename(
    path: str, expected_raw_suffix: bytes
) -> None:
    provider = HuggingFaceDatasetProvider(
        ProviderDescriptor(id="dataset-huggingface", capabilities=["dataset.get_artifact"])
    )
    provider._http.close()
    seen: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"fixture", headers={"content-type": "application/pdf"})

    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    try:
        content, media_type = provider.get_artifact("dr-docbench", path)
    finally:
        provider._http.close()

    assert content == b"fixture"
    assert media_type == "application/pdf"
    url = seen[0].url
    assert url.path == "/datasets/2077AIDataFoundation/DrDocBench/resolve/main/" + path
    assert url.raw_path == (
        b"/datasets/2077AIDataFoundation/DrDocBench/resolve/main" + expected_raw_suffix
    )
    assert not url.query
    assert not url.fragment


@pytest.mark.parametrize(
    ("revision", "expected_raw_rev"),
    [
        ("main", b"main"),
        ("release/0.2.0", b"release%2F0.2.0"),
        ("v1#rc?1", b"v1%23rc%3F1"),
        ("rev%20name", b"rev%2520name"),
        ("branch espaço/versão", b"branch%20espa%C3%A7o%2Fvers%C3%A3o"),
    ],
)
def test_huggingface_revision_is_single_segment_encoded_in_resolve_and_tree_urls(
    revision: str, expected_raw_rev: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf-secret-token")
    provider = HuggingFaceDatasetProvider(
        ProviderDescriptor(id="dataset-huggingface", capabilities=["dataset.get_artifact"])
    )
    provider._http.close()
    seen: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "/tree/" in request.url.path:
            return httpx.Response(200, json=[{"path": "dev/Art & Design #1?/doc"}])
        return httpx.Response(200, content=b"fixture")

    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    try:
        data, _ = provider.get_artifact("dr-docbench", "dev/lesson#1?.pdf", revision=revision)
        entries = provider._list_dir(
            "2077AIDataFoundation/DrDocBench", revision, "dev/Art & Design #1?/"
        )
    finally:
        provider._http.close()

    assert data == b"fixture"
    assert entries == ["doc"]

    resolve_req, tree_req = seen
    assert resolve_req.headers["Authorization"] == "Bearer hf-secret-token"
    assert resolve_req.url.raw_path == (
        b"/datasets/2077AIDataFoundation/DrDocBench/resolve/"
        + expected_raw_rev
        + b"/dev/lesson%231%3F.pdf"
    )
    assert not resolve_req.url.query
    assert not resolve_req.url.fragment

    assert tree_req.headers["Authorization"] == "Bearer hf-secret-token"
    assert tree_req.url.raw_path == (
        b"/api/datasets/2077AIDataFoundation/DrDocBench/tree/"
        + expected_raw_rev
        + b"/dev/Art%20%26%20Design%20%231%3F"
    )
    assert not tree_req.url.query
    assert not tree_req.url.fragment


def test_huggingface_list_dir_preserves_root_and_error_policy() -> None:
    provider = HuggingFaceDatasetProvider(
        ProviderDescriptor(id="dataset-huggingface", capabilities=["dataset.list_items"])
    )
    provider._http.close()
    seen: list[httpx.URL] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.path.endswith("/missing"):
            return httpx.Response(404)
        if request.url.path.endswith("/broken"):
            return httpx.Response(502)
        return httpx.Response(200, json=[{"path": "dev"}])

    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    try:
        assert provider._list_dir("org/repo", "main", "") == ["dev"]
        assert provider._list_dir("org/repo", "main", "missing") == []
        with pytest.raises(ItemNotFoundError):
            provider.get_artifact("dr-docbench", "dev/missing")
        with pytest.raises(DatasetProviderError):
            provider.get_artifact("dr-docbench", "dev/broken")
    finally:
        provider._http.close()

    assert seen[0].raw_path == b"/api/datasets/org/repo/tree/main"
    assert not seen[0].query
    assert not seen[0].fragment


@pytest.mark.parametrize(
    "bad_value",
    [
        "",
        "/absolute/path.pdf",
        "../escape.pdf",
        "dev/../escape.pdf",
        "dev/..%2Fescape.pdf",
        "dev/%2e%2e/escape.pdf",
        "dev\\windows.pdf",
        "dev/null\x00byte.pdf",
        "dev//double.pdf",
    ],
)
def test_huggingface_rejects_traversal_before_sending_requests(bad_value: str) -> None:
    provider = HuggingFaceDatasetProvider(
        ProviderDescriptor(id="dataset-huggingface", capabilities=["dataset.get_artifact"])
    )
    provider._http.close()
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"should-not-happen")

    provider._http = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    try:
        with pytest.raises(InvalidInputError):
            provider.get_artifact("dr-docbench", bad_value)
        if bad_value:
            with pytest.raises(InvalidInputError):
                provider.get_artifact("dr-docbench", "dev/ok.pdf", revision=bad_value)
            with pytest.raises(InvalidInputError):
                provider._list_dir("org/repo", bad_value, "dev")
    finally:
        provider._http.close()

    assert not called
