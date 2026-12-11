"""E2E smoke tests against a remote Acessilia Toolbox.

Requires TOOLBOX_BASE_URL to be set (e.g. https://www.acessilia3.inf.ufg.br/toolbox).
Skipped automatically when the variable is absent — never blocks the local suite.
Set TOOLBOX_API_KEY too when the server requires authentication: every request
then carries it as a Bearer token. Both can live in .env.e2e (copy
.env.e2e.example), which tests/e2e/target.py reads; the environment takes precedence.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.target import e2e_setting

pytestmark = pytest.mark.e2e

TOOLBOX_BASE_URL = e2e_setting("TOOLBOX_BASE_URL").rstrip("/")
TOOLBOX_API_KEY = e2e_setting("TOOLBOX_API_KEY")
DATASET_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "dataset" / "input"


def _skip_if_no_url() -> str:
    if not TOOLBOX_BASE_URL:
        pytest.skip("TOOLBOX_BASE_URL not set — skipping E2E tests")
    return TOOLBOX_BASE_URL


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOOLBOX_API_KEY}"} if TOOLBOX_API_KEY else {}


def _get(url: str, **kwargs: Any) -> httpx.Response:
    return httpx.get(url, headers=_headers(), **kwargs)


def _post(url: str, **kwargs: Any) -> httpx.Response:
    return httpx.post(url, headers=_headers(), **kwargs)


def _pick_pdf() -> Path:
    """Pick a small fixture or generate a deterministic two-page PDF."""
    pdfs = sorted(p for p in DATASET_DIR.glob("*.pdf") if p.stat().st_size < 500_000)
    if pdfs:
        return pdfs[0]

    try:
        import fitz
    except ImportError:
        pytest.skip("PyMuPDF is required to generate the E2E PDF fixture")

    generated = Path(tempfile.gettempdir()) / "acessilia-toolbox-e2e.pdf"
    if not generated.exists():
        document = fitz.open()
        for number in (1, 2):
            page = document.new_page()
            page.insert_text((72, 72), f"Acessilia Toolbox E2E page {number}")
        document.save(generated)
        document.close()
    return generated


# ──────────────────────────────────────────────
# Tests
# ──────────────────────────────────────────────


class TestHealth:
    """GET /v1/health"""

    def test_health_returns_200(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/health", timeout=10)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "healthy"

    def test_health_returns_version(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/health", timeout=10)
        data = resp.json()
        assert "version" in data


class TestCapabilities:
    """GET /v1/capabilities"""

    def test_list_capabilities_returns_list(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/capabilities", timeout=10)
        assert resp.status_code == 200
        caps = resp.json()
        assert isinstance(caps, list)
        assert len(caps) > 0

    def test_document_structure_extract_is_present(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/capabilities", timeout=10)
        ids = [c["id"] for c in resp.json()]
        assert "document.structure.extract" in ids


class TestProviders:
    """GET /v1/providers"""

    def test_list_providers_returns_list(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/providers", timeout=10)
        assert resp.status_code == 200
        providers = resp.json()
        assert isinstance(providers, list)
        assert len(providers) > 0

    def test_docling_provider_is_healthy(self) -> None:
        base = _skip_if_no_url()
        # Health is checked via the dedicated endpoint, not embedded in /v1/providers
        resp = _get(f"{base}/v1/providers/docling/health", timeout=10)
        assert resp.status_code == 200
        data = resp.json()
        assert data["healthy"] is True


class TestExtraction:
    """POST /v1/capabilities/document.structure.extract:execute"""

    def test_extract_returns_succeeded(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/document.structure.extract:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"language": "pt-BR", "provider": "docling"},
                timeout=300,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "succeeded"

    def test_extract_returns_elements(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/document.structure.extract:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"language": "pt-BR", "provider": "docling"},
                timeout=300,
            )
        data = resp.json()
        elements = data.get("document", {}).get("elements", [])
        assert len(elements) > 0

    def test_extract_returns_provenance(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/document.structure.extract:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"language": "pt-BR", "provider": "docling"},
                timeout=300,
            )
        data = resp.json()
        prov = data.get("provenance", {})
        assert "duration_ms" in prov
        assert "provider_version" in prov


class TestArtifacts:
    """POST /v1/artifacts + GET /v1/artifacts/{id}

    Skipped when the artifact store is not configured (e.g. MinIO unreachable).
    """

    def _store_or_skip(self, base: str, pdf_path: Path) -> str:
        """Try to store an artifact; skip tests if storage is not configured."""
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/artifacts",
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=30,
            )
        if resp.status_code == 500:
            detail = resp.json().get("message", "")
            if "no artifact storage provider" in detail:
                pytest.skip("artifact store not configured on this server")
        assert resp.status_code == 200, f"store failed: {resp.text}"
        artifact_id = resp.json().get("artifact_id", "")
        assert artifact_id, "No artifact_id in response"
        return artifact_id

    def test_store_and_retrieve_artifact(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        artifact_id = self._store_or_skip(base, pdf_path)

        retrieve_resp = _get(f"{base}/v1/artifacts/{artifact_id}", timeout=30)
        assert retrieve_resp.status_code == 200
        assert len(retrieve_resp.content) > 0

    def test_extract_by_artifact_id(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        artifact_id = self._store_or_skip(base, pdf_path)

        resp = _post(
            f"{base}/v1/capabilities/document.structure.extract:execute",
            data={
                "artifact_id": artifact_id,
                "language": "pt-BR",
                "provider": "docling",
            },
            timeout=300,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "succeeded"


class TestPddl:
    """GET /v1/planning/domain + /v1/planning/predicates"""

    def test_domain_endpoint(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/planning/domain", timeout=10)
        assert resp.status_code == 200

    def test_predicates_endpoint(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/planning/predicates", timeout=10)
        assert resp.status_code == 200


class TestPdfSplit:
    """POST /v1/capabilities/pdf.split:execute"""

    def test_split_returns_page_collection(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.split:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "succeeded"
        doc = data["document"]
        assert doc["page_count"] >= 1
        assert len(doc["pages"]) == doc["page_count"]

    def test_split_each_page_has_required_fields(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.split:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
        data = resp.json()
        for page in data["document"]["pages"]:
            assert "page_number" in page
            assert "width" in page
            assert "height" in page
            assert "image_bytes_base64" in page
            assert "size_bytes" in page
            assert page["image_bytes_base64"][:4] == "iVBO"

    def test_split_page_numbers_are_sequential(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.split:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
        data = resp.json()
        numbers = [p["page_number"] for p in data["document"]["pages"]]
        assert numbers == list(range(1, len(numbers) + 1))

    def test_split_respects_max_pages_parameter(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.split:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"parameters": '{"max_pages": 1}'},
                timeout=120,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["document"]["page_count"] == 1

    def test_split_returns_provenance(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.split:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                timeout=120,
            )
        data = resp.json()
        prov = data.get("provenance", {})
        assert "duration_ms" in prov
        assert "provider_version" in prov


class TestPdfRender:
    """POST /v1/capabilities/pdf.render:execute with version=1 (legacy contract)"""

    def test_render_returns_png_image(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 1}'},
                timeout=120,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "succeeded"
        doc = data["document"]
        assert doc["page_number"] == 1
        assert doc["width"] > 0
        assert doc["height"] > 0
        assert doc["size_bytes"] > 0
        assert doc["image_bytes_base64"][:4] == "iVBO"

    def test_render_respects_page_number(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 2}'},
                timeout=120,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["document"]["page_number"] == 2

    def test_render_out_of_range_returns_error(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 999}'},
                timeout=120,
            )
        assert resp.status_code != 200

    def test_render_respects_dpi(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            low_resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 1, "dpi": 72}'},
                timeout=120,
            )
        with open(pdf_path, "rb") as f:
            high_resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 1, "dpi": 300}'},
                timeout=120,
            )
        low_size = low_resp.json()["document"]["size_bytes"]
        high_size = high_resp.json()["document"]["size_bytes"]
        assert low_size < high_size

    def test_render_returns_provenance(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"version": "1", "parameters": '{"page_number": 1}'},
                timeout=120,
            )
        data = resp.json()
        prov = data.get("provenance", {})
        assert "duration_ms" in prov
        assert "provider_version" in prov


class TestPdfRenderV3:
    """POST /v1/capabilities/pdf.render:execute

    A request without a version runs the latest published version
    (``pdf.render@3``); ``version=2`` keeps the published ``artifact/image@2``
    contract. The PNG is stored by reference, so these need the artifact store.
    """

    def _render(self, base: str, parameters: str, version: int | None = None) -> dict:
        pdf_path = _pick_pdf()
        data = {"parameters": parameters}
        if version is not None:
            data["version"] = str(version)
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data=data,
                timeout=120,
            )
        if resp.status_code == 500 and "no artifact storage provider" in resp.text:
            pytest.skip("artifact store not configured on this server")
        assert resp.status_code == 200, resp.text
        return dict(resp.json())

    def test_default_version_stores_the_png_by_reference(self) -> None:
        base = _skip_if_no_url()
        data = self._render(base, '{"page_number": 1, "dpi": 72}')

        assert data["provenance"]["capability_version"] == 3
        doc = data["document"]
        assert "image_bytes_base64" not in doc
        assert doc["applied"] is True
        assert set(doc["binding"]) == {"request_fingerprint", "input_digest", "versions"}
        assert doc["width_px"] > 0 and doc["height_px"] > 0
        assert doc["artifact_id"] in [a["artifact_id"] for a in data["artifacts"]]
        png = _get(f"{base}/v1/artifacts/{doc['artifact_id']}", timeout=30)
        assert png.status_code == 200
        assert png.content[:4] == b"\x89PNG"

    def test_version_2_keeps_the_published_image_2_contract(self) -> None:
        base = _skip_if_no_url()
        data = self._render(base, '{"page_number": 1, "dpi": 72}', version=2)

        assert data["provenance"]["capability_version"] == 2
        doc = data["document"]
        assert "applied" not in doc and "binding" not in doc
        assert doc["artifact_id"] in [a["artifact_id"] for a in data["artifacts"]]

    def test_shrink_to_already_within_the_scale_renders_nothing(self) -> None:
        base = _skip_if_no_url()
        data = self._render(base, '{"page_number": 1, "dpi": 36, "shrink_to": 0.9}')

        doc = data["document"]
        assert doc["applied"] is False
        assert doc["no_op_reason"] == "already_within_scale"
        assert "artifact_id" not in doc

    def test_clip_and_max_side_are_reported(self) -> None:
        base = _skip_if_no_url()
        data = self._render(
            base,
            '{"page_number": 1, "max_side": 64,'
            ' "clip": {"left": 0, "top": 0, "right": 100, "bottom": 50}}',
        )

        doc = data["document"]
        assert doc["clip"] == {"left": 0, "top": 0, "right": 100, "bottom": 50}
        assert max(doc["width_px"], doc["height_px"]) == 64

    def test_an_unusable_raw_clip_is_one_400_and_never_a_no_op(self) -> None:
        base = _skip_if_no_url()
        pdf_path = _pick_pdf()
        with open(pdf_path, "rb") as f:
            resp = _post(
                f"{base}/v1/capabilities/pdf.render:execute",
                files={"file": (pdf_path.name, f, "application/pdf")},
                data={"parameters": (
                    '{"raw_clip": {"left": 100000, "top": 0, "right": 100050,'
                    ' "bottom": 50, "coord_origin": "TOPLEFT"}}'
                )},
                timeout=120,
            )

        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "invalid_input"
        assert body["details"]["reason"] == "unusable_clip"


class TestNewCapabilitiesInListing:
    """Verify the new capabilities appear in the listing."""

    def test_pdf_split_is_listed(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/capabilities", timeout=10)
        ids = [c["id"] for c in resp.json()]
        assert "pdf.split" in ids

    def test_pdf_render_is_listed(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/capabilities", timeout=10)
        ids = [c["id"] for c in resp.json()]
        assert "pdf.render" in ids

    def test_pymupdf_provider_is_listed(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/providers", timeout=10)
        ids = [p["id"] for p in resp.json()]
        assert "pymupdf-pdf" in ids

    def test_pymupdf_provider_is_healthy(self) -> None:
        base = _skip_if_no_url()
        resp = _get(f"{base}/v1/providers/pymupdf-pdf/health", timeout=10)
        assert resp.status_code == 200
        data = resp.json()
        assert data["healthy"] is True
