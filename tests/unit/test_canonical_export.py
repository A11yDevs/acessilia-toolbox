"""Independent gate oracles and byte/authority substitution regressions."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import httpx
import jsonschema
import pytest

from acessilia_toolbox.operations import canonical_export as export
from acessilia_toolbox.providers.pandoc_docx import PandocDocxProvider
from acessilia_toolbox.providers.pandoc_pdf_ua import PandocPdfUaProvider

FIXTURES = Path(__file__).parents[1] / "fixtures" / "canonical_export" / "v1"
ROOT = Path(__file__).parents[2]


def load(name):
    return json.loads((FIXTURES / name).read_text())


def request(output_format="txt"):
    value = load("positive/request.json")
    value["format"] = output_format
    value["authorization"]["profile"] = output_format
    return value


def payload(value):
    value = deepcopy(value)
    value["source"]["digest"] = export.digest(value["document"])
    return export.encode(value)


@pytest.mark.parametrize("output_format", export.MEDIA_TYPES)
@pytest.mark.parametrize(
    "fixture",
    [
        "filtered-custom-block",
        "nested-section-custom-block",
        "missing-block-id",
        "invalid-language",
        "audit-duplicate-id",
        "invalid-child-level",
    ],
)
def test_rejects_entire_document_before_any_ast_renderer_or_publication(
    output_format,
    fixture,
    monkeypatch,
    tmp_path,
):
    value = load(f"negative/{fixture}.json")
    value["request"]["format"] = output_format
    value["request"]["authorization"]["profile"] = output_format
    ast = Mock(side_effect=AssertionError("AST must not be constructed"))
    renderer = Mock(side_effect=AssertionError("Renderer must not execute"))
    monkeypatch.setattr(export, "build_pandoc_ast", ast)
    artifact_path = tmp_path / "existing-artifact"
    artifact_path.write_bytes(b"preserve this artifact")
    before = list(tmp_path.iterdir())
    with pytest.raises(export.CanonicalExportError) as caught:
        export.compose(export.encode(value["request"]), renderer=renderer)
    assert caught.value.code == value["error"]["code"]
    assert "PRIVATE_CANARY" not in str(caught.value.to_payload())
    assert artifact_path.read_bytes() == b"preserve this artifact"
    assert list(tmp_path.iterdir()) == before
    ast.assert_not_called()
    renderer.assert_not_called()


def test_normalization_and_exact_validated_txt_independent_oracles():
    source = (FIXTURES / "positive/request.json").read_bytes()
    original = source[:]
    result = export.compose(source)
    receipt = json.loads(result.receipt)
    assert receipt["normalized_document"] == load("positive/normalized.json")
    assert result.artifact == (FIXTURES / "positive/artifact.txt").read_bytes()
    assert receipt["source"] == json.loads(source)["source"]
    assert source == original
    assert receipt["effective_profile"]["verbosity"] == ["basic"]
    export.verify_composition(
        source, result.receipt, result.artifact, expected_evidence_digest=result.evidence_digest
    )


@pytest.mark.parametrize("output_format", export.MEDIA_TYPES)
def test_valid_inputs_gate_order_and_format_coverage(output_format, monkeypatch):
    events = []
    for name in [
        "sanitize_canonical_document",
        "audit_canonical_document",
        "validate_against_schema",
        "strip_internal_audit_blocks",
        "validate_export_profile",
        "build_pandoc_ast",
    ]:
        original = getattr(export, name)

        def instrument(*args, _name=name, _original=original, **kwargs):
            events.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(export, name, instrument)

    def render(fmt, ast, lang):
        events.append("renderer")
        assert fmt == output_format
        assert lang == "en"
        tree = json.loads(ast)
        assert tree["pandoc-api-version"] == [1, 23, 1]
        assert "source_document" not in tree
        assert "PRIVATE_CANARY" not in ast.decode()
        magic = b"PK\x03\x04" if fmt == "docx" else b"%PDF-"
        return export.RenderedArtifact(magic + b"mock", "test-renderer", {"version": "test"})

    source = payload(request(output_format))
    result = export.compose(source, renderer=render)
    assert events[:5] == [
        "sanitize_canonical_document",
        "audit_canonical_document",
        "validate_against_schema",
        "strip_internal_audit_blocks",
        "validate_export_profile",
    ]
    if output_format in {"docx", "pdf_ua"}:
        assert events[-2:] == ["build_pandoc_ast", "renderer"]
    export.verify_composition(
        source, result.receipt, result.artifact, expected_evidence_digest=result.evidence_digest
    )


@pytest.mark.parametrize(
    "target",
    [
        "normalized_document",
        "normalized_digest",
        "source",
        "authorization",
        "effective_profile",
        "transformations",
        "artifact",
        "schema",
        "provenance",
        "renderer",
    ],
)
def test_rejects_each_retained_evidence_substitution(target):
    source = payload(request())
    result = export.compose(source)
    receipt = json.loads(result.receipt)
    receipt[target] = {"substituted": True}
    with pytest.raises(export.CanonicalBindingError):
        export.verify_composition(
            source,
            export.encode(receipt),
            result.artifact,
            expected_evidence_digest=result.evidence_digest,
        )


@pytest.mark.parametrize("target", ["revision", "profile", "options", "document", "digest"])
def test_rejects_source_or_authority_substitution_even_with_self_consistent_hashes(target):
    original = request()
    result = export.compose(payload(original))
    changed = deepcopy(original)
    if target == "revision":
        changed["source"]["revision"] = "new-revision"
    elif target == "profile":
        changed["format"] = changed["authorization"]["profile"] = "html"
    elif target == "options":
        changed["authorization"]["options"]["lang"] = "pt-BR"
    elif target == "document":
        changed["document"]["sections"][0]["blocks"][0]["text"] = "replacement"
    else:
        changed["source"]["digest"] = "sha256:" + "0" * 64
    source = export.encode(changed) if target == "digest" else payload(changed)
    with pytest.raises(export.CanonicalExportError):
        export.verify_composition(
            source, result.receipt, result.artifact, expected_evidence_digest=result.evidence_digest
        )


def test_rejects_substituted_artifact_and_forged_artifact_descriptor():
    source = payload(request())
    result = export.compose(source)
    with pytest.raises(export.CanonicalBindingError):
        export.verify_composition(
            source, result.receipt, b"replacement", expected_evidence_digest=result.evidence_digest
        )
    forged = json.loads(result.receipt)
    forged["artifact"].update(artifact_id=export.fingerprint_bytes(b"replacement"), size_bytes=11)
    with pytest.raises(export.CanonicalBindingError):
        export.verify_composition(
            source,
            export.encode(forged),
            b"replacement",
            expected_evidence_digest=result.evidence_digest,
        )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(contract="canonical-export@2"),
        lambda r: r["authorization"]["options"].update(unknown=True),
        lambda r: r["authorization"].update(recovery="automatic"),
        lambda r: r.update(manifest={"goals": []}),
    ],
)
def test_unsupported_envelopes_have_typed_safe_errors(mutate):
    value = request()
    mutate(value)
    with pytest.raises(export.CanonicalExportError, match="Unsupported canonical request"):
        export.compose(payload(value))


@pytest.mark.parametrize(
    "raw",
    [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":"\\ud800"}', b"\xff", b"[" * 80 + b"0" + b"]" * 80],
)
def test_invalid_json_is_rejected(raw):
    with pytest.raises(export.CanonicalExportError):
        export.compose(raw)


def test_payload_limit():
    with pytest.raises(export.CanonicalExportError, match="byte limit"):
        export.compose(b" " * (export.MAX_BYTES + 1))


def test_audit_precedence_over_schema_and_profile():
    value = request()
    value["document"]["sections"] = []
    value["document"]["language"] = "x"
    value["authorization"]["options"]["lang"] = "pt-BR"
    value["authorization"]["profile"] = "html"
    with pytest.raises(export.CanonicalAuditError):
        export.compose(payload(value))


def test_schema_precedes_profile_pair_and_source_identity_checks():
    value = request()
    value["document"]["title"] = ""
    value["authorization"]["profile"] = "html"
    value["source"]["document_id"] = "different-id"
    with pytest.raises(export.CanonicalSchemaError):
        export.compose(payload(value))


def test_profile_pair_is_checked_after_schema():
    value = request()
    value["authorization"]["profile"] = "html"
    with pytest.raises(export.CanonicalProfileError):
        export.compose(payload(value))


def test_canonical_metadata_extensions_and_schema_version_are_not_restricted():
    value = request()
    value["document"]["schema_version"] = "producer-extension"
    value["document"]["metadata"]["custom"] = {"extra": [1, 2]}
    result = export.compose(payload(value))
    assert json.loads(result.receipt)["normalized_document"]["metadata"]["custom"] == {
        "extra": [1, 2]
    }


def test_preserves_pinned_schema_unconstrained_block_children_compatibility():
    # ADR-0026 enforces actual schema constraints; changing this needs Docstruct
    # ownership and an explicit compatibility decision, not a Toolbox schema fork.
    value = request()
    value["document"]["sections"][0]["blocks"][0]["children"] = [
        {"id": "extension", "type": "custom-extension"}
    ]
    result = export.compose(payload(value))
    child = json.loads(result.receipt)["normalized_document"]["sections"][0]["blocks"][0]
    assert child["children"] == [{"id": "extension", "type": "custom-extension"}]


def test_numeric_table_normalization_precedes_strict_schema_validation():
    value = request()
    value["document"]["sections"][0]["blocks"].append(
        {"id": "table1", "type": "table", "rows": [["Count"], [3]]}
    )
    original = deepcopy(value)
    result = export.compose(payload(value))
    table = json.loads(result.receipt)["normalized_document"]["sections"][0]["blocks"][-1]
    assert table["rows"] == [["Count"], ["3"]]
    assert table["table_ast"]["body"][-1]["cells"][0]["text"] == "3"
    assert value == original


def test_audit_warnings_preserve_structured_findings_for_core_localization():
    value = request()
    value["document"]["sections"][0]["blocks"].append({"id": "img1", "type": "image"})
    result = export.compose(payload(value))
    assert json.loads(result.receipt)["warnings"] == [
        {
            "message_id": "Image {block_id} has no alt-text.",
            "parameters": {"block_id": "img1"},
        }
    ]


@pytest.mark.parametrize(
    "fixture",
    [
        "revision",
        "profile",
        "options",
        "normalized-document",
        "transformation",
        "artifact",
        "digest",
    ],
)
def test_wire_substitution_fixtures(fixture):
    case = load(f"substitution/{fixture}.json")
    with pytest.raises(export.CanonicalExportError) as caught:
        export.verify_composition(
            export.encode(case["request"]),
            export.encode(case["receipt"]),
            case["artifact_utf8"].encode("utf-8"),
            expected_evidence_digest=case["expected_evidence_digest"],
        )
    assert caught.value.code == case["error"]["code"]


def test_pinned_dependency_and_incompatible_runtime_are_explicit(monkeypatch):
    original = export.version
    monkeypatch.setattr(
        export, "version", lambda name: "0.7.0" if name == "acessilia-docstruct" else original(name)
    )
    with pytest.raises(export.CanonicalRendererError, match="Unsupported Docstruct"):
        export.compose(payload(request()))


def test_failed_renderer_never_retries_or_returns_success():
    source = payload(request("pdf_ua"))
    renderer = Mock(side_effect=export.CanonicalRendererError("rejected"))
    with pytest.raises(export.CanonicalRendererError, match="rejected"):
        export.compose(source, renderer=renderer)
    renderer.assert_called_once()


@pytest.mark.parametrize("cancel_at", [1, 2, 3])
def test_cancellation_before_gate_before_ast_or_after_render_returns_no_receipt(cancel_at):
    from acessilia_toolbox.core.errors import OperationCancelledError

    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == cancel_at:
            raise OperationCancelledError("cancelled")

    renderer = Mock(
        return_value=export.RenderedArtifact(
            b"%PDF-mock",
            "test",
            {"version": "test"},
        )
    )
    with pytest.raises(OperationCancelledError):
        export.compose(payload(request("pdf_ua")), renderer=renderer, check_cancelled=check)
    assert renderer.call_count == (1 if cancel_at == 3 else 0)


@pytest.mark.parametrize(
    "provider_class,output_format,path,content",
    [
        (PandocDocxProvider, "docx", "/render/docx", b"PK\x03\x04mock"),
        (PandocPdfUaProvider, "pdf_ua", "/render", b"%PDF-mock"),
    ],
)
def test_reuses_existing_pandoc_adapter_contract(
    provider_class,
    output_format,
    path,
    content,
    monkeypatch,
):
    from acessilia_toolbox.core.provider import ProviderDescriptor

    adapter = provider_class(
        ProviderDescriptor(
            id="test-pandoc",
            version="test",
            endpoint="http://renderer.test",
            capabilities=[f"document.export.{output_format}@1"],
        )
    )
    calls = []

    def handle(req):
        calls.append(req.url.path)
        if req.url.path == path:
            assert b"pandoc-api-version" in req.content
            return httpx.Response(200, content=content)
        return httpx.Response(200, json=dict.fromkeys(adapter.VERSION_KEYS, "test"))

    monkeypatch.setattr(
        adapter,
        "_client",
        lambda: httpx.Client(
            base_url=adapter.base_url,
            transport=httpx.MockTransport(handle),
        ),
    )
    source = payload(request(output_format))
    result = export.compose(source, renderer=export.pandoc_renderer(adapter))
    assert calls == [path, "/version"]
    assert result.artifact == content
    assert json.loads(result.receipt)["renderer"]["provider"] == "test-pandoc"


def test_fixtures_are_consumable_as_json_and_bytes_without_toolbox_or_docstruct():
    # This oracle uses only published JSON/bytes and generic schema/hash operations.
    import hashlib

    request_schema = json.loads((ROOT / "schemas/canonical-export-request@1.json").read_text())
    receipt_schema = json.loads((ROOT / "schemas/canonical-export-receipt@1.json").read_text())
    canonical_schema = json.loads(
        (ROOT / "contract/canonical-export@1/docstruct-schema.json").read_text()
    )
    manifest = load("manifest.json")
    for name, expected_hash in manifest["files"].items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == expected_hash
    value = load("positive/request.json")
    jsonschema.validate(value, request_schema)
    jsonschema.validate(load("positive/receipt.json"), receipt_schema)
    jsonschema.validate(load("positive/normalized.json"), canonical_schema)
    for negative in (FIXTURES / "negative").glob("*.json"):
        case = json.loads(negative.read_text())
        jsonschema.validate(case["request"], request_schema)
        if case["error"]["code"] == "canonical_schema_invalid":
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(case["request"]["document"], canonical_schema)
