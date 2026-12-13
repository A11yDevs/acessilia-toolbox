"""math-speech adapter behavior, exercised over a simulated sidecar."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import jsonschema
import pytest
import yaml

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderNotBoundError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.executor import CapabilityExecutor
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderRegistry
from acessilia_toolbox.providers import create_adapter
from acessilia_toolbox.providers import math_speech as math_speech_module
from acessilia_toolbox.providers.math_speech import DOCSTRUCT_VERSION, MathSpeechProvider
from acessilia_toolbox.providers.mathml_latex import mathml_to_latex

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSION_ANSWER = {
    "version": "1.0.0",
    "mathjax": "3.2.2",
    "mathcat": "0.7.6-rc.4 (95892ab)",
    "node": "22.23.3",
    "capability": "math.convert,math.verbalize",
}
MATHML = '<math xmlns="http://www.w3.org/1998/Math/MathML"><mfrac><mi>a</mi><mi>b</mi></mfrac></math>'


def descriptor() -> ProviderDescriptor:
    return ProviderDescriptor.model_validate(
        {
            "id": "math-speech",
            "version": "1.0",
            "transport": "http",
            "endpoint": "http://math-speech:5009",
            "capabilities": ["math.convert", "math.verbalize"],
            "timeout_seconds": 5.0,
        }
    )


class Sidecar:
    """Records requests and answers like the math-speech server."""

    def __init__(self, status: int = 200, answer: object | None = None) -> None:
        self.status = status
        self.answer = answer
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json=VERSION_ANSWER)
        body = json.loads(request.content)
        self.requests.append((request.url.path, body))
        if self.answer is not None or self.status != 200:
            return httpx.Response(self.status, json=self.answer)
        if request.url.path == "/convert":
            return httpx.Response(200, json={"latex": body["latex"], "mathml": MATHML})
        spoken = {"mathml": MATHML, "speech": "a sobre b", "language": "pt-BR"}
        return httpx.Response(200, json=spoken)


def provider_with(handler) -> MathSpeechProvider:
    adapter = MathSpeechProvider(descriptor())
    transport = httpx.MockTransport(handler)
    adapter._client = lambda timeout=None: httpx.Client(  # type: ignore[method-assign]
        transport=transport, base_url=adapter.base_url
    )
    return adapter


def run(
    adapter: MathSpeechProvider,
    capability: str,
    expression: str,
    *,
    capability_version: int = 1,
    **params: object,
):
    return adapter.execute(
        capability,
        expression.encode("utf-8"),
        filename="expression.txt",
        media_type="text/plain",
        parameters=params or None,
        capability_version=capability_version,
    )


def schema(name: str) -> dict:
    return json.loads((PROJECT_ROOT / "schemas" / name).read_text(encoding="utf-8"))


class TestConvert:
    def test_latex_to_mathml_goes_through_the_sidecar(self) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), "math.convert", r"\frac{a}{b}")

        assert sidecar.requests == [("/convert", {"latex": r"\frac{a}{b}"})]
        assert result.document == {
            "latex": r"\frac{a}{b}",
            "mathml": MATHML,
            "direction": "latex-to-mathml",
        }
        assert result.version == "1.0.0"
        jsonschema.validate(result.document, schema("mathml@1.json"))

    def test_json_payload_reads_the_latex_field(self) -> None:
        sidecar = Sidecar()
        provider_with(sidecar).execute(
            "math.convert",
            json.dumps({"latex": "x^2+1", "confidence": 0.9}).encode(),
            filename="expression.json",
            media_type="application/json",
        )
        assert sidecar.requests == [("/convert", {"latex": "x^2+1"})]

    def test_mathml_to_latex_stays_in_process(self) -> None:
        def no_network(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request to {request.url}")

        result = run(provider_with(no_network), "math.convert", MATHML, direction="mathml-to-latex")

        assert result.document["direction"] == "mathml-to-latex"
        assert result.document["mathml"] == MATHML
        assert r"\frac" in result.document["latex"]

    def test_unconvertible_mathml_fails_loudly(self) -> None:
        def no_network(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request to {request.url}")

        table = "<math><mtable><mtr><mtd><mi>x</mi></mtd></mtr></mtable></math>"
        with pytest.raises(ProviderExecutionError, match="mtable"):
            run(provider_with(no_network), "math.convert", table, direction="mathml-to-latex")

    def test_unserved_capability_is_not_bound(self) -> None:
        with pytest.raises(ProviderNotBoundError):
            run(provider_with(Sidecar()), "chem.convert", "x")

    def test_unknown_direction_is_rejected_before_calling(self) -> None:
        sidecar = Sidecar()
        with pytest.raises(InvalidInputError, match="direction"):
            run(provider_with(sidecar), "math.convert", "x", direction="latex-mathml")
        assert sidecar.requests == []


class TestVerbalize:
    def test_speaks_pt_br_with_default_style(self) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), "math.verbalize", r"\frac{a}{b}")

        expected_body = {
            "latex": r"\frac{a}{b}",
            "language": "pt-BR",
            "style": "ClearSpeak",
            "verbosity": "Medium",
        }
        assert sidecar.requests == [("/speak", expected_body)]
        assert result.document == {
            "latex": r"\frac{a}{b}",
            "verbalized": "a sobre b",
            "language": "pt-BR",
        }
        assert result.configuration["style"] == "ClearSpeak"
        jsonschema.validate(result.document, schema("verbalized@1.json"))

    def test_style_and_verbosity_are_forwarded(self) -> None:
        sidecar = Sidecar()
        run(provider_with(sidecar), "math.verbalize", "x", style="SimpleSpeak", verbosity="Verbose")
        _, body = sidecar.requests[0]
        assert (body["style"], body["verbosity"]) == ("SimpleSpeak", "Verbose")

    def test_unknown_style_is_rejected_before_calling(self) -> None:
        sidecar = Sidecar()
        with pytest.raises(InvalidInputError, match="style"):
            run(provider_with(sidecar), "math.verbalize", "x", style="Shout")
        assert sidecar.requests == []


class TestV1Legacy:
    """``@1`` is a strict raw-LaTeX passthrough: no delimiter stripping, no
    named-operator rewrite, exactly as before Toolbox #280."""

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    def test_delimited_input_reaches_the_sidecar_unstripped(self, capability: str) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), capability, r"$\frac{a}{b}$", capability_version=1)
        _, body = sidecar.requests[0]
        assert body["latex"] == r"$\frac{a}{b}$"
        assert result.document["latex"] == r"$\frac{a}{b}$"

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize("environment", ["equation", "equation*"])
    def test_equation_environment_reaches_the_sidecar_unstripped(
        self, capability: str, environment: str
    ) -> None:
        wrapped = rf"\begin{{{environment}}}\frac{{a}}{{b}}\end{{{environment}}}"
        sidecar = Sidecar()
        result = run(provider_with(sidecar), capability, wrapped, capability_version=1)
        _, body = sidecar.requests[0]
        assert body["latex"] == wrapped
        assert result.document["latex"] == wrapped

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    def test_spaced_named_operator_is_not_rewritten(self, capability: str) -> None:
        sidecar = Sidecar()
        spaced = r"\operatorname{D o m}(x)"
        result = run(provider_with(sidecar), capability, spaced, capability_version=1)
        _, body = sidecar.requests[0]
        assert body["latex"] == spaced
        assert result.document["latex"] == spaced

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    def test_reported_components_omit_docstruct(self, capability: str) -> None:
        result = run(provider_with(Sidecar()), capability, r"\frac{a}{b}", capability_version=1)
        assert "docstruct" not in result.reported_components


