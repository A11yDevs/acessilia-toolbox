"""docling-ocr adapter behavior, exercised over a simulated transport."""
# mypy: disable-error-code="index"

import copy
import re
from collections.abc import Callable

import httpx
import pytest

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.provider import ProviderDescriptor
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers.docling_ocr import DoclingOcrProvider

SAMPLE_RESPONSE = {
    "document": {
        "json_content": {
            "schema_name": "DoclingDocument",
            "version": "1.0",
            "name": "test",
            "texts": [
                {
                    "self_ref": "#/texts/0",
                    "label": {"value": "paragraph"},
                    "text": "Este é um texto de teste em português.",
                    "confidence": 0.95,
                    "prov": [{"page": 1, "bbox": [50, 50, 500, 100]}],
                },
                {
                    "self_ref": "#/texts/1",
                    "label": {"value": "paragraph"},
                    "text": "Segundo parágrafo com mais conteúdo.",
                    "confidence": 0.90,
                    "prov": [{"page": 1, "bbox": [50, 120, 500, 200]}],
                },
            ],
            "groups": [],
            "pictures": [],
            "tables": [],
            "pages": {
                "1": {"size": {"width": 595, "height": 842}},
            },
        }
    },
    "status": "success",
    "errors": [],
    "processing_time": 2.0,
    "timings": {},
    "confidence": 0.95,
}


def descriptor(**overrides: object) -> ProviderDescriptor:
    base = {
        "id": "docling-ocr",
        "version": "1.32",
        "endpoint": "http://docling-serve:5001",
        "capabilities": ["document.ocr"],
        "timeout_seconds": 5.0,
    }
    return ProviderDescriptor.model_validate({**base, **overrides})


def provider_with(handler: Callable[[httpx.Request], httpx.Response]) -> DoclingOcrProvider:
    adapter = DoclingOcrProvider(descriptor())
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


def convert_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/version":
        return httpx.Response(
            200,
            json={
                "docling-serve": "1.32.0",
                "docling": "2.124.0",
                "docling-core": "2.93.0",
            },
        )
    return httpx.Response(200, json=SAMPLE_RESPONSE)


