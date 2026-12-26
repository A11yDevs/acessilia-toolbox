"""Provider versions agree with the manifests and adapters, or nothing starts (#190).

The policy is in ``docs/capability-model.md`` (Provider versions): a dotted
numeric minimum (``X+``), a dotted numeric exact version or a literal exact
version; a descriptor must state its version; a fixed-version adapter accepts
exactly its published identity. Every composition point checks it.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from tests.unit.test_pure_text_provider import SAMPLE_DOCUMENT

from acessilia_toolbox import cli
from acessilia_toolbox.api.app import create_app
from acessilia_toolbox.catalogue import (
    catalogue_violations,
    check_catalogue,
    constraint_problem,
    load_catalogue,
    satisfies,
)
from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import ADAPTERS, media_inspect
from acessilia_toolbox.providers.docstruct_text import (
    DocstructRepetitionProvider,
    DocstructTextProvider,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = [
    ROOT / "providers-config.yaml",
    ROOT / "providers.teleocr.example.yaml",
    *sorted((ROOT / "deploy").glob("providers-config*.yaml")),
]


def capabilities() -> CapabilityRegistry:
    return CapabilityRegistry.from_directory(ROOT / "capabilities")


def providers(**versions: str) -> ProviderRegistry:
    registry = ProviderRegistry.from_file(ROOT / "providers-config.yaml", include_disabled=True)
    return ProviderRegistry(
        [
            descriptor.model_copy(update={"version": versions[descriptor.id]})
            if descriptor.id in versions
            else descriptor
            for descriptor in registry.descriptors()
        ]
    )


def _bound(constraint: str) -> CapabilityRegistry:
    path = ROOT / "capabilities/document.text.normalize.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["providers"] = [{"id": "docstruct-text", "version": constraint}]
    return CapabilityRegistry([CapabilityManifest.model_validate(manifest)])


@pytest.mark.parametrize("config", CONFIGS, ids=lambda path: path.name)
def test_every_published_configuration_is_consistent(config: Path) -> None:
    """The teleocr example registers the literal ``1.2b`` its manifest binds."""
    assert catalogue_violations(capabilities(), ProviderRegistry.from_file(config)) == []


def test_a_provider_below_the_manifest_minimum_never_starts(monkeypatch) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "catalogue-test-key")
    registry = providers(**{"docstruct-repetition": "0.9.0"})

    assert any(
        "requires docstruct-repetition 1.0.0+, configured 0.9.0" in item
        for item in catalogue_violations(capabilities(), registry)
    )
    with pytest.raises(ConfigurationError, match="docstruct-repetition"):
        create_app(capabilities(), registry)


@pytest.mark.parametrize("configured", ["1.2.0", "1.1"], ids=["newer", "other-spelling"])
def test_a_provider_must_be_exactly_the_version_its_adapter_implements(configured) -> None:
    """Both satisfy ``1.0.0+``, but the adapter publishes ``1.1.1`` in the
    provenance: ``1.1`` is the same number, not the same published identity."""
    registry = providers(**{"docstruct-text": configured})

    assert catalogue_violations(capabilities(), registry) == [
        f"docstruct-text implements version 1.1.1, configured {configured} "
        "(the published identity must be exactly 1.1.1)"
    ]
    with pytest.raises(ConfigurationError):
        check_catalogue(capabilities(), registry)
    with pytest.raises(ConfigurationError, match=r"implements version 1\.1\.1"):
        DocstructTextProvider(registry.get("docstruct-text"))
    assert DocstructRepetitionProvider(registry.get("docstruct-repetition"))


def test_a_descriptor_without_a_version_cannot_satisfy_a_pinned_manifest() -> None:
    """Omitting ``version`` used to be accepted; a manifest that pins one now
    needs the deployment to state it."""
    registry = ProviderRegistry(
        [ProviderDescriptor(id="pure-text", capabilities=["text.postprocess"])]
    )

    assert catalogue_violations(capabilities(), registry) == [
        "text.postprocess@1 requires pure-text 1.0+, configured unknown",
        "pure-text implements version 1.0.0, configured unknown "
        "(the published identity must be exactly 1.0.0)"
    ]


FIXED_PROVIDERS: list[tuple[str, str, str]] = [
    ("pure-text", "1.0.0", "1.0"),
    ("pure-code", "1.0.0", "1.0"),
    ("pure-accessibility", "1.0.0", "1.0"),
    ("pure-chem", "1.0.0", "1.0"),
    ("pure-media-inspect", "1.1.0", "1.1"),
    ("homr", "0.1.0", "0.1"),
    ("docstruct-export", "1.0.0", "1.0"),
    ("docstruct-fusion", "1.1.0", "1.1"),
    ("docstruct-structure", "1.0.0", "1.0"),
    ("docstruct-arrange", "1.0.0", "1.0"),
    ("docstruct-canonical", "1.0.0", "1.0"),
    ("docstruct-visual", "1.0.0", "1.0"),
    ("docstruct-tables", "1.0.0", "1.0"),
]


@pytest.mark.parametrize(
    ("provider_id", "version"), [(pid, version) for pid, version, _ in FIXED_PROVIDERS]
)
def test_fixed_adapter_probe_and_health_agree_with_the_catalogue(
    provider_id: str, version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if provider_id == "pure-media-inspect" and media_inspect.Image is None:
        pytest.skip("media inspection health requires the optional media extra (Pillow)")
    if provider_id == "homr":
        monkeypatch.setitem(sys.modules, "homr", ModuleType("homr"))
    descriptor = providers().get(provider_id)
    adapter = ADAPTERS[provider_id](descriptor)

    assert descriptor.version == version
    assert adapter.versions()["provider"] == version
    assert adapter.health().version == version


@pytest.mark.parametrize(("provider_id", "version", "legacy"), FIXED_PROVIDERS)
@pytest.mark.parametrize("configured", ["2.0.0", "unknown", "legacy-spelling"])
def test_fixed_adapters_reject_false_identities_at_startup_and_direct_construction(
    provider_id: str, version: str, legacy: str, configured: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if configured == "legacy-spelling":
        configured = legacy
    registry = providers(**{provider_id: configured})
    expected = (
        f"{provider_id} implements version {version}, configured {configured} "
        f"(the published identity must be exactly {version})"
    )

    assert expected in catalogue_violations(capabilities(), registry)
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "catalogue-test-key")
    with pytest.raises(ConfigurationError, match="implements version"):
        create_app(capabilities(), registry)
    with pytest.raises(ConfigurationError) as construction_error:
        ADAPTERS[provider_id](registry.get(provider_id))
    assert str(construction_error.value) == expected


@pytest.mark.parametrize("provider_id", ["docling-chem", "audiveris"])
def test_remote_adapters_keep_their_service_version_policy(provider_id: str) -> None:
    """Remote service adapters do not have fixed implementation identities (#210)."""
    registry = providers(**{provider_id: "9.0.0"})
    assert catalogue_violations(capabilities(), registry) == []
    assert ADAPTERS[provider_id](registry.get(provider_id)).descriptor.version == "9.0.0"


def test_catalogue_reports_all_fixed_identity_disagreements() -> None:
    registry = providers(**{"pure-text": "2.0.0", "pure-code": "2.0.0"})
    expected = [
        "pure-code implements version 1.0.0, configured 2.0.0 "
        "(the published identity must be exactly 1.0.0)",
        "pure-text implements version 1.0.0, configured 2.0.0 "
        "(the published identity must be exactly 1.0.0)",
    ]
    assert catalogue_violations(capabilities(), registry) == expected
    with pytest.raises(ConfigurationError) as error:
        check_catalogue(capabilities(), registry)
    assert str(error.value) == (
        "provider versions disagree with the catalogue: " + "; ".join(expected)
    )


def test_fixed_version_is_published_in_rest_execution_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("acessilia_toolbox.api.auth.TOOLBOX_API_KEY", "catalogue-test-key")
    descriptor = providers().get("pure-text")
    client = TestClient(create_app(capabilities(), ProviderRegistry([descriptor])))
    response = client.post(
        "/v1/capabilities/text.postprocess:execute",
        headers={"Authorization": "Bearer catalogue-test-key"},
        data={"provider": "pure-text", "no_cache": "true"},
        files={"file": ("document.json", json.dumps(SAMPLE_DOCUMENT), "application/json")},
    )

    assert response.status_code == 200, response.text
    assert response.json()["provider"] == "pure-text"
    assert response.json()["provenance"]["provider_version"] == descriptor.version == "1.0.0"


def test_an_unregistered_provider_is_not_checked() -> None:
    registry = ProviderRegistry(
        [item for item in providers().descriptors() if item.id != "docstruct-repetition"]
    )

    assert catalogue_violations(capabilities(), registry) == []


@pytest.mark.parametrize("constraint", [">=1.0", "1.0++", "1..0", "1.0b+", "", " 1.0"])
def test_a_malformed_constraint_is_reported_even_without_its_provider(constraint) -> None:
    assert constraint_problem(constraint) is not None
    violations = catalogue_violations(_bound(constraint), ProviderRegistry([]))
    assert len(violations) == 1 and "malformed version" in violations[0]


@pytest.mark.parametrize(
    ("configured", "constraint", "expected"),
    [
        ("1.0.0", "1.0.0+", True),
        ("1.37.0", "1.32+", True),
        ("1.1", "1.0+", True),
        ("1.0", "1.0.0+", True),
        ("0.9.9", "1.0+", False),
        ("1.0.0", "1.0.0", True),
        ("1.0", "1.0.0", True),
        ("1.0.1", "1.0.0", False),
        ("1.2b", "1.2b", True),
        ("1.2", "1.2b", False),
        ("unknown", "1.0+", False),
    ],
)
def test_version_constraints(configured: str, constraint: str, expected: bool) -> None:
    assert constraint_problem(constraint) is None
    assert satisfies(configured, constraint) is expected


def _inconsistent_config(tmp_path: Path) -> Path:
    config = yaml.safe_load((ROOT / "providers-config.yaml").read_text())
    for provider in config["providers"]:
        if provider["id"] == "docstruct-text":
            # A deployment file written for the pre-1.1.0 adapter, now stale.
            provider["version"] = "1.0.0"
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def test_the_shared_loader_refuses_an_inconsistent_configuration(tmp_path: Path) -> None:
    """The MCP server, the CLI, the snapshot recorder and the contract export
    load the catalogue through it."""
    assert load_catalogue(ROOT / "capabilities", ROOT / "providers-config.yaml")
    with pytest.raises(ConfigurationError, match="docstruct-text"):
        load_catalogue(ROOT / "capabilities", _inconsistent_config(tmp_path))


def test_the_contract_is_not_exported_from_an_inconsistent_configuration(tmp_path) -> None:
    script = ROOT / "scripts/export_contract.py"
    spec = importlib.util.spec_from_file_location("export_contract_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(ConfigurationError):
        module.build(ROOT / "capabilities", _inconsistent_config(tmp_path))


def test_the_cli_refuses_to_execute_with_an_inconsistent_configuration(tmp_path, capsys) -> None:
    document = tmp_path / "batch.json"
    document.write_text('{"targets": []}')

    code = cli.main(
        [
            "--capabilities-dir",
            str(ROOT / "capabilities"),
            "--providers-config",
            str(_inconsistent_config(tmp_path)),
            "execute",
            "document.text.normalize",
            str(document),
        ]
    )

    assert code == cli.EXIT_ERROR
    assert "configuration_error" in capsys.readouterr().err


def test_the_mcp_server_refuses_an_inconsistent_configuration(tmp_path, monkeypatch) -> None:
    script = ROOT / "scripts/mcp_server.py"
    spec = importlib.util.spec_from_file_location("mcp_server_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PROVIDERS_CONFIG", _inconsistent_config(tmp_path))

    with pytest.raises(ConfigurationError, match="docstruct-text"):
        module._build_server()


# ── Runtime version verification & binding semantics (#210) ────────────────


def _docling_executor(
    version_sequence: list[tuple[int, dict[str, object] | None]],
    *,
    configured_version: str = "1.37.0",
    cache: object | None = None,
    store: object | None = None,
):
    import httpx
    from tests.unit.test_docling_provider import DOCUMENT

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.docling import DoclingProvider

    desc = providers(docling=configured_version).get("docling").model_copy(
        update={"endpoint": "http://docling-serve:5001"}
    )
    calls = {"convert": 0, "version": 0}
    iterator = iter(version_sequence)
    last = version_sequence[-1]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            calls["version"] += 1
            status, payload = next(iterator, last)
            if payload is None:
                return httpx.Response(status)
            return httpx.Response(status, json=payload)
        calls["convert"] += 1
        return httpx.Response(200, json={"document": {"json_content": DOCUMENT}})

    adapter = DoclingProvider(desc)
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    executor = CapabilityExecutor(
        capabilities(),
        ProviderRegistry([desc]),
        lambda _: adapter,
        cache=cache,  # type: ignore[arg-type]
        store=store,  # type: ignore[arg-type]
    )
    return executor, calls


class _TrackingCache:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.gets: list[str] = []
        self.puts: list[str] = []

    def get(self, key: str) -> object | None:
        self.gets.append(key)
        return self.data.get(key)

    def put(self, key: str, value: object) -> None:
        self.puts.append(key)
        self.data[key] = value


def test_runtime_incompatible_queried_version_is_refused_before_cache_reuse() -> None:
    """#210: descriptor satisfies 1.32+, but remote service reports 1.20.0."""
    from acessilia_toolbox.core.errors import ProviderExecutionError

    cache = _TrackingCache()
    executor, calls = _docling_executor([(200, {"docling-serve": "1.20.0"})], cache=cache)

    with pytest.raises(ProviderExecutionError) as excinfo:
        executor.execute(
            "document.structure.extract",
            b"%PDF-test",
            filename="sample.pdf",
            media_type="application/pdf",
            provider_id="docling",
        )

    assert excinfo.value.http_status == 502
    assert excinfo.value.details["required_version"] == "1.32+"
    assert excinfo.value.details["declared_version"] == "1.37.0"
    assert excinfo.value.details["reported_version"] == "1.20.0"
    assert excinfo.value.details["stage"] == "pre_execution_query"
    assert cache.gets == []
    assert cache.puts == []
    assert calls["convert"] == 0


def test_runtime_incompatible_reported_version_after_execution_is_refused() -> None:
    """#210: remote service downgrades below 1.32+ between query and execution."""
    from acessilia_toolbox.core.errors import ProviderExecutionError

    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [
            (200, {"docling-serve": "1.37.0"}),
            (200, {"docling-serve": "1.20.0"}),
        ],
        cache=cache,
    )

    with pytest.raises(ProviderExecutionError) as excinfo:
        executor.execute(
            "document.structure.extract",
            b"%PDF-test",
            filename="sample.pdf",
            media_type="application/pdf",
            provider_id="docling",
        )

    assert excinfo.value.details["stage"] == "post_execution_result"
    assert excinfo.value.details["reported_version"] == "1.20.0"
    assert calls["convert"] == 1
    assert cache.puts == []


def test_runtime_compatible_version_change_between_query_and_execution_skips_cache_write() -> None:
    """#210: rolling upgrade mid-request succeeds but does not poison the old version's key."""
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [
            (200, {"docling-serve": "1.37.0"}),
            (200, {"docling-serve": "1.38.0"}),
        ],
        cache=cache,
    )

    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )

    assert calls["convert"] == 1
    assert result.provenance.provider_version == "1.38.0"
    assert result.provenance.cache_key is None
    assert cache.puts == []