class TestV2Preparation:
    """``@2`` absorbs ``bare_latex`` and ``normalize_named_operators`` before
    the sidecar call, for ``math.convert``'s ``latex-to-mathml`` direction and
    for ``math.verbalize``."""

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize(
        "delimited",
        [
            r"$\frac{a}{b}$",
            r"$$\frac{a}{b}$$",
            r"\(\frac{a}{b}\)",
            r"\[\frac{a}{b}\]",
        ],
    )
    def test_delimiters_are_stripped_before_the_sidecar(
        self, capability: str, delimited: str
    ) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), capability, delimited, capability_version=2)
        _, body = sidecar.requests[0]
        assert body["latex"] == r"\frac{a}{b}"
        assert result.document["latex"] == r"\frac{a}{b}"

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize("environment", ["equation", "equation*"])
    def test_equation_environment_is_stripped_by_bare_latex(
        self, capability: str, environment: str
    ) -> None:
        """Since docstruct 0.6.2 ``bare_latex`` strips one outer equation
        environment wrapper (maintainer decision on #285, option A: accepted
        in place on ``@2``).
        """
        wrapped = rf"\begin{{{environment}}}\frac{{a}}{{b}}\end{{{environment}}}"
        sidecar = Sidecar()
        result = run(provider_with(sidecar), capability, wrapped, capability_version=2)
        _, body = sidecar.requests[0]
        assert body["latex"] == r"\frac{a}{b}"
        assert result.document["latex"] == r"\frac{a}{b}"

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize(
        ("wrapped", "expected"),
        [
            (
                r"\begin{equation}\begin{equation}\frac{a}{b}\end{equation}\end{equation}",
                r"\begin{equation}\frac{a}{b}\end{equation}",
            ),
            (
                r"\begin{equation*}\begin{equation}\frac{a}{b}\end{equation}\end{equation*}",
                r"\begin{equation}\frac{a}{b}\end{equation}",
            ),
            (
                r"\begin{equation}$\frac{a}{b}$\end{equation}",
                r"$\frac{a}{b}$",
            ),
            (
                r"$\begin{equation}\frac{a}{b}\end{equation}$",
                r"\begin{equation}\frac{a}{b}\end{equation}",
            ),
        ],
    )
    def test_nested_or_mixed_equation_wrapper_strips_only_one_outer_pair(
        self, capability: str, wrapped: str, expected: str
    ) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), capability, wrapped, capability_version=2)
        _, body = sidecar.requests[0]
        assert body["latex"] == expected
        assert result.document["latex"] == expected

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize("environment", ["equation", "equation*"])
    def test_whitespace_only_equation_environment_is_rejected(
        self, capability: str, environment: str
    ) -> None:
        wrapped = rf"\begin{{{environment}}}   \end{{{environment}}}"
        sidecar = Sidecar()
        with pytest.raises(InvalidInputError) as excinfo:
            run(
                provider_with(sidecar),
                capability,
                wrapped,
                capability_version=2,
            )
        assert excinfo.value.http_status == 400
        assert wrapped not in str(excinfo.value)
        assert environment not in str(excinfo.value)
        assert sidecar.requests == []

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    @pytest.mark.parametrize("delimiter_only", ["$ $", "$$ $$", r"\( \)", r"\[ \]", "   "])
    def test_delimiter_only_input_is_rejected_without_echoing_it(
        self, capability: str, delimiter_only: str
    ) -> None:
        sidecar = Sidecar()
        with pytest.raises(InvalidInputError) as excinfo:
            run(provider_with(sidecar), capability, delimiter_only, capability_version=2)
        assert excinfo.value.http_status == 400
        assert delimiter_only not in str(excinfo.value)
        assert sidecar.requests == []

    def test_identity_preserved_for_plain_latex(self) -> None:
        sidecar = Sidecar()
        result = run(provider_with(sidecar), "math.convert", r"\frac{a}{b}", capability_version=2)
        assert result.document["latex"] == r"\frac{a}{b}"
        assert sidecar.requests == [("/convert", {"latex": r"\frac{a}{b}"})]

    def test_named_operator_is_normalized_for_convert(self) -> None:
        sidecar = Sidecar()
        result = run(
            provider_with(sidecar),
            "math.convert",
            r"\operatorname{D o m}(x)",
            capability_version=2,
        )
        _, body = sidecar.requests[0]
        assert body["latex"] == r"\operatorname{Dom}(x)"
        assert result.document["latex"] == r"\operatorname{Dom}(x)"

    def test_named_operator_speech_rewrite_applies_only_to_verbalize(self) -> None:
        spaced = r"\operatorname{D o m}(x)"
        canonical = r"\operatorname{Dom}(x)"
        speech = r"\mathop{\text{domínio}}(x)"

        convert_sidecar = Sidecar()
        convert_result = run(
            provider_with(convert_sidecar), "math.convert", spaced, capability_version=2
        )
        assert convert_sidecar.requests[0][1]["latex"] == canonical
        assert convert_result.document["latex"] == canonical

        verbalize_sidecar = Sidecar()
        verbalize_result = run(
            provider_with(verbalize_sidecar), "math.verbalize", spaced, capability_version=2
        )
        assert verbalize_sidecar.requests[0][1]["latex"] == speech
        # document["latex"] never leaks the pt-BR speech-only rewrite.
        assert verbalize_result.document["latex"] == canonical
        assert "domínio" not in verbalize_result.document["latex"]

    def test_document_latex_consistent_between_convert_and_verbalize(self) -> None:
        expression = r"$ \operatorname{D o m}(x) $"
        canonical = r"\operatorname{Dom}(x)"
        convert_result = run(
            provider_with(Sidecar()), "math.convert", expression, capability_version=2
        )
        verbalize_result = run(
            provider_with(Sidecar()), "math.verbalize", expression, capability_version=2
        )
        assert convert_result.document["latex"] == canonical
        assert verbalize_result.document["latex"] == canonical

    @pytest.mark.parametrize("capability_version", [1, 2])
    def test_mathml_to_latex_direction_is_identical_in_both_versions(
        self, capability_version: int
    ) -> None:
        def no_network(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request to {request.url}")

        result = run(
            provider_with(no_network),
            "math.convert",
            MATHML,
            direction="mathml-to-latex",
            capability_version=capability_version,
        )
        assert result.document["direction"] == "mathml-to-latex"
        assert "docstruct" not in result.reported_components

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    def test_reported_components_include_docstruct(self, capability: str) -> None:
        result = run(provider_with(Sidecar()), capability, r"\frac{a}{b}", capability_version=2)
        assert result.reported_components["docstruct"] == DOCSTRUCT_VERSION

    @pytest.mark.parametrize("capability_id", ["math.convert", "math.verbalize"])
    def test_unknown_capability_version_fails_loudly(self, capability_id: str) -> None:
        with pytest.raises(ProviderExecutionError, match=rf"{capability_id}@3"):
            run(provider_with(Sidecar()), capability_id, "x", capability_version=3)


class TestReportedVersionsByCapabilityVersion:
    def test_convert_v1_omits_docstruct(self) -> None:
        adapter = provider_with(Sidecar())
        reported = adapter.reported_versions(capability_id="math.convert", capability_version=1)
        assert reported is not None
        assert "docstruct" not in reported

    def test_convert_v2_includes_docstruct(self) -> None:
        adapter = provider_with(Sidecar())
        reported = adapter.reported_versions(capability_id="math.convert", capability_version=2)
        assert reported is not None
        assert reported["docstruct"] == DOCSTRUCT_VERSION

    def test_mathml_to_latex_never_includes_docstruct(self) -> None:
        adapter = provider_with(Sidecar())
        for capability_version in (1, 2):
            reported = adapter.reported_versions(
                capability_id="math.convert",
                parameters={"direction": "mathml-to-latex"},
                capability_version=capability_version,
            )
            assert reported is not None
            assert "docstruct" not in reported


class MemoryCache:
    """Minimal in-memory ``ExecutionCache`` for the real cache-key assertions."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    def get(self, key: str) -> object | None:
        return self.data.get(key)

    def put(self, key: str, value: object) -> None:
        self.data[key] = value


def _manifest(name: str) -> CapabilityManifest:
    raw = yaml.safe_load((PROJECT_ROOT / "capabilities" / name).read_text(encoding="utf-8"))
    return CapabilityManifest.model_validate(raw)


def _executor(manifest: CapabilityManifest, cache: MemoryCache) -> CapabilityExecutor:
    return CapabilityExecutor(
        CapabilityRegistry([manifest]),
        ProviderRegistry([descriptor()]),
        lambda desc: provider_with(Sidecar()),
        cache=cache,
    )


class TestCacheV2:
    """``@2`` writes and invalidates its cache on the real executor path
    (ADR-0032 item 6): ``docstruct``'s version enters the key and provenance,
    independently of ``@1``'s own cache space."""

    def test_v2_writes_and_hits_the_cache(self) -> None:
        executor = _executor(_manifest("math.convert.v2.yaml"), MemoryCache())

        def run_once():
            return executor.execute(
                "math.convert",
                br"\frac{a}{b}",
                filename="expr.txt",
                media_type="text/plain",
                capability_version=2,
            )

        first = run_once()
        assert not first.provenance.cache_hit
        second = run_once()
        assert second.provenance.cache_hit

    def test_docstruct_version_change_invalidates_the_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executor = _executor(_manifest("math.convert.v2.yaml"), MemoryCache())

        def run_once():
            return executor.execute(
                "math.convert",
                br"\frac{a}{b}",
                filename="expr.txt",
                media_type="text/plain",
                capability_version=2,
            )

        first = run_once()
        assert not first.provenance.cache_hit
        monkeypatch.setattr(math_speech_module, "DOCSTRUCT_VERSION", "9.9.9-test")
        after_upgrade = run_once()
        assert not after_upgrade.provenance.cache_hit

    def test_v1_cache_key_is_unaffected_by_docstruct(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executor = _executor(_manifest("math.convert.yaml"), MemoryCache())

        def run_once():
            return executor.execute(
                "math.convert",
                br"\frac{a}{b}",
                filename="expr.txt",
                media_type="text/plain",
                capability_version=1,
            )

        first = run_once()
        assert not first.provenance.cache_hit
        monkeypatch.setattr(math_speech_module, "DOCSTRUCT_VERSION", "9.9.9-test")
        after_upgrade = run_once()
        assert after_upgrade.provenance.cache_hit


class TestErrors:
    """Input the sidecar rejects is the caller's; an outage is a 503."""

    @pytest.mark.parametrize("status", [400, 413])
    def test_rejected_expression_is_invalid_input(self, status: int) -> None:
        sidecar = Sidecar(status, {"detail": "invalid_latex: MissingCloseBrace"})
        with pytest.raises(InvalidInputError, match="invalid_latex: MissingCloseBrace") as excinfo:
            run(provider_with(sidecar), "math.convert", r"\frac{private_source}{")
        assert "private_source" not in str(excinfo.value)
        assert excinfo.value.http_status == 400

    def test_starting_sidecar_is_unavailable(self) -> None:
        sidecar = Sidecar(503, {"detail": "unavailable: MathCAT failed to start"})
        with pytest.raises(ProviderUnavailableError):
            run(provider_with(sidecar), "math.verbalize", "x")

    def test_unreachable_sidecar_is_unavailable(self) -> None:
        def refused(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        with pytest.raises(ProviderUnavailableError, match="not reachable"):
            run(provider_with(refused), "math.verbalize", "x")

    def test_timeout(self) -> None:
        def slow(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        with pytest.raises(ProviderTimeoutError):
            run(provider_with(slow), "math.convert", "x")

    def test_mathcat_failure_is_an_execution_error(self) -> None:
        sidecar = Sidecar(500, {"detail": "speech_failed: Pattern match/replacement failure!"})
        with pytest.raises(ProviderExecutionError, match="speech_failed"):
            run(provider_with(sidecar), "math.verbalize", r"A \xrightarrow{f} B")

    def test_answer_without_the_field_is_an_execution_error(self) -> None:
        sidecar = Sidecar(200, {"mathml": MATHML})
        with pytest.raises(ProviderExecutionError, match="speech"):
            run(provider_with(sidecar), "math.verbalize", "x")


class TestIdentity:
    def test_versions_keep_only_what_shapes_the_output(self) -> None:
        versions = provider_with(Sidecar()).versions()
        assert versions == {
            "provider": "1.0.0",
            "version": "1.0.0",
            "mathjax": "3.2.2",
            "mathcat": "0.7.6-rc.4 (95892ab)",
        }

    def test_versions_fall_back_to_the_declared_version(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        assert provider_with(down).versions() == {"provider": "1.0"}

    def test_health(self) -> None:
        def healthy(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": "ok", "version": "1.0.0"})

        def starting(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"detail": "unavailable"})

        assert provider_with(healthy).health().healthy is True
        assert provider_with(starting).health().healthy is False

    def test_factory(self) -> None:
        assert isinstance(create_adapter(descriptor()), MathSpeechProvider)

    @pytest.mark.parametrize("capability", ["math.convert", "math.verbalize"])
    def test_default_configuration_resolves_to_math_speech(self, capability: str) -> None:
        """A single provider per capability: no explicit provider needed."""
        registry = ProviderRegistry.from_file(PROJECT_ROOT / "providers-config.yaml")
        assert registry.resolve(capability).id == "math-speech"


class TestMathmlToLatex:
    def test_tokens_and_operators(self) -> None:
        latex = mathml_to_latex("<math><mi>x</mi><mo>+</mo><mn>1</mn></math>")
        assert latex.replace(" ", "") == "x+1"

    def test_square_root(self) -> None:
        assert r"\sqrt{x}" in mathml_to_latex("<math><msqrt><mi>x</mi></msqrt></math>")

    def test_token_attributes_are_dropped(self) -> None:
        assert mathml_to_latex('<math><mi mathvariant="bold">v</mi></math>') == "v"

    def test_pretty_printed_mathml(self) -> None:
        mathml = "<math>\n  <msqrt>\n    <mi>x</mi>\n  </msqrt>\n</math>"
        assert mathml_to_latex(mathml) == r"\sqrt{x}"

    def test_semantics_keeps_presentation_and_drops_annotation(self) -> None:
        mathml = (
            "<math><semantics><mi>x</mi>"
            '<annotation encoding="TeX">x</annotation></semantics></math>'
        )
        assert mathml_to_latex(mathml) == "x"

    def test_unsupported_element_raises(self) -> None:
        with pytest.raises(ValueError, match="mtable"):
            mathml_to_latex("<math><mtable><mtr><mtd><mi>x</mi></mtd></mtr></mtable></math>")
