"""Compile-time checks for the optional adapter input contracts (#185).

Run with mypy, alongside src. Runtime protocol checks cannot distinguish an
execute method that accepts bytes from one that also accepts BinaryIO.
"""

from collections.abc import Callable

from acessilia_toolbox.core.provider import (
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
    DocstructRepetitionProvider,
    DocstructTextProvider,
    MineruLayoutProvider,
    MineruOcrProvider,
    MineruProvider,
    NougatProvider,
    PandocDocxProvider,
    PandocPdfUaProvider,
    PureMediaInspectProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
    RapidOcrOrientProvider,
    TeleOCRProvider,
    VeraPdfProvider,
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
    PureMediaInspectProvider,
    PyMuPDFProvider,
    RapidLatexOcrProvider,
    RapidOcrOrientProvider,
    TeleOCRProvider,
    VeraPdfProvider,
)
VERSIONED: tuple[Callable[[ProviderDescriptor], VersionedProviderAdapter], ...] = (
    DocstructRepetitionProvider,
    DocstructTextProvider,
    PyMuPDFProvider,
)
VERSIONED_STREAMING: Callable[[ProviderDescriptor], VersionedStreamingProviderAdapter] = (
    PyMuPDFProvider
)
