"""PP-FormulaNet math recognition adapter.

PP-FormulaNet_plus-M is PaddleOCR's formula recognition model. It runs in the
``pp-formulanet`` sidecar, which speaks the same ``/predict``, ``/health`` and
``/version`` API as ``rapid-latex-ocr``, so this adapter reuses that transport
and only changes the identity it reports.

Compared with the RapidLaTeXOCR chip model, PP-FormulaNet is a 2D-aware
encoder/decoder: matrices and vector notation (``\\vec``, ``\\nabla``) survive
recognition instead of collapsing into a single line.

This adapter serves the published ``math.recognize@1`` only.
``math.recognize@2`` binds the ``rapid-latex-ocr`` provider and nothing else
(``capabilities/math.recognize.v2.yaml``), and the registry lists the three math
adapters under the flat ``math.recognize`` capability without a per-version
binding, so reusing the sibling transport would otherwise extend this adapter to
a version no manifest binds it to. Versions above 1 are refused explicitly, the
same way ``docling-math`` refuses them, instead of answering a newer contract
with the inherited reading (A11yDevs/acessilia#1131 §3.1,
A11yDevs/acessilia-toolbox#312).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, BinaryIO, ClassVar

from acessilia_toolbox.core.errors import ProviderExecutionError
from acessilia_toolbox.core.normalization.extraction import ExtractionResult
from acessilia_toolbox.providers.rapid_latex_ocr import RapidLatexOcrProvider


class PPFormulaNetProvider(RapidLatexOcrProvider):
    """Calls the PP-FormulaNet sidecar to extract LaTeX from formula images."""

    backend: ClassVar[str] = "pp-formulanet"

    def execute(
        self,
        capability_id: str,
        payload: bytes | BinaryIO,
        *,
        filename: str,
        media_type: str,
        parameters: Mapping[str, Any] | None = None,
        capability_version: int = 1,
    ) -> ExtractionResult:
        # ``math.recognize@2`` publishes the outcome, the ranked candidates and
        # the provenance of a region; this version is bound to ``rapid-latex-ocr``
        # alone, so inheriting that transport must not silently serve it. The
        # refusal mirrors ``docling-math``'s guard rather than widening a
        # manifest that binds exactly one provider.
        if capability_version > 1:
            raise ProviderExecutionError(
                f"{capability_id}@{capability_version} is not implemented by "
                f"the {self.backend} provider",
                provider=self.descriptor.id,
            )
        return super().execute(
            capability_id,
            payload,
            filename=filename,
            media_type=media_type,
            parameters=parameters,
            capability_version=capability_version,
        )


__all__ = ["PPFormulaNetProvider"]
