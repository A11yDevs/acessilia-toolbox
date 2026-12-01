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
    registry = ProviderRegistry.from_file(ROOT / "providers-config.yaml")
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


@pytest.mark.parametrize("configured", ["1.1.0", "1.0"], ids=["newer", "other-spelling"])
def test_a_provider_must_be_exactly_the_version_its_adapter_implements(configured) -> None:
    """Both satisfy ``1.0.0+``, but the adapter publishes ``1.0.0`` in the
    provenance: ``1.0`` is the same number, not the same published identity."""
    registry = providers(**{"docstruct-text": configured})

    assert catalogue_violations(capabilities(), registry) == [
        f"docstruct-text implements version 1.0.0, configured {configured} "
        "(the published identity must be exactly 1.0.0)"
    ]
    with pytest.raises(ConfigurationError):
        check_catalogue(capabilities(), registry)
    with pytest.raises(ConfigurationError, match=r"implements version 1\.0\.0"):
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
            provider["version"] = "1.1.0"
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
    version_sequence: list[tuple[int, dict[str, str] | None]],
    *,
    configured_version: str = "1.37.0",
    cache: object | None = None,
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


def test_runtime_unavailable_version_probe_bypasses_cache_and_reports_unknown() -> None:
    """#210: unavailable probe never presents configured descriptor version as proof."""
    cache = _TrackingCache()
    executor, calls = _docling_executor([(500, None), (500, None)], cache=cache)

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
