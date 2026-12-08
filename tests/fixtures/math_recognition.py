"""Shared representative sidecar responses for catalogue and executor contracts."""

from copy import deepcopy

_PAYLOADS = {
    "rapid-latex-ocr": {
        "latex": r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}",
        "confidence": 0.98, "bbox": [10, 20, 210, 50],
    },
    "pp-formulanet": {
        "latex": r"A=\begin{pmatrix}a&b\\c&d\end{pmatrix}",
        "bbox": [10, 20, 210, 50],
    },
    "docling-math": {"document": {"json_content": {
        "groups": [{
            "label": {"value": "formula"}, "text": r"E = mc^2", "confidence": 0.95,
            "prov": [{"page_no": 2, "bbox": {"l": 50, "t": 100, "r": 500, "b": 50,
                                               "coord_origin": "BOTTOMLEFT"}}],
        }],
        "pages": {"2": {"size": {"width": 595, "height": 842}}},
    }}},
}


def math_sidecar_payloads():
    return deepcopy(_PAYLOADS)
