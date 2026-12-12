"""Dataset filenames remain data when used in raw-content and tree URLs."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.errors import (
    DatasetProviderError,
    InvalidInputError,
    ItemNotFoundError,
)
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers.dataset import DatasetAdapter
from acessilia_toolbox.providers.dataset_github import (
    DATASET_REFERENCE_REVISION,
    GitHubDatasetProvider,
)
from acessilia_toolbox.providers.dataset_huggingface import HuggingFaceDatasetProvider
from acessilia_toolbox.providers.dataset_paths import validate_repo_path

ROOT = Path(__file__).resolve().parents[2]

LITERAL_FILENAMES = [
    ("plain.pdf", b"plain.pdf"),
    ("lesson#1.pdf", b"lesson%231.pdf"),
    ("lesson?1.pdf", b"lesson%3F1.pdf"),
    ("lesson#1?.pdf", b"lesson%231%3F.pdf"),
    ("literal%2F.pdf", b"literal%252F.pdf"),
    ("report%2F%2F2026.pdf", b"report%252F%252F2026.pdf"),
    ("%2Fnotes.pdf", b"%252Fnotes.pdf"),
    ("report%5C2026.pdf", b"report%255C2026.pdf"),
    ("100%25.pdf", b"100%2525.pdf"),
    ("a b.pdf", b"a%20b.pdf"),
    ("álgebra.pdf", b"%C3%A1lgebra.pdf"),
]

REJECTED_REPO_PATHS = [
    "",
    "/",
    "/absolute/path.pdf",
    ".",
    "..",
    "../escape.pdf",
    "dev/../escape.pdf",
    "dev/./x.pdf",
    "dev/..%2Fescape.pdf",
    "dev/%2e%2e/escape.pdf",
    "dev/%252e%252e/escape.pdf",
    "dev/%2e/x.pdf",
    "dev/..%5Cescape.pdf",
    "dev/%2e%2e%5Cescape.pdf",
    "dev/%252e%252e%255Cescape.pdf",
    "dev/file%2F..",
    "dev/file%2F.",
    "%2Fetc/passwd",
    "%252Fetc/passwd",
    "%5Cserver/share",
    "dev\\windows.pdf",
    "dev/null\x00byte.pdf",
    "dev/null%00byte.pdf",
    "dev/null%2500byte.pdf",
    "dev//double.pdf",
    "dev/trailing/",
]

# Inputs rejected by _list_dir even after internal slash normalization.
REJECTED_LIST_DIR_PATHS = [
    ".",
    "..",
    "../escape",
    "dev/../escape",
    "dev/./sub",
    "dev/..%2Fescape",
    "dev/%252e%252e/escape",
    "dev/%2e%2e%5Cescape",
    "%2Fetc/passwd",
    "%5Cserver/share",
    "dev\\windows",
    "dev/null\x00byte",
    "dev/null%00byte",
    "dev/null%2500byte",
]


@pytest.mark.parametrize(("filename", "_raw"), LITERAL_FILENAMES)
def test_validate_repo_path_accepts_literal_non_traversal_names(
    filename: str, _raw: bytes
) -> None:
    path = f"dev/{filename}"
    assert validate_repo_path(path, "artifact_path") == path


@pytest.mark.parametrize("bad_value", REJECTED_REPO_PATHS)
def test_validate_repo_path_rejects_traversal_and_malformed_paths(bad_value: str) -> None:
    with pytest.raises(InvalidInputError):
        validate_repo_path(bad_value, "artifact_path")


@pytest.mark.parametrize(("filename", "expected_raw"), LITERAL_FILENAMES)
def test_github_artifact_path_is_encoded_without_changing_filename(
    filename: str, expected_raw: bytes
) -> None:
    path = f"input/{filename}"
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
    assert seen[0].path == f"/A11yDevs/acessilia-dataset/{DATASET_REFERENCE_REVISION}/" + path
    prefix = f"/A11yDevs/acessilia-dataset/{DATASET_REFERENCE_REVISION}/input/".encode()
    assert seen[0].raw_path == prefix + expected_raw
    assert not seen[0].query
    assert not seen[0].fragment


@pytest.mark.parametrize(("filename", "expected_raw"), LITERAL_FILENAMES)
def test_huggingface_artifact_path_is_encoded_without_changing_filename(
    filename: str, expected_raw: bytes
) -> None:
    path = f"dev/{filename}"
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
        b"/datasets/2077AIDataFoundation/DrDocBench/resolve/main/dev/" + expected_raw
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


def test_huggingface_list_dir_preserves_root_normalization_and_error_policy() -> None:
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
        assert provider._list_dir("org/repo", "main", "/") == ["dev"]
        assert provider._list_dir("org/repo", "main", "/dev//sub/") == ["dev"]
        assert provider._list_dir("org/repo", "main", "missing") == []
        with pytest.raises(DatasetProviderError):
            provider._list_dir("org/repo", "main", "broken")
        with pytest.raises(ItemNotFoundError):
            provider.get_artifact("dr-docbench", "dev/missing")
        with pytest.raises(DatasetProviderError):
            provider.get_artifact("dr-docbench", "dev/broken")
    finally:
        provider._http.close()

    assert seen[0].raw_path == b"/api/datasets/org/repo/tree/main"
    assert seen[1].raw_path == b"/api/datasets/org/repo/tree/main"
    assert seen[2].raw_path == b"/api/datasets/org/repo/tree/main/dev/sub"
    for url in seen:
        assert not url.query
        assert not url.fragment


@pytest.mark.parametrize("source", ["github", "huggingface"])
@pytest.mark.parametrize("bad_value", REJECTED_REPO_PATHS)
def test_dataset_providers_reject_invalid_paths_and_revisions_without_requests(
    source: str, bad_value: str
) -> None:
    dataset_id = "acessilia-dataset" if source == "github" else "dr-docbench"
    cls = GitHubDatasetProvider if source == "github" else HuggingFaceDatasetProvider
    provider = cls(
        ProviderDescriptor(id=f"dataset-{source}", capabilities=["dataset.get_artifact"])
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
            provider.get_artifact(dataset_id, bad_value)
        with pytest.raises(InvalidInputError):
            provider.get_artifact(dataset_id, "dev/ok.pdf", revision=bad_value)
        with pytest.raises(InvalidInputError):
            provider.describe(dataset_id, revision=bad_value)
        if isinstance(provider, HuggingFaceDatasetProvider):
            with pytest.raises(InvalidInputError):
                provider._list_dir("org/repo", bad_value, "dev")
    finally:
        provider._http.close()

    assert not called


@pytest.mark.parametrize("bad_dir", REJECTED_LIST_DIR_PATHS)
def test_huggingface_list_dir_rejects_invalid_directory_paths_without_requests(
    bad_dir: str,
) -> None:
    provider = HuggingFaceDatasetProvider(
        ProviderDescriptor(id="dataset-huggingface", capabilities=["dataset.list_items"])
    )
    provider._http.close()
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=[])

    provider._http = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    try:
        with pytest.raises(InvalidInputError):
            provider._list_dir("org/repo", "main", bad_dir)
    finally:
        provider._http.close()

    assert not called


def test_huggingface_rest_routes_preserve_literal_filenames_and_reject_traversal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "dataset-rest-key")
    descriptor = ProviderDescriptor(
        id="dataset-huggingface",
        version="1.0.0",
        transport="in_process",
        capabilities=["dataset.list", "dataset.describe", "dataset.get_artifact"],
    )
    seen: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})

    provider = HuggingFaceDatasetProvider(descriptor)
    provider._http.close()
    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    adapter = DatasetAdapter(descriptor, provider)

    monkeypatch.setattr("acessilia_toolbox.api.app.create_adapter", lambda _d: adapter)
    app = create_app(
        capabilities=CapabilityRegistry.from_directory(ROOT / "capabilities"),
        providers=ProviderRegistry([descriptor]),
    )
    headers = {"Authorization": "Bearer dataset-rest-key"}

    try:
        with TestClient(app, headers=headers) as client:
            ok = client.get(
                "/v1/datasets/dr-docbench/splits/dev/items/doc1/artifacts/dev/lesson%231%3F.pdf"
            )
            assert ok.status_code == 200
            assert ok.content == b"%PDF-1.7"
            assert len(seen) == 1
            assert seen[0].url.raw_path == (
                b"/datasets/2077AIDataFoundation/DrDocBench/resolve/main/dev/lesson%231%3F.pdf"
            )
            assert not seen[0].url.query
            assert not seen[0].url.fragment

            bad_describe = client.get("/v1/datasets/dr-docbench", params={"revision": "../other"})
            assert bad_describe.status_code == 400
            assert bad_describe.json()["code"] == "invalid_input"

            empty_rev = client.get("/v1/datasets/dr-docbench", params={"revision": ""})
            assert empty_rev.status_code == 400
            assert empty_rev.json()["code"] == "invalid_input"

            bad_artifact = client.get(
                "/v1/datasets/dr-docbench/splits/dev/items/doc1/artifacts/dev/..%252Fescape.pdf"
            )
            assert bad_artifact.status_code == 400
            assert bad_artifact.json()["code"] == "invalid_input"

            # No upstream request was issued for any rejected call.
            assert len(seen) == 1
    finally:
        provider._http.close()
