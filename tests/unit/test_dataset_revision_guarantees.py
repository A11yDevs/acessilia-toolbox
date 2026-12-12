"""Moving revisions obey adapter TTLs without acquiring executor guarantees."""

from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import dataset as module
from acessilia_toolbox.providers.dataset import DatasetAdapter
from acessilia_toolbox.providers.dataset_github import GitHubDatasetProvider
from acessilia_toolbox.providers.dataset_huggingface import HuggingFaceDatasetProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore

GITHUB_COMMITS = {1: "a" * 40, 2: "b" * 40}


@pytest.fixture(params=["github", "huggingface"])
def remote(request):
    generation = [1]
    seen = []

    def serve(call):
        seen.append(call.url)
        path = call.url.path
        if request.param == "github":
            if call.url.host == "api.github.com":
                assert path == "/repos/A11yDevs/acessilia-dataset/commits/main"
                return httpx.Response(200, json={"sha": GITHUB_COMMITS[generation[0]]})
            assert call.url.host == "raw.githubusercontent.com"
            _, _, sha, file = path.lstrip("/").split("/", 3)
            size = next(size for size, commit in GITHUB_COMMITS.items() if commit == sha)
            if file == "input/manifest.csv":
                rows = "id,original_filename,format\n" + "".join(
                    f"{i:03d},{i:03d}.pdf,pdf\n" for i in range(1, size + 1)
                )
                return httpx.Response(200, text=rows)
            if file.startswith("input/") and file.endswith(".pdf"):
                return httpx.Response(
                    200, content=f"generation-{size}".encode(),
                    headers={"content-type": "application/pdf"},
                )
            return httpx.Response(404)
        if "/tree/" in path:
            if path.endswith("/dev"):
                names = ["subject"]
            elif path.endswith("/dev/subject"):
                names = ["document"]
            elif path.endswith("/dev/subject/document/images"):
                names = [f"page_{i}.jpg" for i in range(generation[0])]
            else:
                names = []
            return httpx.Response(200, json=[{"path": f"{path}/{name}"} for name in names])
        return httpx.Response(200, content=f"generation-{generation[0]}".encode(),
                              headers={"content-type": "application/octet-stream"})

    descriptor = ProviderDescriptor(
        id=f"dataset-{request.param}",
        config={"default_revision": GITHUB_COMMITS[1]} if request.param == "github" else {},
    )
    factory = GitHubDatasetProvider if request.param == "github" else HuggingFaceDatasetProvider
    provider = factory(descriptor)
    provider._http.close()
    provider._http = httpx.Client(transport=httpx.MockTransport(serve))
    dataset_id, split = (("acessilia-dataset", "input") if request.param == "github" else
                         ("dr-docbench", "dev"))
    try:
        yield provider, descriptor, dataset_id, split, generation, seen
    finally:
        provider._http.close()


def executor_for(provider, descriptor, capability, *, store=None, mirror=False):
    descriptor.capabilities = [capability]
    descriptor.config["mirror"] = mirror
    entries = {}
    adapter_cache = Mock(get=entries.get, put=entries.__setitem__)
    adapter = DatasetAdapter(descriptor, provider, cache=adapter_cache, store=store)
    execution_cache = Mock()
    execution_cache.get.side_effect = AssertionError("dataset queries must not read executor cache")
    execution_cache.put.side_effect = AssertionError(
        "dataset queries must not write executor cache"
    )
    executor = CapabilityExecutor(
        CapabilityRegistry.from_directory(Path("capabilities")),
        ProviderRegistry([descriptor]), lambda _: adapter, cache=execution_cache,
    )
    return executor, execution_cache


def query(executor, capability, parameters, *, no_cache=False):
    return executor.execute(capability, b"{}", filename="query.json", media_type="application/json",
                            parameters=parameters, no_cache=no_cache)