def test_runtime_unavailable_version_probe_bypasses_cache_and_reports_unknown(
    tmp_path: Path,
) -> None:
    """P1-02 / #210: envelope, normalized document and stored JSON artifact all report unknown."""
    from acessilia_toolbox.providers.storage import FilesystemArtifactStore

    cache = _TrackingCache()
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor, calls = _docling_executor(
        [(500, None), (500, None)], cache=cache, store=store
    )

    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )

    assert calls["convert"] == 1
    assert cache.gets == []
    assert cache.puts == []
    assert result.provenance.provider_version == "unknown"
    assert result.provenance.cache_key is None
    assert result.document["extractor"]["version"] == "unknown"
    stored_bytes = store.get(result.artifacts[0].artifact_id)
    stored_doc = json.loads(stored_bytes.decode("utf-8"))
    assert stored_doc["extractor"]["version"] == "unknown"


def test_runtime_stable_verified_remote_version_reuses_cache() -> None:
    """Stable verified Docling version hits cache on second execution."""
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [(200, {"docling-serve": "1.37.0", "docling": "2.124.0"})],
        cache=cache,
    )

    first = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    second = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert first.provenance.cache_hit is False
    assert second.provenance.cache_hit is True
    assert second.provenance.cache_key == first.provenance.cache_key
    assert calls["convert"] == 1