def json_handler(body: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return convert_handler(request)
        return httpx.Response(200, json=body)

    return handler


def extract(adapter: DoclingOcrProvider) -> ExtractionResult:
    return adapter.execute(
        "document.ocr",
        b"fake-image-data",
        filename="scan.png",
        media_type="image/png",
    )


class TestDoclingOcrProvider:
    def test_extraction_returns_ocr_items(self) -> None:
        extraction = extract(provider_with(convert_handler))

        assert extraction.backend == "docling"
        assert extraction.version == "1.32.0"
        assert extraction.document["item_count"] == 2

    def test_ocr_items_have_text_and_confidence(self) -> None:
        extraction = extract(provider_with(convert_handler))
        items = extraction.document["items"]

        assert items[0]["text"] == "Este é um texto de teste em português."
        assert items[0]["confidence"] == 0.95
        assert items[1]["text"] == "Segundo parágrafo com mais conteúdo."

    def test_ocr_items_have_page_and_bbox(self) -> None:
        extraction = extract(provider_with(convert_handler))
        items = extraction.document["items"]

        assert items[0]["page"] == 1
        assert len(items[0]["bbox"]) == 4

    def test_docling_dict_bbox_becomes_top_left_list(self) -> None:
        """#116: docling-serve's {l,t,r,b,coord_origin} box, flipped by page height."""
        response = copy.deepcopy(SAMPLE_RESPONSE)
        texts = response["document"]["json_content"]["texts"]
        texts[0]["prov"] = [{
            "page_no": 1,
            "page": 9,
            "bbox": {"l": 285.3, "t": 522.0, "r": 650.0, "b": 471.0, "coord_origin": "BOTTOMLEFT"},
        }]
        texts[1]["prov"] = [{
            "page_no": 1,
            "bbox": {"l": 10, "t": 20, "r": 30, "b": 40, "coord_origin": "TOPLEFT"},
        }]

        items = extract(provider_with(json_handler(response))).document["items"]

        # page_no wins over page; ocr-result@1 wants [left, top, right, bottom].
        assert items[0]["page"] == 1
        assert items[0]["bbox"] == [285.3, 320.0, 650.0, 371.0]
        assert items[1]["bbox"] == [10.0, 20.0, 30.0, 40.0]

    def test_an_unplaceable_box_keeps_its_text(self) -> None:
        response = copy.deepcopy(SAMPLE_RESPONSE)
        content = response["document"]["json_content"]
        content["pages"] = {}
        content["texts"][0]["prov"] = [{
            "page_no": 1,
            "bbox": {"l": 1, "t": 9, "r": 5, "b": 2, "coord_origin": "BOTTOMLEFT"},
        }]
        content["texts"][1]["prov"] = []

        items = extract(provider_with(json_handler(response))).document["items"]

        assert [item["bbox"] for item in items] == [[], []]
        assert [item["page"] for item in items] == [1, 1]
        assert items[0]["text"] == "Este é um texto de teste em português."

    def test_full_text_concatenates_items(self) -> None:
        extraction = extract(provider_with(convert_handler))

        assert "Este é um texto" in extraction.document["full_text"]
        assert "Segundo parágrafo" in extraction.document["full_text"]

    def test_empty_response_returns_no_items(self) -> None:
        empty = dict(SAMPLE_RESPONSE)
        empty["document"]["json_content"]["texts"] = []
        empty["document"]["json_content"]["groups"] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/version":
                return httpx.Response(200, json={"docling-serve": "1.32.0"})
            return httpx.Response(200, json=empty)

        extraction = extract(provider_with(handler))
        assert extraction.document["item_count"] == 0
        assert extraction.document["items"] == []

    def test_timeout_raises_provider_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.TimeoutException("timed out")

        with pytest.raises(ProviderTimeoutError):
            extract(provider_with(handler))

    def test_http_error_raises_provider_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(422)

        with pytest.raises(ProviderExecutionError):
            extract(provider_with(handler))

    def test_connection_error_raises_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        with pytest.raises(ProviderUnavailableError):
            extract(provider_with(handler))

    def test_health_returns_healthy(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": "ok"})

        adapter = provider_with(handler)
        health = adapter.health()
        assert health.healthy is True
        assert health.provider == "docling-ocr"

    def test_health_returns_unhealthy_on_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        adapter = provider_with(handler)
        health = adapter.health()
        assert health.healthy is False

    def test_versions_returns_component_info(self) -> None:
        adapter = provider_with(convert_handler)
        versions = adapter.versions()
        assert versions["provider"] == "1.32.0"

    def test_create_adapter_factory(self) -> None:
        adapter = create_adapter(descriptor())
        assert isinstance(adapter, DoclingOcrProvider)

    def test_configuration_includes_ocr_params(self) -> None:
        extraction = extract(provider_with(convert_handler))
        assert extraction.configuration["capability"] == "document.ocr"
        assert extraction.configuration["force_ocr"] is True
        assert extraction.configuration["ocr_lang"] == "pt-BR"

    def test_label_as_string_not_dict(self) -> None:
        response = dict(SAMPLE_RESPONSE)
        jc = response["document"]["json_content"]
        jc["texts"] = [
            {
                "self_ref": "#/texts/0",
                "label": "paragraph",
                "text": "Texto simples.",
                "confidence": 0.9,
                "prov": [{"page": 1, "bbox": [0, 0, 100, 50]}],
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/version":
                return httpx.Response(200, json={"docling-serve": "1.32.0"})
            return httpx.Response(200, json=response)

        extraction = extract(provider_with(handler))
        assert extraction.document["item_count"] == 1
        assert extraction.document["items"][0]["text"] == "Texto simples."


def capture_convert(sent: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/version":
            sent.append(request)
        return convert_handler(request)

    return handler


def sent_ocr_langs(request: httpx.Request) -> list[str]:
    """The ``ocr_lang`` form values of a multipart request."""
    body = request.read().decode("utf-8", errors="replace")
    parts = body.split('name="ocr_lang"')[1:]
    return [part.split("\r\n\r\n", 1)[1].split("\r\n", 1)[0] for part in parts]


def extract_with(adapter: DoclingOcrProvider, **parameters: object) -> ExtractionResult:
    return adapter.execute(
        "document.ocr",
        b"fake-image-data",
        filename="scan.png",
        media_type="image/png",
        parameters=parameters,
    )


class TestOcrLanguage:
    """ocr_lang is BCP 47; docling-serve gets it behind ``iso:`` and maps it
    onto whichever OCR engine it selects."""

    @pytest.mark.parametrize(
        ("requested", "sent"),
        [
            ("pt-BR", ["iso:pt-BR"]),
            ("pt", ["iso:pt"]),
            ("por", ["iso:por"]),
            ("en-US", ["iso:en-US"]),
            ("zh", ["iso:zh"]),
            ("zh-Hans-CN", ["iso:zh-Hans-CN"]),
            ("zh-Hant-TW", ["iso:zh-Hant-TW"]),
            ("sr-Latn", ["iso:sr-Latn"]),
            ("fil-PH", ["iso:fil-PH"]),
            ("en-u-ca-gregory", ["iso:en-u-ca-gregory"]),
            (" iso:de ", ["iso:de"]),
            ("ISO:de", ["iso:de"]),
            (["pt-BR", "en"], ["iso:pt-BR", "iso:en"]),
        ],
    )
    def test_requested_language_is_sent_behind_the_iso_prefix(
        self, requested: object, sent: list[str]
    ) -> None:
        requests: list[httpx.Request] = []
        extraction = extract_with(provider_with(capture_convert(requests)), ocr_lang=requested)
        assert sent_ocr_langs(requests[0]) == sent
        assert extraction.configuration["ocr_lang"] == requested
        assert extraction.configuration["docling_ocr_lang"] == sent

    def test_default_language_is_brazilian_portuguese(self) -> None:
        requests: list[httpx.Request] = []
        extraction = extract(provider_with(capture_convert(requests)))
        assert sent_ocr_langs(requests[0]) == ["iso:pt-BR"]
        assert extraction.configuration["ocr_lang"] == "pt-BR"
        assert extraction.document["language"] == "pt-BR"

    @pytest.mark.parametrize(
        ("requested", "language"),
        [("en-US", "en-US"), ("iso:de", "de"), (["fr", "en"], "fr")],
    )
    def test_document_declares_the_requested_language(
        self, requested: object, language: str
    ) -> None:
        extraction = extract_with(provider_with(convert_handler), ocr_lang=requested)
        assert extraction.document["language"] == language

    @pytest.mark.parametrize(
        "bad",
        [
            "", "iso:", "pt BR", "pt_BR", "ch_sim", "português", "x-private", "e",
            42, [], ["pt", None],
        ],
    )
    def test_malformed_language_is_invalid_input_before_conversion(self, bad: object) -> None:
        requests: list[httpx.Request] = []
        with pytest.raises(InvalidInputError):
            extract_with(provider_with(capture_convert(requests)), ocr_lang=bad)
        assert requests == []

    def test_missing_task_result_names_the_languages_sent(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404,
                json={"detail": "Task result not found. Please wait for a completion status."},
            )

        with pytest.raises(ProviderExecutionError, match="ocr_lang sent: iso:pt-BR"):
            extract(provider_with(handler))


EXPECTED_OPTIONS = {
    "pipeline": "standard",
    "do_formula_enrichment": False,
    "do_code_enrichment": False,
    "do_picture_classification": False,
    "do_picture_description": False,
    "do_chart_extraction": False,
}


def sent_form_fields(request: httpx.Request) -> dict[str, str]:
    """The multipart form fields of a request, as sent on the wire."""
    body = request.read().decode("utf-8", errors="replace")
    return dict(re.findall(r'name="([^"]+)"\r\n\r\n([^\r]*)\r\n', body))


def test_request_names_the_standard_pipeline_and_disables_enrichments() -> None:
    requests: list[httpx.Request] = []
    extract(provider_with(capture_convert(requests)))

    fields = sent_form_fields(requests[0])
    assert fields["to_formats"] == "json"
    assert fields["force_ocr"] == "true"
    for name, value in EXPECTED_OPTIONS.items():
        expected = str(value).lower() if isinstance(value, bool) else value
        assert fields[name] == expected


def test_configuration_records_the_options_sent() -> None:
    requests: list[httpx.Request] = []
    extraction = extract(provider_with(capture_convert(requests)))

    fields = sent_form_fields(requests[0])
    configuration = extraction.configuration
    for name, value in EXPECTED_OPTIONS.items():
        assert configuration[name] == value
        expected = str(value).lower() if isinstance(value, bool) else value
        assert fields[name] == expected


def test_request_parameters_cannot_change_the_convert_options() -> None:
    requests: list[httpx.Request] = []
    extraction = extract_with(
        provider_with(capture_convert(requests)),
        pipeline="vlm",
        do_picture_description=True,
    )

    fields = sent_form_fields(requests[0])
    assert fields["pipeline"] == "standard"
    assert fields["do_picture_description"] == "false"
    assert extraction.configuration["pipeline"] == "standard"
    assert extraction.configuration["do_picture_description"] is False
