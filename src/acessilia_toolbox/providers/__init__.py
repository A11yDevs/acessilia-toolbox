"""Thin adapters binding external providers to capability contracts."""

from collections.abc import Callable

from acessilia_toolbox.core.artifact import ArtifactStore, ExecutionCache
from acessilia_toolbox.core.errors import ProviderNotFoundError
from acessilia_toolbox.core.provider import ProviderAdapter, ProviderDescriptor
from acessilia_toolbox.providers.dataset import DatasetAdapter
from acessilia_toolbox.providers.dataset_github import GitHubDatasetProvider
from acessilia_toolbox.providers.dataset_huggingface import HuggingFaceDatasetProvider
from acessilia_toolbox.providers.docling import DoclingProvider
from acessilia_toolbox.providers.docling_chem import DoclingChemProvider
from acessilia_toolbox.providers.docling_layout import DoclingLayoutProvider
from acessilia_toolbox.providers.docling_math import DoclingMathProvider
from acessilia_toolbox.providers.docling_ocr import DoclingOcrProvider
from acessilia_toolbox.providers.docstruct_fusion import DocstructFusionProvider
from acessilia_toolbox.providers.docstruct_structure import DocstructStructureProvider
from acessilia_toolbox.providers.docstruct_tables import DocstructTablesProvider
from acessilia_toolbox.providers.docstruct_text import (
    DocstructRepetitionProvider,
    DocstructTextProvider,
)
from acessilia_toolbox.providers.docstruct_visual import DocstructVisualProvider
from acessilia_toolbox.providers.edge_tts_provider import EdgeTtsProvider
from acessilia_toolbox.providers.math_speech import MathSpeechProvider
from acessilia_toolbox.providers.media_inspect import PureMediaInspectProvider
from acessilia_toolbox.providers.mineru import MineruProvider
from acessilia_toolbox.providers.mineru_layout import MineruLayoutProvider
from acessilia_toolbox.providers.mineru_ocr import MineruOcrProvider
from acessilia_toolbox.providers.music_omr import AudiverisProvider, HomrProvider
from acessilia_toolbox.providers.nougat import NougatProvider
from acessilia_toolbox.providers.openai_vlm import OpenAiCompatibleVlmProvider
from acessilia_toolbox.providers.pandoc_docx import PandocDocxProvider
from acessilia_toolbox.providers.pandoc_pdf_ua import PandocPdfUaProvider
from acessilia_toolbox.providers.piper_tts_provider import PiperTtsProvider
from acessilia_toolbox.providers.pp_formulanet import PPFormulaNetProvider
from acessilia_toolbox.providers.pure_accessibility import PureAccessibilityProvider
from acessilia_toolbox.providers.pure_chem import PureChemProvider
from acessilia_toolbox.providers.pure_code import PureCodeProvider
from acessilia_toolbox.providers.pure_text import PureTextProvider
from acessilia_toolbox.providers.pymupdf_pdf import PyMuPDFProvider
from acessilia_toolbox.providers.rapid_latex_ocr import RapidLatexOcrProvider
from acessilia_toolbox.providers.rapidocr_orient import RapidOcrOrientProvider
from acessilia_toolbox.providers.teleocr import TeleOCRProvider
from acessilia_toolbox.providers.verapdf import VeraPdfProvider

# Global store/cache references injected by app.py for dataset mirroring.
# These are set once at startup and read by the dataset adapter factories.
_dataset_store: ArtifactStore | None = None
_dataset_cache: ExecutionCache | None = None


def configure_dataset_mirroring(
    store: ArtifactStore | None = None,
    cache: ExecutionCache | None = None,
) -> None:
    """Inject artifact store and cache into dataset adapter factories.

    Called once during application startup.  Both are optional: without a
    store, mirroring is disabled; without a cache, metadata is never cached.
    """
    global _dataset_store, _dataset_cache
    _dataset_store = store
    _dataset_cache = cache


def _dataset_github_factory(descriptor: ProviderDescriptor) -> DatasetAdapter:
    return DatasetAdapter(
        descriptor,
        GitHubDatasetProvider(descriptor),
        store=_dataset_store,
        cache=_dataset_cache,
    )


def _dataset_huggingface_factory(descriptor: ProviderDescriptor) -> DatasetAdapter:
    return DatasetAdapter(
        descriptor,
        HuggingFaceDatasetProvider(descriptor),
        store=_dataset_store,
        cache=_dataset_cache,
    )