def test_runtime_verified_pre_probe_with_missing_post_probe_returns_unknown_without_caching(
) -> None:
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [(200, {"docling-serve": "1.37.0"}), (500, None)],
        cache=cache,
    )

    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert calls["convert"] == 1
    assert result.provenance.provider_version == "unknown"
    assert result.document["extractor"]["version"] == "unknown"
    assert result.provenance.cache_key is None
    assert cache.puts == []


def test_runtime_docling_component_change_with_same_main_version_skips_cache() -> None:
    """P1-03: same main version 1.37.0, but underlying docling component drifted."""
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [
            (200, {"docling-serve": "1.37.0", "docling": "2.124.0"}),
            (200, {"docling-serve": "1.37.0", "docling": "2.125.0"}),
        ],
        cache=cache,
    )

    result = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert calls["convert"] == 1
    assert result.provenance.provider_version == "1.37.0"
    assert result.provenance.model_versions["docling"] == "2.125.0"
    assert result.provenance.cache_key is None
    assert cache.puts == []


def test_every_registered_adapter_declares_an_explicit_version_policy() -> None:
    """P1-01: no registered adapter can silently fall through fail-open."""
    from acessilia_toolbox.providers.dataset import DatasetAdapter

    for provider_id, factory in ADAPTERS.items():
        target = factory if isinstance(factory, type) else DatasetAdapter
        policy = getattr(target, "version_policy", None)
        has_fixed = isinstance(getattr(target, "implemented_version", None), str)
        assert policy in ("fixed", "verified", "declared") or has_fixed, provider_id
        if policy == "verified":
            assert callable(getattr(target, "reported_versions", None)), provider_id


def test_openai_vlm_uses_explicit_declared_version_policy() -> None:
    from acessilia_toolbox.core.dispatch import query_provider_versions
    from acessilia_toolbox.providers.openai_vlm import OpenAiCompatibleVlmProvider

    desc = ProviderDescriptor(
        id="qwen3-vl-8b",
        version="qwen3-vl-8b-q4",
        transport="http",
        endpoint="http://vlm:8000/v1",
        capabilities=["document.ocr.page"],
        config={"model": "qwen3-vl-8b"},
    )
    probe = query_provider_versions(OpenAiCompatibleVlmProvider(desc))
    assert probe.trust == "declared"
    assert probe.queried_version == "qwen3-vl-8b-q4"
    assert probe.cache_eligible is True


