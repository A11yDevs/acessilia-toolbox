"""Moving revisions obey adapter TTLs without acquiring executor guarantees."""

from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from tests.unit.test_dataset_cache_recovery import Cache

from acessilia_toolbox.core.capability import CapabilityRegistry
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import dataset as module
from acessilia_toolbox.providers.dataset import DatasetAdapter
from acessilia_toolbox.providers.dataset_github import GitHubDatasetProvider
from acessilia_toolbox.providers.dataset_huggingface import HuggingFaceDatasetProvider
from acessilia_toolbox.providers.storage import FilesystemArtifactStore


@pytest.fixture(params=["github", "huggingface"])
def remote(request):
    generation = [1]
    seen = []

    def serve(call):
        seen.append(call.url)
        path = call.url.path
        if request.param == "github" and path.endswith("manifest.csv"):
            rows = "id,format\n" + "".join(f"item_{i},pdf\n" for i in range(generation[0]))
            return httpx.Response(200, text=rows)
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

    descriptor = ProviderDescriptor(id=f"dataset-{request.param}")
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
    adapter = DatasetAdapter(descriptor, provider, cache=Cache(None), store=store)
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
    assert retained.document == first.document
    assert len(seen) == reads  # no_cache does not override the adapter's metadata TTL.
    clock[0] += module._META_TTL + 1
    current = query(executor, capability, parameters)
    assert len(seen) > reads
    if capability == "dataset.list_splits":
        assert first.document[0]["item_count"] == 1
        assert current.document[0]["item_count"] == 2
    else:
        assert len(first.document) == 1 and len(current.document) == 2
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
    assert bytes.fromhex(next_result.document["payload"]) == (
        b"generation-1" if mirror else b"generation-2"
    )
    assert len(seen) == (1 if mirror else 2)
    clock[0] += module._ARTIFACT_TTL + 1
    current = query(executor, "dataset.get_artifact", parameters)
    assert bytes.fromhex(current.document["payload"]) == b"generation-2"
    assert len(seen) == (2 if mirror else 3)
    assert not any(result.provenance.cache_hit for result in (first, next_result, current))
    execution_cache.get.assert_not_called()
    execution_cache.put.assert_not_called()


def test_local_discovery_is_stable_without_remote_reads(remote):
    provider, _, dataset_id, _, generation, seen = remote
    before = (provider.list_datasets(), provider.describe(dataset_id, "main"))
    generation[0] = 2
    assert (provider.list_datasets(), provider.describe(dataset_id, "main")) == before
    assert seen == []
    registry = CapabilityRegistry.from_directory(Path("capabilities"))
    assert registry.get("dataset.list").execution.deterministic
    assert registry.get("dataset.describe").execution.deterministic