# The class each factory builds, published so the static catalogue checks can
# read its metadata without constructing the adapter or opening its clients.
_dataset_github_factory.adapter_class = DatasetAdapter  # type: ignore[attr-defined]
_dataset_huggingface_factory.adapter_class = DatasetAdapter  # type: ignore[attr-defined]


ADAPTERS: dict[str, Callable[[ProviderDescriptor], ProviderAdapter]] = {
    "audiveris": AudiverisProvider,
    "dataset-github": _dataset_github_factory,
    "dataset-huggingface": _dataset_huggingface_factory,
    "docling": DoclingProvider,
    "docling-chem": DoclingChemProvider,
    "docling-layout": DoclingLayoutProvider,
    "docling-math": DoclingMathProvider,
    "docling-ocr": DoclingOcrProvider,
    "docstruct-fusion": DocstructFusionProvider,
    "docstruct-repetition": DocstructRepetitionProvider,
    "docstruct-structure": DocstructStructureProvider,
    "docstruct-tables": DocstructTablesProvider,
    "docstruct-text": DocstructTextProvider,
    "docstruct-visual": DocstructVisualProvider,
    "edge-tts": EdgeTtsProvider,
    "homr": HomrProvider,
    "math-speech": MathSpeechProvider,
    "mineru": MineruProvider,
    "mineru-layout": MineruLayoutProvider,
    "mineru-ocr": MineruOcrProvider,
    "nougat": NougatProvider,
    "pandoc-docx": PandocDocxProvider,
    "pandoc-pdf-ua": PandocPdfUaProvider,
    "piper-tts": PiperTtsProvider,
    "pp-formulanet": PPFormulaNetProvider,
    "pure-accessibility": PureAccessibilityProvider,
    "pure-chem": PureChemProvider,
    "pure-code": PureCodeProvider,
    "pure-media-inspect": PureMediaInspectProvider,
    "pure-text": PureTextProvider,
    "pymupdf-pdf": PyMuPDFProvider,
    "qwen3-vl-8b": OpenAiCompatibleVlmProvider,
    "rapid-latex-ocr": RapidLatexOcrProvider,
    "rapidocr-orient": RapidOcrOrientProvider,
    "teleocr": TeleOCRProvider,
    "verapdf": VeraPdfProvider,
}


def adapter_metadata(entry: Callable[[ProviderDescriptor], ProviderAdapter]) -> object:
    """The object carrying an ``ADAPTERS`` entry's static metadata.

    An adapter class carries its own; a factory wrapper publishes the class it
    builds as ``adapter_class``. Reading it keeps startup checks static and
    free of adapter construction or client creation.
    """
    return getattr(entry, "adapter_class", entry)


def create_adapter(descriptor: ProviderDescriptor) -> ProviderAdapter:
    """Instantiate the adapter registered for a provider."""
    try:
        adapter = ADAPTERS[descriptor.id]
    except KeyError:
        raise ProviderNotFoundError(
            f"no adapter implements provider {descriptor.id}", provider=descriptor.id
        ) from None
    return adapter(descriptor)


__all__ = [
    "ADAPTERS",
    "AudiverisProvider",
    "DatasetAdapter",
    "DoclingChemProvider",
    "DoclingLayoutProvider",
    "DoclingMathProvider",
    "DoclingOcrProvider",
    "DoclingProvider",
    "DocstructFusionProvider",
    "DocstructRepetitionProvider",
    "DocstructStructureProvider",
    "DocstructTablesProvider",
    "DocstructTextProvider",
    "DocstructVisualProvider",
    "EdgeTtsProvider",
    "GitHubDatasetProvider",
    "HomrProvider",
    "HuggingFaceDatasetProvider",
    "MathSpeechProvider",
    "MineruLayoutProvider",
    "MineruOcrProvider",
    "MineruProvider",
    "NougatProvider",
    "OpenAiCompatibleVlmProvider",
    "PPFormulaNetProvider",
    "PandocDocxProvider",
    "PandocPdfUaProvider",
    "PiperTtsProvider",
    "PureAccessibilityProvider",
    "PureChemProvider",
    "PureCodeProvider",
    "PureMediaInspectProvider",
    "PureTextProvider",
    "PyMuPDFProvider",
    "RapidLatexOcrProvider",
    "RapidOcrOrientProvider",
    "TeleOCRProvider",
    "VeraPdfProvider",
    "adapter_metadata",
    "create_adapter",
]