@pytest.mark.parametrize("revision", [None, "main"], ids=["default", "moving-branch"])
@pytest.mark.parametrize("capability", ["dataset.list_splits", "dataset.list_items"])
def test_remote_listing_changes_after_metadata_ttl_but_not_on_no_cache(
    remote, monkeypatch, revision, capability,
):
    provider, descriptor, dataset_id, split, generation, seen = remote
    clock = [1000.0]
    monkeypatch.setattr(module, "time", lambda: clock[0])
    executor, execution_cache = executor_for(provider, descriptor, capability)
    parameters = {"dataset_id": dataset_id, "split": split, "revision": revision}
    first = query(executor, capability, parameters)
    reads = len(seen)
    generation[0] = 2
    retained = query(executor, capability, parameters, no_cache=True)
    retained_reads = len(seen)
    clock[0] += module._META_TTL + 1
    current = query(executor, capability, parameters)
    if descriptor.id == "dataset-github":
        # The adapter keys cache entries by the resolved commit. A branch
        # move selects a new snapshot immediately; a pinned default is fixed.
        expected = 2 if revision else 1
        assert retained.document == current.document
        expected_commits = {GITHUB_COMMITS[1], GITHUB_COMMITS[expected]}
        assert {
            url.path.split("/")[3]
            for url in seen if url.host == "raw.githubusercontent.com"
        } == expected_commits
    else:
        # Hugging Face keeps its existing TTL for mutable revision lookups.
        expected = 2
        assert retained.document == first.document
        assert retained_reads == reads
        assert len(seen) > retained_reads
    if capability == "dataset.list_splits":
        assert first.document[0]["item_count"] == 1
        assert current.document[0]["item_count"] == expected
    else:
        assert len(first.document) == 1 and len(current.document) == expected
    assert not any(result.provenance.cache_hit for result in (first, retained, current))
    execution_cache.get.assert_not_called()
    execution_cache.put.assert_not_called()


@pytest.mark.parametrize("revision", [None, "main"], ids=["default", "moving-branch"])
@pytest.mark.parametrize("mirror", [False, True])
def test_artifact_bytes_follow_optional_mirror_ttl_without_executor_reuse(
    remote, tmp_path, monkeypatch, revision, mirror,
):
    provider, descriptor, dataset_id, split, generation, seen = remote
    clock = [1000.0]
    monkeypatch.setattr(module, "time", lambda: clock[0])
    executor, execution_cache = executor_for(
        provider, descriptor, "dataset.get_artifact",
        store=FilesystemArtifactStore(tmp_path), mirror=mirror,
    )
    parameters = {"dataset_id": dataset_id, "artifact_path": f"{split}/same.pdf",
                  "revision": revision}
    first = query(executor, "dataset.get_artifact", parameters)
    generation[0] = 2
    next_result = query(executor, "dataset.get_artifact", parameters, no_cache=True)
    assert bytes.fromhex(first.document["payload"]) == b"generation-1"
    github = descriptor.id == "dataset-github"
    reads = [url for url in seen if url.host != "api.github.com"]
    expected_next = b"generation-1" if mirror else b"generation-2"
    if github:
        expected_next = b"generation-2" if revision else b"generation-1"
        expected_commit = GITHUB_COMMITS[2 if revision else 1]
        assert next_result.document["revision"] == expected_commit
        assert next_result.document["requested_revision"] == (revision or expected_commit)
    assert bytes.fromhex(next_result.document["payload"]) == expected_next
    assert len(reads) == (1 if mirror and not (github and revision) else 2)
    clock[0] += module._ARTIFACT_TTL + 1
    current = query(executor, "dataset.get_artifact", parameters)
    expected_current = b"generation-1" if github and not revision else b"generation-2"
    assert bytes.fromhex(current.document["payload"]) == expected_current
    assert len([url for url in seen if url.host != "api.github.com"]) == len(reads) + 1
    assert not any(result.provenance.cache_hit for result in (first, next_result, current))
    execution_cache.get.assert_not_called()
    execution_cache.put.assert_not_called()


def test_local_discovery_is_stable_without_remote_reads(remote):
    provider, descriptor, dataset_id, _, generation, seen = remote
    before = (provider.list_datasets(), provider.describe(dataset_id, "main"))
    generation[0] = 2
    assert (provider.list_datasets(), provider.describe(dataset_id, "main")) == before
    executor, execution_cache = executor_for(provider, descriptor, "dataset.describe")
    result = query(executor, "dataset.describe", {"dataset_id": dataset_id, "revision": "main"})
    assert result.document == before[1].model_dump(mode="json")
    assert seen == []
    execution_cache.get.assert_not_called()
    execution_cache.put.assert_not_called()
    registry = CapabilityRegistry.from_directory(Path("capabilities"))
    assert registry.get("dataset.list").execution.deterministic
    assert registry.get("dataset.describe").execution.deterministic
