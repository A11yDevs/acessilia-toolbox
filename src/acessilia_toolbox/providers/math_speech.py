"""math-speech provider adapter for ``math.convert`` and ``math.verbalize``.

Thin client of the out-of-process ``math-speech`` sidecar
(docker/math-speech.Dockerfile): MathJax converts LaTeX to MathML and MathCAT
speaks it in Brazilian Portuguese. ``math.verbalize@1`` is pt-BR only
(ADR-0007). The reverse direction of ``math.convert`` (``mathml-to-latex``)
has no MathJax counterpart and stays a local pure-Python mapper.

Two contract versions coexist (Toolbox #280). ``@1`` is a strict legacy
raw-LaTeX passthrough: it never strips delimiters, never rewrites named
operators and keeps its own cache identity, exactly like the precedent
``pdf.render@1``. ``@2`` absorbs in-process docstruct preparation on the
``latex-to-mathml`` direction of ``math.convert`` and on ``math.verbalize``:
``docstruct.text.latex.bare_latex`` strips one outer delimiter pair
(``$$...$$``, ``$...$``, ``\\[...\\]``, ``\\(...\\)``, or one
``\\begin{equation}``/``\\begin{equation*}`` wrapper) and collapses
whitespace (rejecting an expression left empty with ``InvalidInputError``),
and ``docstruct.text.named_operators.normalize_named_operators`` gives a
recognized ``\\operatorname`` name its canonical spelling. ``math.verbalize@2``
additionally applies ``speak_named_operators`` to the text sent to the
sidecar when the language is ``pt-BR``, but ``document["latex"]`` in the
response is always the canonical prepared form, never that speech-only
rewrite. The ``mathml-to-latex`` direction is identical in both versions.

Errors follow the sidecar's codes: input it rejects (unparseable LaTeX or
MathML, a bad parameter, an oversized expression) is the caller's
(``InvalidInputError``, 400); an unreachable or starting sidecar is
``ProviderUnavailableError`` (503); anything else, including MathCAT failing
on valid MathML or MathML the local mapper cannot convert, is
``ProviderExecutionError``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import version as _pkg_version
from time import perf_counter
from typing import Any

import httpx
from docstruct.text.latex import bare_latex
from docstruct.text.named_operators import normalize_named_operators, speak_named_operators

from acessilia_toolbox.core.errors import (
    InvalidInputError,
    ProviderExecutionError,
    ProviderNotBoundError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.core.payload import latex_from_payload
from acessilia_toolbox.core.provider import ProviderDescriptor, ProviderHealth
from acessilia_toolbox.providers.http_support import note_answer, note_if_never_connected
from acessilia_toolbox.providers.mathml_latex import mathml_to_latex

LOG = logging.getLogger(__name__)

#: Version of the in-process preparation ``@2`` applies (``bare_latex``,
#: ``normalize_named_operators`` and, in pt-BR, ``speak_named_operators``);
#: enters the cache key and provenance of ``@2`` only, so an upgrade of the
#: docstruct preparation never reuses a cached ``@2`` result from before it.
DOCSTRUCT_VERSION = _pkg_version("acessilia-docstruct")

CONVERT_PATH = "/convert"
SPEAK_PATH = "/speak"
VERSION_PATH = "/version"

# Everything the sidecar reports that shapes the output; all of it enters the
# cache key, so a MathJax or MathCAT upgrade never reuses text made by older
# rules.
VERSION_KEYS = ("version", "mathjax", "mathcat")

LANGUAGE = "pt-BR"
DIRECTIONS = ("latex-to-mathml", "mathml-to-latex")
STYLES = ("ClearSpeak", "SimpleSpeak")
VERBOSITIES = ("Terse", "Medium", "Verbose")


# Local pure-Python mathml-to-latex mapper identity, independent of the
# out-of-process math-speech sidecar (#210).
MATHML_TO_LATEX_VERSION = "1.0.0"


class MathSpeechProvider:
    """Calls the math-speech sidecar to convert and speak formulas."""

    version_policy = "verified"

    def __init__(self, descriptor: ProviderDescriptor) -> None:
        self.descriptor = descriptor
        self.base_url = (descriptor.endpoint or "").rstrip("/")

    def _client(self, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=timeout or self.descriptor.timeout_seconds,
        )

    def execute(
        self,
        capability_id: str,
        payload: bytes,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> ExtractionResult:
        params = dict(parameters or {})
        expression = latex_from_payload(payload, media_type=media_type, capability=capability_id)

        if capability_id in ("math.convert", "math.verbalize") and capability_version not in (
            1,
            2,
        ):
            raise ProviderExecutionError(
                f"{capability_id}@{capability_version} is not implemented by the "
                "math-speech provider",
                provider=self.descriptor.id,
            )

        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        version_verified = True
        reported_components: dict[str, str] = {}
        reported_version = ""
        if capability_id == "math.convert":
            direction = _choice(params, "direction", DIRECTIONS, "latex-to-mathml")
            configuration: dict[str, Any] = {"direction": direction}
            if direction == "mathml-to-latex":
                try:
                    latex = mathml_to_latex(expression)
                except ValueError as exc:
                    raise ProviderExecutionError(str(exc), provider=self.descriptor.id) from exc
                document = {
                    "latex": latex,
                    "mathml": expression,
                    "direction": direction,
                }
                reported_version = MATHML_TO_LATEX_VERSION
                reported_components = {"mathml_to_latex": MATHML_TO_LATEX_VERSION}
            else:
                sidecar_latex = expression
                response_latex = expression
                if capability_version == 2:
                    sidecar_latex = response_latex = self._prepared_latex(expression)
                with self._client() as client:
                    answer = self._post(client, CONVERT_PATH, {"latex": sidecar_latex})
                    toolchain = self._server_versions(client)
                reported_version = toolchain.get("version", "")
                version_verified = bool(reported_version)
                reported_components = (
                    _with_docstruct(toolchain, capability_version) if version_verified else {}
                )
                document = {
                    "latex": response_latex,
                    "mathml": _field(answer, "mathml", self.descriptor.id),
                    "direction": direction,
                }
        elif capability_id == "math.verbalize":
            style = _choice(params, "style", STYLES, "ClearSpeak")
            verbosity = _choice(params, "verbosity", VERBOSITIES, "Medium")
            configuration = {"style": style, "verbosity": verbosity}
            sidecar_latex = expression
            response_latex = expression
            if capability_version == 2:
                canonical_latex = self._prepared_latex(expression)
                response_latex = canonical_latex
                sidecar_latex = (
                    speak_named_operators(canonical_latex)
                    if LANGUAGE == "pt-BR"
                    else canonical_latex
                )
            with self._client() as client:
                body = {
                    "latex": sidecar_latex,
                    "language": LANGUAGE,
                    "style": style,
                    "verbosity": verbosity,
                }
                answer = self._post(client, SPEAK_PATH, body)
                toolchain = self._server_versions(client)
            reported_version = toolchain.get("version", "")
            version_verified = bool(reported_version)
            reported_components = (
                _with_docstruct(toolchain, capability_version) if version_verified else {}
            )
            document = {
                "latex": response_latex,
                "verbalized": _field(answer, "speech", self.descriptor.id),
                "language": LANGUAGE,
            }
        else:
            raise ProviderNotBoundError(
                f"provider {self.descriptor.id} does not serve {capability_id}",
                provider=self.descriptor.id,
            )

        completed_at = datetime.now(UTC)
        return ExtractionResult(
            document=document,
            backend=self.descriptor.id,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=int((perf_counter() - started_clock) * 1000),
            version=reported_version or self.descriptor.version,
            version_verified=version_verified,
            reported_components=reported_components,
            configuration={
                "provider": self.descriptor.id,
                "capability": capability_id,
                **configuration,
            },
        )

    def _prepared_latex(self, expression: str) -> str:
        """``@2``'s canonical preparation: ``normalize_named_operators(bare_latex(expression))``.

        Rejects an expression left empty after stripping delimiters (for
        example a bare ``$ $``) without echoing the raw input in the error.
        """
        bare = bare_latex(expression)
        if not bare:
            raise InvalidInputError(
                "expression is empty once its outer delimiters are stripped",
                provider=self.descriptor.id,
            )
        return normalize_named_operators(bare)

    def _post(self, client: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = client.post(path, json=body)
            note_answer(response, unavailable_is_final=True)
        except httpx.TimeoutException as exc:
            note_if_never_connected(exc)
            raise ProviderTimeoutError(
                f"math-speech timed out after {self.descriptor.timeout_seconds}s",
                provider=self.descriptor.id,
            ) from exc
        except httpx.RequestError as exc:
            note_if_never_connected(exc)
            raise ProviderUnavailableError(
                f"math-speech is not reachable at {self.base_url}: {exc}",
                provider=self.descriptor.id,
            ) from exc

        if response.status_code in (400, 413):
            # Only forward known safe sidecar error codes/identifiers in the
            # public InvalidInputError message; unexpected upstream or proxy
            # diagnostics are logged internally instead of reaching callers.
            safe_detail = _safe_4xx_detail(response)
            if safe_detail is None:
                LOG.warning(
                    "math-speech rejected expression with unexpected %s detail: %s",
                    response.status_code,
                    _detail(response),
                )
                message = "math-speech rejected the expression"
            else:
                message = f"math-speech rejected the expression: {safe_detail}"
            raise InvalidInputError(message, provider=self.descriptor.id)
        if response.status_code == 503:
            raise ProviderUnavailableError(
                f"math-speech is not ready: {_detail(response)}",
                provider=self.descriptor.id,
            )
        if response.status_code != 200:
            raise ProviderExecutionError(
                f"math-speech failed with status {response.status_code}: {_detail(response)}",
                provider=self.descriptor.id,
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderExecutionError(
                "math-speech returned a body that is not JSON",
                provider=self.descriptor.id,
            ) from exc
        if not isinstance(data, dict):
            raise ProviderExecutionError(
                "math-speech returned a JSON body that is not an object",
                provider=self.descriptor.id,
            )
        return data

    def reported_versions(
        self,
        *,
        capability_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> dict[str, str] | None:
        if (
            capability_id == "math.convert"
            and (parameters or {}).get("direction") == "mathml-to-latex"
        ):
            # Local pure-Python mapper: does not depend on the remote sidecar,
            # and never absorbs docstruct preparation in either version.
            return {
                "provider": MATHML_TO_LATEX_VERSION,
                "mathml_to_latex": MATHML_TO_LATEX_VERSION,
            }
        try:
            with self._client(timeout=5.0) as client:
                reported = self._server_versions(client)
        except Exception:
            LOG.debug("math-speech version probe failed", exc_info=True)
            return None
        version = reported.get("version")
        if not version:
            return None
        return _with_docstruct({"provider": version, **reported}, capability_version)

    def versions(self) -> dict[str, str]:
        reported = self.reported_versions()
        return reported if reported is not None else {"provider": self.descriptor.version}

    def _server_versions(self, client: httpx.Client) -> dict[str, str]:
        """Version fields the sidecar reports, filtered to output identity."""
        try:
            response = client.get(VERSION_PATH)
            data = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            k: v.strip()
            for k, v in data.items()
            if k in VERSION_KEYS and isinstance(v, str) and v.strip()
        }

    def health(self) -> ProviderHealth:
        checked_at = datetime.now(UTC)
        try:
            with self._client(timeout=10.0) as client:
                response = client.get(self.descriptor.health_path or "/health")
                response.raise_for_status()
                data = response.json()
            version = (data.get("version") if isinstance(data, dict) else None) or (
                self.descriptor.version
            )
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=True,
                version=version,
                checked_at=checked_at,
            )
        except Exception as exc:
            return ProviderHealth(
                provider=self.descriptor.id,
                healthy=False,
                detail=f"{type(exc).__name__}: {exc}",
                checked_at=checked_at,
            )


def _with_docstruct(components: Mapping[str, str], capability_version: int) -> dict[str, str]:
    """``components`` plus ``docstruct`` when ``@2``'s preparation ran, unchanged for ``@1``."""
    result = dict(components)
    if capability_version == 2:
        result["docstruct"] = DOCSTRUCT_VERSION
    return result