def test_teleocr_missing_version_is_unverified_and_revision_change_skips_cache() -> None:
    """P1-01 & P1-03: missing version is unverified; model_revision drift skips cache."""
    import httpx

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.teleocr import TeleOCRProvider

    desc = ProviderDescriptor(
        id="teleocr",
        version="1.2b",
        transport="http",
        endpoint="http://teleocr:5015",
        capabilities=["document.structure.extract"],
    )
    predict_body = {
        "size": [100, 100],
        "infer_size": [100, 100],
        "blocks": [],
    }

    # Case 1: /version has model_revision but omits version -> unverified, unknown provenance.
    def missing_version_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json={"model_revision": "rev-1"})
        return httpx.Response(200, json=predict_body)

    adapter1 = TeleOCRProvider(desc)
    adapter1._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(missing_version_handler), base_url=adapter1.base_url
    )
    cache1 = _TrackingCache()
    exec1 = CapabilityExecutor(
        capabilities(), ProviderRegistry([desc]), lambda _: adapter1, cache=cache1  # type: ignore[arg-type]
    )
    res1 = exec1.execute(
        "document.structure.extract",
        b"\x89PNG\r\n\x1a\n",
        filename="page.png",
        media_type="image/png",
        provider_id="teleocr",
    )
    assert res1.provenance.provider_version == "unknown"
    assert res1.document["extractor"]["version"] == "unknown"
    assert cache1.gets == []
    assert cache1.puts == []

    # Case 2: model_revision changes between pre-probe and execution -> skips cache write.
    revs = iter(["rev-1", "rev-2"])

    def drift_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(
                200, json={"version": "1.2b", "model_revision": next(revs, "rev-2")}
            )
        return httpx.Response(200, json=predict_body)

    adapter2 = TeleOCRProvider(desc)
    adapter2._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(drift_handler), base_url=adapter2.base_url
    )
    cache2 = _TrackingCache()
    exec2 = CapabilityExecutor(
        capabilities(), ProviderRegistry([desc]), lambda _: adapter2, cache=cache2  # type: ignore[arg-type]
    )
    res2 = exec2.execute(
        "document.structure.extract",
        b"\x89PNG\r\n\x1a\n",
        filename="page.png",
        media_type="image/png",
        provider_id="teleocr",
    )
    assert res2.provenance.provider_version == "1.2b"
    assert res2.provenance.model_versions["model_revision"] == "rev-2"
    assert res2.provenance.cache_key is None
    assert cache2.puts == []


def test_rapidocr_orient_stale_refresh_failure_is_unverified_and_bypasses_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-01: RapidOCR stale-after-failure refresh is not treated as verified live evidence."""
    import httpx

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers import rapidocr_orient as ro_mod
    from acessilia_toolbox.providers.rapidocr_orient import RapidOcrOrientProvider

    ro_mod._VERSION_CACHE.clear()
    now = [100.0]
    monkeypatch.setattr(ro_mod, "monotonic", lambda: now[0])
    desc = ProviderDescriptor(
        id="rapidocr-orient",
        version="1.0",
        transport="http",
        endpoint="http://rapidocr-orient:5006",
        capabilities=["image.page.orient"],
    )
    fail_version = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            if fail_version[0]:
                return httpx.Response(500)
            return httpx.Response(200, json={"version": "1.0.0", "engine_version": "1.3.0"})
        return httpx.Response(
            200, json={"angle": 0, "confidence": 0.99, "stage": "upright", "auto_rotated": False}
        )

    adapter = RapidOcrOrientProvider(desc)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(handler), base_url=adapter.base_url
    )
    assert adapter.reported_versions() == {
        "provider": "1.3.0",
        "version": "1.0.0",
        "engine_version": "1.3.0",
    }
    # Warm legacy versions() cache (as optional auto_rotate preprocessing does).
    assert adapter.versions()["provider"] == "1.3.0"

    # Expire TTL and fail refresh: legacy versions() keeps last good, reported_versions() is None.
    now[0] += ro_mod.VERSION_TTL_SECONDS + 1.0
    fail_version[0] = True
    assert adapter.reported_versions() is None
    assert adapter.versions()["provider"] == "1.3.0"

    cache = _TrackingCache()
    executor = CapabilityExecutor(
        capabilities(), ProviderRegistry([desc]), lambda _: adapter, cache=cache  # type: ignore[arg-type]
    )
    res = executor.execute(
        "image.page.orient",
        b"\x89PNG\r\n\x1a\n",
        filename="page.png",
        media_type="image/png",
        provider_id="rapidocr-orient",
    )
    assert cache.gets == []
    assert cache.puts == []
    assert res.provenance.provider_version == "unknown"
    ro_mod._VERSION_CACHE.clear()


def test_edge_tts_without_version_is_unverified_and_reports_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1-01: edge-tts lacking __version__ must not publish configured version as verified."""
    from unittest.mock import AsyncMock, MagicMock

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.edge_tts_provider import EdgeTtsProvider
    from acessilia_toolbox.providers.storage import FilesystemArtifactStore

    fake_edge = ModuleType("edge_tts")
    mock_comm = MagicMock()
    mock_inst = MagicMock()

    async def fake_save(output_path: str) -> None:
        Path(output_path).write_bytes(b"ID3_MP3")

    mock_inst.save = AsyncMock(side_effect=fake_save)
    mock_comm.return_value = mock_inst
    monkeypatch.setattr(fake_edge, "Communicate", mock_comm, raising=False)
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge)

    desc = providers().get("edge-tts")
    cache = _TrackingCache()
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = CapabilityExecutor(
        capabilities(),
        ProviderRegistry([desc]),
        lambda d: EdgeTtsProvider(d),
        cache=cache,  # type: ignore[arg-type]
        store=store,
    )
    res = executor.execute(
        "audio.synthesize",
        b"Hello world",
        filename="speech.txt",
        media_type="text/plain",
        provider_id="edge-tts",
    )
    assert cache.gets == []
    assert cache.puts == []
    assert res.provenance.provider_version == "unknown"
    assert res.provenance.cache_key is None


def _requested_silence(request: Any) -> str:
    """A sidecar repeats the silence it applied."""
    from urllib.parse import parse_qs

    return parse_qs(request.content.decode("utf-8"))["sentence_silence"][0]


