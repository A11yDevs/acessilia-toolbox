"""PP-FormulaNet math recognition adapter.

PP-FormulaNet_plus-M is PaddleOCR's formula recognition model. It runs in the
``pp-formulanet`` sidecar, which speaks the same ``/predict``, ``/health`` and
``/version`` API as ``rapid-latex-ocr``, so this adapter reuses that transport
and only changes the identity it reports.

Compared with the RapidLaTeXOCR chip model, PP-FormulaNet is a 2D-aware
encoder/decoder: matrices and vector notation (``\\vec``, ``\\nabla``) survive
recognition instead of collapsing into a single line.

Both published versions of ``math.recognize`` bind this provider, and the
inherited transport serves them. ``math.recognize@2`` was first bound to
``rapid-latex-ocr`` alone (A11yDevs/acessilia-toolbox#312,
A11yDevs/acessilia#1131 §3.1), and this adapter refused it. The binding was
widened so the two chip models can be compared under the same contract
(A11yDevs/acessilia#1068). Versions above 2 are still refused, by the inherited
guard.

The sidecar answers a crop it reads nothing in with ``422
no_formula_recognized``. That says the model produced no LaTeX, not that the
region holds no formula, so it stays a provider error and never becomes a
``legitimate_absence``.
"""

from __future__ import annotations

from typing import ClassVar

from acessilia_toolbox.providers.rapid_latex_ocr import RapidLatexOcrProvider


class PPFormulaNetProvider(RapidLatexOcrProvider):
    """Calls the PP-FormulaNet sidecar to extract LaTeX from formula images."""

    backend: ClassVar[str] = "pp-formulanet"


__all__ = ["PPFormulaNetProvider"]