def _choice(params: Mapping[str, Any], name: str, allowed: tuple[str, ...], default: str) -> str:
    value = params.get(name, default)
    if value not in allowed:
        raise InvalidInputError(f"parameter '{name}' must be one of {list(allowed)}, got {value!r}")
    return str(value)


def _field(answer: Mapping[str, Any], name: str, provider: str) -> str:
    value = answer.get(name)
    if not isinstance(value, str):
        raise ProviderExecutionError(f"math-speech response lacks '{name}'", provider=provider)
    return value


_KNOWN_4XX_CODES = frozenset(
    {
        "invalid_json",
        "invalid_latex",
        "invalid_mathml",
        "invalid_parameter",
        "invalid_preference",
        "body_too_large",
        "expression_too_large",
    }
)
# Explicit allowlist of safe public reasons per 4xx code (no generic regex).
# Any other suffix is logged internally and stripped down to the known code so
# arbitrary upstream tokens, identifiers, or proxy text cannot reach callers.
_SAFE_4XX_REASONS: Mapping[str, frozenset[str]] = {
    "invalid_latex": frozenset({"MissingCloseBrace", "TeX error"}),
}


def _safe_4xx_detail(response: httpx.Response) -> str | None:
    """Return a known safe 4xx error code/reason from math-speech, or None."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("detail")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if raw in _KNOWN_4XX_CODES:
        return raw
    if ":" not in raw:
        return None
    code, reason = (part.strip() for part in raw.split(":", 1))
    if code not in _KNOWN_4XX_CODES:
        return None
    if reason in _SAFE_4XX_REASONS.get(code, frozenset()):
        return f"{code}: {reason}"
    # Known error code with an unapproved reason suffix: log the raw detail
    # internally and expose only the safe error code.
    LOG.warning("math-speech %s rejected with unsanitized reason: %s", code, raw[:500])
    return code


def _detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])
    return str(data)[:500]