def test_piper_uses_synthesis_header_version_and_refreshes_reused_adapter(
    tmp_path: Path,
) -> None:
    """P1-05: X-Piper-Version header overrides pre-probe; reused adapter refreshes /version."""
    import httpx

    from acessilia_toolbox.core.errors import ProviderExecutionError
    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.piper_tts_provider import PiperTtsProvider
    from acessilia_toolbox.providers.storage import FilesystemArtifactStore

    mp3_bytes = b"\xff\xf3\x44\x00"

    state = {"probe": "1.3.0", "header": "1.1.0"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json={"version": state["probe"], "piper": state["probe"]})
        return httpx.Response(
            200,
            content=mp3_bytes,
            headers={
                "X-Piper-Version": state["header"],
                "X-Sentence-Silence-Seconds": _requested_silence(request),
                "content-type": "audio/mpeg",
            },
        )

    desc = providers().get("piper-tts").model_copy(update={"endpoint": "http://piper-tts:5012"})
    adapter = PiperTtsProvider(desc)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(handler), base_url=adapter.base_url
    )
    cache = _TrackingCache()
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = CapabilityExecutor(
        capabilities(),
        ProviderRegistry([desc]),
        lambda _: adapter,
        cache=cache,  # type: ignore[arg-type]
        store=store,
    )

    # 1. /version=1.3.0, synthesis header=1.1.0 (< 1.2+) -> 502, no cache write.
    with pytest.raises(ProviderExecutionError) as excinfo:
        executor.execute(
            "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
            provider_id="piper-tts",
        )
    assert excinfo.value.details["reported_version"] == "1.1.0"
    assert cache.puts == []

    # 2. /version=1.3.0, synthesis header=1.4.0 -> succeeds, records 1.4.0, no cache write.
    state["header"] = "1.4.0"
    upgraded = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert upgraded.provenance.provider_version == "1.4.0"
    assert upgraded.provenance.cache_key is None
    assert cache.puts == []

    # 3. /version=1.3.0, synthesis header=1.3.0 -> caches and reuses on second call.
    state["header"] = "1.3.0"
    first_ok = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    second_ok = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert first_ok.provenance.cache_hit is False
    assert second_ok.provenance.cache_hit is True
    assert second_ok.provenance.cache_key == first_ok.provenance.cache_key

    # 4. Same reused adapter observes /version changing to 1.4.0 on next call.
    state["probe"] = "1.4.0"
    state["header"] = "1.4.0"
    after_upgrade = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert after_upgrade.provenance.cache_hit is False
    assert after_upgrade.provenance.provider_version == "1.4.0"
    assert after_upgrade.provenance.cache_key != first_ok.provenance.cache_key


def test_legacy_cache_entry_with_mismatched_or_unverified_version_is_not_restored() -> None:
    """P1-07: seeded legacy/mismatched cache entries are rejected and replaced."""
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [(200, {"docling-serve": "1.37.0", "docling": "2.124.0"})],
        cache=cache,
    )
    baseline = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert calls["convert"] == 1
    key = baseline.provenance.cache_key
    assert key is not None

    # Tamper stored entry to simulate legacy entry produced by incompatible 1.20.0 under 1.37.0 key.
    bad_entry = json.loads(json.dumps(cache.data[key]))
    bad_entry["provenance"]["provider_version"] = "1.20.0"
    cache.data[key] = bad_entry
    refreshed = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert refreshed.provenance.cache_hit is False
    assert refreshed.provenance.provider_version == "1.37.0"
    assert calls["convert"] == 2

    # Tamper stored entry with unverified component version -> also rejected.
    bad_comp = json.loads(json.dumps(cache.data[key]))
    bad_comp["provenance"]["model_versions"]["docling"] = "unknown"
    cache.data[key] = bad_comp
    refreshed_again = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert refreshed_again.provenance.cache_hit is False
    assert calls["convert"] == 3


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("unknown", None),
        ("UNKNOWN", None),
        ("unavailable", None),
        ("none", None),
        (123, None),
        (True, None),
        (["1.0.0"], None),
        ({"v": "1.0.0"}, None),
        ("  1.37.0  ", "1.37.0"),
    ],
)
def test_normalize_version_value_rejects_sentinels_and_non_strings(
    raw: object, expected: str | None
) -> None:
    """P2-02: only clean non-sentinel string versions count as version evidence."""
    from acessilia_toolbox.core.version_constraints import normalize_version_value

    assert normalize_version_value(raw) == expected


def test_malformed_runtime_constraint_raises_configuration_error() -> None:
    from acessilia_toolbox.core.version_constraints import verify_runtime_version

    manifest = CapabilityManifest.model_validate(
        {
            "id": "example.cap",
            "version": 1,
            "description": "v1",
            "input": {"schema": "artifact/document@1"},
            "output": {"schema": "artifact/structured-document@1"},
            "providers": [{"id": "remote-a", "version": ">=1.0"}],
        }
    )
    desc = ProviderDescriptor(id="remote-a", version="1.0.0", capabilities=["example.cap"])
    with pytest.raises(ConfigurationError, match="malformed version"):
        verify_runtime_version(manifest, desc, "1.0.0", stage="pre_execution_query")


def test_math_speech_local_mathml_to_latex_caches_without_sidecar() -> None:
    """P2-04: in-process mathml-to-latex works and caches even when sidecar is unreachable."""
    import httpx

    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.math_speech import (
        MATHML_TO_LATEX_VERSION,
        MathSpeechProvider,
    )

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sidecar down", request=request)

    desc = providers().get("math-speech").model_copy(
        update={"endpoint": "http://math-speech:5009"}
    )
    adapter = MathSpeechProvider(desc)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=httpx.MockTransport(offline), base_url=adapter.base_url
    )
    cache = _TrackingCache()
    executor = CapabilityExecutor(
        capabilities(),
        ProviderRegistry([desc]),
        lambda _: adapter,
        cache=cache,  # type: ignore[arg-type]
    )
    mathml = b'<math xmlns="http://www.w3.org/1998/Math/MathML"><mfrac><mi>a</mi><mi>b</mi></mfrac></math>'
    first = executor.execute(
        "math.convert",
        mathml,
        filename="expr.txt",
        media_type="text/plain",
        parameters={"direction": "mathml-to-latex"},
    )
    second = executor.execute(
        "math.convert",
        mathml,
        filename="expr.txt",
        media_type="text/plain",
        parameters={"direction": "mathml-to-latex"},
    )
    assert first.provenance.provider_version == MATHML_TO_LATEX_VERSION
    assert first.provenance.model_versions["mathml_to_latex"] == MATHML_TO_LATEX_VERSION
    assert first.provenance.cache_hit is False
    assert second.provenance.cache_hit is True
    assert second.provenance.cache_key == first.provenance.cache_key


