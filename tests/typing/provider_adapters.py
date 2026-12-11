"""Compile-time checks for the optional adapter input contracts (#185).

Run with mypy, alongside src. Runtime protocol checks cannot distinguish an
execute method that accepts bytes from one that also accepts BinaryIO.
"""

from collections.abc import Callable

from acessilia_toolbox.core.provider import (
    PreCacheValidatingAdapter,
    ProviderAdapter,
    ProviderDescriptor,
    StreamingProviderAdapter,
    VersionedProviderAdapter,
    VersionedStreamingProviderAdapter,
)
from acessilia_toolbox.providers import (
    AudiverisProvider,
    DoclingChemProvider,
    DoclingLayoutProvider,
    DoclingMathProvider,
    DoclingOcrProvider,
    DoclingProvider,
    DocstructFusionProvider,
    DocstructMathProvider,
    DocstructRepetitionProvider,
    DocstructStructureProvider,
    DocstructTablesProvider,
    DocstructTextProvider,
    DocstructVisualProvider,
    EdgeTtsProvider,
    HomrProvider,
    MathSpeechProvider,
    MineruLayoutProvider,
    MineruOcrProvider,
    MineruProvider,
    NougatProvider,
    OpenAiCompatibleVlmProvider,
    PandocDocxProvider,
    PandocPdfUaProvider,
    PiperTtsProvider,
    PPFormulaNetProvider,
    PureAccessibilityProvider,
    PureChemProvider,
    PureCodeProvider,
    PureMediaInspectProvider,
    PureTextProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
    RapidOcrOrientProvider,
    TeleOCRProvider,
    VeraPdfProvider,
    _dataset_github_factory,
    _dataset_huggingface_factory,
)

STREAMING: tuple[Callable[[ProviderDescriptor], StreamingProviderAdapter], ...] = (
    AudiverisProvider,
    DoclingChemProvider,
    DoclingLayoutProvider,
    DoclingMathProvider,
    DoclingOcrProvider,
    DoclingProvider,
    MineruLayoutProvider,
    MineruOcrProvider,
    MineruProvider,
    NougatProvider,
    PandocDocxProvider,
    PandocPdfUaProvider,
    PPFormulaNetProvider,
    PureMediaInspectProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
    RapidOcrOrientProvider,
    TeleOCRProvider,
    VeraPdfProvider,
)
BYTE_ONLY: tuple[Callable[[ProviderDescriptor], ProviderAdapter], ...] = (
    DocstructFusionProvider,
    DocstructMathProvider,
    DocstructRepetitionProvider,
    DocstructStructureProvider,
    DocstructTablesProvider,
    DocstructTextProvider,
    DocstructVisualProvider,
    EdgeTtsProvider,
    HomrProvider,
    MathSpeechProvider,
    OpenAiCompatibleVlmProvider,
    PiperTtsProvider,
    PureAccessibilityProvider,
    PureChemProvider,
    PureCodeProvider,
    PureTextProvider,
    _dataset_github_factory,
    _dataset_huggingface_factory,
)
VERSIONED: tuple[Callable[[ProviderDescriptor], VersionedProviderAdapter], ...] = (
    DoclingMathProvider,
    DocstructMathProvider,
    DocstructRepetitionProvider,
    DocstructStructureProvider,
    DocstructTablesProvider,
    DocstructTextProvider,
    DocstructVisualProvider,
    MathSpeechProvider,
    PPFormulaNetProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
)
VERSIONED_STREAMING: tuple[
    Callable[[ProviderDescriptor], VersionedStreamingProviderAdapter], ...
] = (
    DoclingMathProvider,
    PPFormulaNetProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
)
PRE_CACHE_VALIDATING: tuple[Callable[[ProviderDescriptor], PreCacheValidatingAdapter], ...] = (
    DocstructFusionProvider,
    DocstructMathProvider,
    DocstructRepetitionProvider,
    DocstructStructureProvider,
    DocstructTablesProvider,
    DocstructTextProvider,
    DocstructVisualProvider,
    PyMuPDFProvider,
)