def test_bindings_are_per_capability_id_and_cross_version_constraints_both_apply() -> None:
    """#210 section 2: characterize per-ID bindings and cross-version constraints."""
    v1 = CapabilityManifest.model_validate(
        {
            "id": "example.cap",
            "version": 1,
            "description": "v1",
            "input": {"schema": "artifact/document@1"},
            "output": {"schema": "artifact/structured-document@1"},
            "providers": [{"id": "remote-a", "version": "1.0.0"}],
        }
    )
    v2 = CapabilityManifest.model_validate(
        {
            "id": "example.cap",
            "version": 2,
            "description": "v2",
            "input": {"schema": "artifact/document@1"},
            "output": {"schema": "artifact/structured-document@1"},
            "providers": [{"id": "remote-a", "version": "2.0.0+"}],
        }
    )
    desc = ProviderDescriptor(
        id="remote-a", version="1.0.0", capabilities=["example.cap"]
    )
    registry = ProviderRegistry([desc])

    # Resolution is per capability id, independent of manifest version.
    assert registry.resolve("example.cap") == desc
    # Static catalogue checks every manifest version against the single descriptor.
    violations = catalogue_violations(CapabilityRegistry([v1, v2]), registry)
    assert violations == ["example.cap@2 requires remote-a 2.0.0+, configured 1.0.0"]


def test_piper_real_sidecar_format_caches_and_detects_engine_voice_and_version_drift(
    tmp_path: Path,
) -> None:
    """R1: real /version payload + /synthesize headers cache stably and detect drift."""
    import httpx

    from acessilia_toolbox.core.errors import ProviderExecutionError
    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.providers.piper_tts_provider import PiperTtsProvider
    from acessilia_toolbox.providers.storage import FilesystemArtifactStore

    mp3_bytes = b"\xff\xf3\x44\x00"

    posts = 0
    state: dict[str, object] = {
        "server_version": "1.2.0",
        "piper": "1.3.0",
        "engine": "piper-onnx",
        "default_voice": "pt_BR-faber-medium",
        "header_version": "1.3.0",
        "header_engine": "piper-onnx",
        "fail_version": False,
        "silence": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/version":
            if state["fail_version"]:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "version": state["server_version"],
                    "piper": state["piper"],
                    "engine": state["engine"],
                    "default_voice": state["default_voice"],
                },
            )
        posts += 1
        return httpx.Response(
            200,
            content=mp3_bytes,
            headers={
                "X-Piper-Version": state["header_version"],
                "X-Sentence-Silence-Seconds": state["silence"] or _requested_silence(request),
                "X-Piper-Engine": state["header_engine"],
                "content-type": "audio/mpeg",
            },
        )

    def make_executor(
        cache: _TrackingCache, store: FilesystemArtifactStore, default_voice: str
    ) -> CapabilityExecutor:
        desc = providers().get("piper-tts").model_copy(
            update={
                "endpoint": "http://piper-tts:5012",
                "config": {"default_voice": default_voice, "default_language": "pt-BR"},
            }
        )

        def build(d: ProviderDescriptor) -> PiperTtsProvider:
            adapter = PiperTtsProvider(d)
            adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
                transport=httpx.MockTransport(handler), base_url=adapter.base_url
            )
            return adapter

        return CapabilityExecutor(
            capabilities(),
            ProviderRegistry([desc]),
            build,
            cache=cache,  # type: ignore[arg-type]
            store=store,
        )

    cache = _TrackingCache()
    store = FilesystemArtifactStore(tmp_path / "artifacts")
    executor = make_executor(cache, store, "pt_BR-faber-medium")

    # 1. Stable real sidecar (server 1.2.0 != piper 1.3.0 + default_voice) caches & hits!
    first = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    second = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert posts == 1
    assert first.provenance.cache_hit is False
    assert second.provenance.cache_hit is True
    assert second.provenance.cache_key == first.provenance.cache_key
    assert first.provenance.provider_version == "1.3.0"
    assert first.provenance.model_versions == {"piper": "1.3.0", "engine": "piper-onnx"}

    # 2. Effective default_voice change in descriptor config yields a distinct cache key.
    alt_voice_exec = make_executor(cache, store, "pt_BR-edresson-low")
    alt_voice = alt_voice_exec.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert posts == 2
    assert alt_voice.provenance.cache_hit is False
    assert alt_voice.provenance.cache_key != first.provenance.cache_key

    # 3. Engine drift in X-Piper-Engine skips cache write under pre-execution key.
    puts_before = len(cache.puts)
    state["header_engine"] = "piper-cuda"
    drifted = executor.execute(
        "audio.synthesize", b"Novo texto", filename="b.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert drifted.provenance.cache_key is None
    assert drifted.provenance.model_versions == {"piper": "1.3.0", "engine": "piper-cuda"}
    assert len(cache.puts) == puts_before
    state["header_engine"] = "piper-onnx"

    # 4. Incompatible downgrade header (1.1.0 < 1.2+) returns 502 and does not cache.
    state["header_version"] = "1.1.0"
    with pytest.raises(ProviderExecutionError):
        executor.execute(
            "audio.synthesize", b"Outro texto", filename="c.txt", media_type="text/plain",
            provider_id="piper-tts",
        )
    assert len(cache.puts) == puts_before
    state["header_version"] = "1.3.0"

    # 5. The pause and the media type separate results; a pause the sidecar did not
    # apply is an error and is not cached.
    def speak(silence: float, media_type: str = "text/plain") -> Any:
        return executor.execute(
            "audio.synthesize", b"Pausa", filename="d.txt", media_type=media_type,
            provider_id="piper-tts", parameters={"sentence_silence": silence},
        ).provenance

    state["silence"] = "0"
    with pytest.raises(ProviderExecutionError, match="reported sentence_silence"):
        speak(0.35)
    assert len(cache.puts) == puts_before
    state["silence"] = None
    paused, again = speak(0.35), speak(0.35)
    assert (paused.cache_hit, again.cache_hit) == (False, True)
    others = [speak(0.5), speak(0.35, "text/markdown")]
    assert not any(other.cache_hit for other in others)
    assert len({paused.cache_key, *(other.cache_key for other in others)}) == 3
    puts_before = len(cache.puts)

    # 6. Unavailable /version bypasses cache read & write, while recording synthesis header.
    gets_before = len(cache.gets)
    state["fail_version"] = True
    offline_probe = executor.execute(
        "audio.synthesize", b"Ola", filename="a.txt", media_type="text/plain",
        provider_id="piper-tts",
    )
    assert len(cache.gets) == gets_before
    assert len(cache.puts) == puts_before
    assert offline_probe.provenance.cache_key is None
    assert offline_probe.provenance.provider_version == "1.3.0"


def test_rapidocr_direct_execution_observes_live_changes_within_ttl_and_concurrent_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2: direct image.page.orient never reuses stale TTL cache or concurrent refresh data."""
    import httpx

    from acessilia_toolbox.core.errors import ProviderExecutionError
    from acessilia_toolbox.core.executor import CapabilityExecutor
    from acessilia_toolbox.core.fingerprint import fingerprint_parameters
    from acessilia_toolbox.providers import rapidocr_orient as ro_mod
    from acessilia_toolbox.providers.rapidocr_orient import RapidOcrOrientProvider

    ro_mod._VERSION_CACHE.clear()
    ro_mod._VERSION_REFRESHING.clear()
    monkeypatch.setattr(ro_mod, "monotonic", lambda: 100.0)

    desc = ProviderDescriptor(
        id="rapidocr-orient",
        version="1.0",
        transport="http",
        endpoint="http://rapidocr-orient:5006",
        capabilities=["image.page.orient"],
    )
    orient_calls = 0
    version_queue: list[str] = []
    current_version = ["1.3.0"]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal orient_calls
        if request.url.path == "/version":
            ver = version_queue.pop(0) if version_queue else current_version[0]
            return httpx.Response(200, json={"version": "1.0.0", "engine_version": ver})
        orient_calls += 1
        return httpx.Response(
            200, json={"angle": 0, "confidence": 0.99, "stage": "upright", "auto_rotated": False}
        )

    def build(d: ProviderDescriptor) -> RapidOcrOrientProvider:
        adapter = RapidOcrOrientProvider(d)
        adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
            transport=httpx.MockTransport(handler), base_url=adapter.base_url
        )
        return adapter

    cache = _TrackingCache()
    executor = CapabilityExecutor(
        capabilities(), ProviderRegistry([desc]), build, cache=cache  # type: ignore[arg-type]
    )

    # Seed legacy TTL cache with 1.3.0 AND simulate an in-flight concurrent refresh.
    cache_key_tuple = (
        desc.id,
        (desc.endpoint or "").rstrip("/"),
        desc.version,
        fingerprint_parameters(desc.config),
    )
    ro_mod._VERSION_CACHE[cache_key_tuple] = (
        100.0 + ro_mod.VERSION_TTL_SECONDS,
        {"version": "1.0.0", "engine_version": "1.3.0"},
    )
    ro_mod._VERSION_REFRESHING.add(cache_key_tuple)

    try:
        # 1. Service A (1.3.0) runs and caches; second call is a cache hit.
        first = executor.execute(
            "image.page.orient", b"\x89PNG\r\n\x1a\n", filename="p.png", media_type="image/png",
            provider_id="rapidocr-orient",
        )
        second = executor.execute(
            "image.page.orient", b"\x89PNG\r\n\x1a\n", filename="p.png", media_type="image/png",
            provider_id="rapidocr-orient",
        )
        assert orient_calls == 1
        assert first.provenance.provider_version == "1.3.0"
        assert second.provenance.cache_hit is True

        # 2. Within TTL (same clock!) and while _VERSION_REFRESHING is held, service switches to B.
        current_version[0] = "1.4.0"
        after_upgrade = executor.execute(
            "image.page.orient", b"\x89PNG\r\n\x1a\n", filename="p.png", media_type="image/png",
            provider_id="rapidocr-orient",
        )
        assert orient_calls == 2
        assert after_upgrade.provenance.cache_hit is False
        assert after_upgrade.provenance.provider_version == "1.4.0"
        assert after_upgrade.provenance.cache_key != first.provenance.cache_key

        # 3. Mid-flight upgrade (pre=1.4.0, post=1.5.0) with no_cache=True records 1.5.0, no write.
        puts_before = len(cache.puts)
        version_queue[:] = ["1.4.0", "1.5.0"]
        mid_flight = executor.execute(
            "image.page.orient", b"\x89PNG\r\n\x1a\n", filename="p.png", media_type="image/png",
            provider_id="rapidocr-orient", no_cache=True,
        )
        assert mid_flight.provenance.provider_version == "1.5.0"
        assert mid_flight.provenance.cache_key is None
        assert len(cache.puts) == puts_before

        # 4. Downgrade below 1.0+ constraint within TTL is refused (502), never serves cached hit.
        current_version[0] = "0.9.0"
        with pytest.raises(ProviderExecutionError) as excinfo:
            executor.execute(
                "image.page.orient", b"\x89PNG\r\n\x1a\n", filename="p.png", media_type="image/png",
                provider_id="rapidocr-orient",
            )
        assert excinfo.value.details["reported_version"] == "0.9.0"
    finally:
        ro_mod._VERSION_CACHE.clear()
        ro_mod._VERSION_REFRESHING.clear()


def test_verified_policy_without_probe_fails_closed_and_malformed_components_bypass_cache() -> None:
    """R4 & R6: verified policy without probe fails closed; malformed components are not dropped."""
    from acessilia_toolbox.core.dispatch import query_provider_versions

    class IncompleteVerifiedAdapter:
        version_policy = "verified"

        def versions(self) -> dict[str, str]:
            return {"provider": "1.0.0"}

    probe = query_provider_versions(IncompleteVerifiedAdapter())  # type: ignore[arg-type]
    assert probe.trust == "unavailable"
    assert probe.verified is False
    assert probe.cache_eligible is False

    # R6: malformed component value (null) in Docling /version becomes "unknown" -> bypasses cache.
    cache = _TrackingCache()
    executor, _calls = _docling_executor(
        [(200, {"docling-serve": "1.37.0", "docling": None})],
        cache=cache,
    )
    res = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert cache.gets == []
    assert cache.puts == []
    assert res.provenance.cache_key is None
    assert res.provenance.model_versions["docling"] == "unknown"


def test_cached_entry_with_mismatched_provider_or_document_extractor_is_rejected() -> None:
    """R7: read_cached rejects entries with mismatched provider/capability/extractor version."""
    cache = _TrackingCache()
    executor, calls = _docling_executor(
        [(200, {"docling-serve": "1.37.0", "docling": "2.124.0"})],
        cache=cache,
    )
    baseline = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    key = baseline.provenance.cache_key
    assert key is not None
    assert calls["convert"] == 1

    # Divergent document.extractor.version vs provenance.provider_version -> rejected.
    bad_doc = json.loads(json.dumps(cache.data[key]))
    bad_doc["document"]["extractor"]["version"] = "1.20.0"
    cache.data[key] = bad_doc
    refreshed1 = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert refreshed1.provenance.cache_hit is False
    assert calls["convert"] == 2

    # Mismatched provider identity -> rejected.
    bad_provider = json.loads(json.dumps(cache.data[key]))
    bad_provider["provider"] = "mineru"
    cache.data[key] = bad_provider
    refreshed2 = executor.execute(
        "document.structure.extract",
        b"%PDF-test",
        filename="sample.pdf",
        media_type="application/pdf",
        provider_id="docling",
    )
    assert refreshed2.provenance.cache_hit is False
    assert calls["convert"] == 3


# ── _invoke_reported_versions call-shape selection (#282, RV-01) ───────────


def test_versioned_reported_versions_internal_type_error_fails_closed_without_retry() -> None:
    """#282: an internal TypeError must not be mistaken for a signature mismatch.

    RV-01 (PR #286 review 6250674463): the fail-closed probe assertions below
    would also pass an implementation that caught the TypeError inside
    ``_invoke_reported_versions`` and returned a sentinel such as ``None`` or
    ``{}``, since ``query_provider_versions`` maps both outcomes to the same
    unavailable probe. The direct ``pytest.raises`` call pins the actual
    acceptance criterion: the TypeError itself must escape the helper.
    """
    from acessilia_toolbox.core.dispatch import _invoke_reported_versions, query_provider_versions

    calls: list[dict[str, object]] = []

    class VersionedAdapter:
        version_policy = "verified"

        def reported_versions(
            self, *, capability_id=None, parameters=None, capability_version=1
        ):
            calls.append(
                {
                    "capability_id": capability_id,
                    "parameters": parameters,
                    "capability_version": capability_version,
                }
            )
            raise TypeError("boom from inside reported_versions")

    adapter = VersionedAdapter()

    with pytest.raises(TypeError, match="boom from inside reported_versions"):
        _invoke_reported_versions(adapter.reported_versions, "math.convert", {}, 2)
    assert calls == [
        {"capability_id": "math.convert", "parameters": {}, "capability_version": 2}
    ]

    probe = query_provider_versions(
        adapter, capability_id="math.convert", parameters={}, capability_version=2
    )  # type: ignore[arg-type]

    assert calls == [
        {"capability_id": "math.convert", "parameters": {}, "capability_version": 2},
        {"capability_id": "math.convert", "parameters": {}, "capability_version": 2},
    ]
    assert probe.trust == "unavailable"
    assert probe.queried_version is None
    assert probe.cache_eligible is False


def test_two_keyword_reported_versions_internal_error_does_not_fall_back_to_zero_args() -> None:
    """#282: a ``(capability_id, parameters)`` adapter must not retry with ``reported_fn()``."""
    from acessilia_toolbox.core.dispatch import query_provider_versions

    calls: list[dict[str, object]] = []

    class LegacyTwoKwargAdapter:
        version_policy = "verified"

        def reported_versions(self, *, capability_id=None, parameters=None):
            calls.append({"capability_id": capability_id, "parameters": parameters})
            raise TypeError("boom from inside reported_versions")

    probe = query_provider_versions(
        LegacyTwoKwargAdapter(),
        capability_id="math.convert",
        parameters={},
        capability_version=2,
    )  # type: ignore[arg-type]

    assert calls == [{"capability_id": "math.convert", "parameters": {}}]
    assert probe.trust == "unavailable"
    assert probe.queried_version is None
    assert probe.cache_eligible is False


def test_legacy_two_keyword_zero_argument_and_kwargs_reported_versions_still_work() -> None:
    """#282 backward compatibility: all three legacy call shapes still resolve correctly."""
    from acessilia_toolbox.core.dispatch import query_provider_versions

    two_kwarg_calls: list[dict[str, object]] = []

    class TwoKwargAdapter:
        version_policy = "verified"

        def reported_versions(self, *, capability_id=None, parameters=None):
            two_kwarg_calls.append({"capability_id": capability_id, "parameters": parameters})
            return {"provider": "1.0.0"}

    probe = query_provider_versions(
        TwoKwargAdapter(),
        capability_id="math.convert",
        parameters={"x": 1},
        capability_version=2,
    )  # type: ignore[arg-type]
    assert two_kwarg_calls == [{"capability_id": "math.convert", "parameters": {"x": 1}}]
    assert probe.queried_version == "1.0.0"
    assert probe.trust == "verified"

    zero_arg_calls = {"count": 0}

    class ZeroArgAdapter:
        version_policy = "verified"

        def reported_versions(self):
            zero_arg_calls["count"] += 1
            return {"provider": "2.0.0"}

    probe_zero = query_provider_versions(
        ZeroArgAdapter(),
        capability_id="math.convert",
        parameters={"x": 1},
        capability_version=2,
    )  # type: ignore[arg-type]
    assert zero_arg_calls["count"] == 1
    assert probe_zero.queried_version == "2.0.0"
    assert probe_zero.trust == "verified"

    kwargs_calls: list[dict[str, object]] = []

    class KwargsAdapter:
        version_policy = "verified"

        def reported_versions(self, **kwargs):
            kwargs_calls.append(kwargs)
            return {"provider": "3.0.0"}

    probe_kwargs = query_provider_versions(
        KwargsAdapter(),
        capability_id="math.convert",
        parameters={"x": 1},
        capability_version=2,
    )  # type: ignore[arg-type]
    assert kwargs_calls == [
        {"capability_id": "math.convert", "parameters": {"x": 1}, "capability_version": 2}
    ]
    assert probe_kwargs.queried_version == "3.0.0"
    assert probe_kwargs.trust == "verified"


def test_versioned_reported_versions_receives_requested_capability_version() -> None:
    """#282: ``capability_version`` is forwarded and cache identity (``queried_version``)
    is preserved across versions while per-version components still differ."""
    from acessilia_toolbox.core.dispatch import query_provider_versions

    received: list[int] = []

    class VersionedAdapter:
        version_policy = "verified"

        def reported_versions(
            self, *, capability_id=None, parameters=None, capability_version=1
        ):
            received.append(capability_version)
            components = {"provider": "1.0.0"}
            if capability_version == 2:
                components["docstruct"] = "2.0.0"
            return components

    probe_v1 = query_provider_versions(
        VersionedAdapter(), capability_id="math.convert", parameters={}, capability_version=1
    )  # type: ignore[arg-type]
    probe_v2 = query_provider_versions(
        VersionedAdapter(), capability_id="math.convert", parameters={}, capability_version=2
    )  # type: ignore[arg-type]

    assert received == [1, 2]
    assert probe_v1.queried_version == probe_v2.queried_version == "1.0.0"
    assert probe_v1.components == {}
    assert probe_v2.components == {"docstruct": "2.0.0"}
    assert probe_v1.cache_eligible is True
    assert probe_v2.cache_eligible is True
