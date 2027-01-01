"""Core conversion package for dead-letter."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dead_letter.core._pipeline import (
        convert,
        convert_bytes,
        convert_dir,
        convert_stream,
        convert_to_bundle,
        iter_convert_dir,
    )
    from dead_letter.core.attachment_extract import (
        AttachmentExtractionBudgets,
        AttachmentExtractor,
        AttachmentExtractorCommand,
        frame_untrusted_attachment_text,
    )
    from dead_letter.core.maildir import convert_maildir, iter_convert_maildir
    from dead_letter.core.mbox_archive import ArchiveLimits, convert_mbox_archive
    from dead_letter.core.mbox_import import convert_mbox
    from dead_letter.core.pst import PstItemResult, PstResult, convert_pst
    from dead_letter.core.types import (
        AddressEntry,
        BundleResult,
        ConversionOutput,
        ConvertOptions,
        ConvertResult,
        EmailMetadata,
        ThreadMode,
        ThreadOrder,
    )

__all__ = [
    "ArchiveLimits",
    "AttachmentExtractionBudgets",
    "AttachmentExtractor",
    "AttachmentExtractorCommand",
    "PstItemResult",
    "PstResult",
    "convert_maildir",
    "convert_mbox",
    "convert_mbox_archive",
    "convert_pst",
    "AddressEntry",
    "BundleResult",
    "ConversionOutput",
    "ConvertOptions",
    "ConvertResult",
    "EmailMetadata",
    "ThreadMode",
    "ThreadOrder",
    "convert",
    "convert_bytes",
    "convert_dir",
    "convert_stream",
    "convert_to_bundle",
    "frame_untrusted_attachment_text",
    "iter_convert_dir",
    "iter_convert_maildir",
]

# Defining module of each export. Importing this package must stay cheap: the
# pipeline pulls in the MIME, HTML and calendar parsers.
_EXPORT_MODULES = {
    "ArchiveLimits": "mbox_archive",
    "AttachmentExtractionBudgets": "attachment_extract",
    "AttachmentExtractor": "attachment_extract",
    "AttachmentExtractorCommand": "attachment_extract",
    "frame_untrusted_attachment_text": "attachment_extract",
    "PstItemResult": "pst",
    "PstResult": "pst",
    "convert_maildir": "maildir",
    "convert_mbox": "mbox_import",
    "convert_mbox_archive": "mbox_archive",
    "convert_pst": "pst",
    "AddressEntry": "types",
    "BundleResult": "types",
    "ConversionOutput": "types",
    "ConvertOptions": "types",
    "ConvertResult": "types",
    "EmailMetadata": "types",
    "ThreadMode": "types",
    "ThreadOrder": "types",
    "convert": "_pipeline",
    "convert_bytes": "_pipeline",
    "convert_dir": "_pipeline",
    "convert_stream": "_pipeline",
    "convert_to_bundle": "_pipeline",
    "iter_convert_dir": "_pipeline",
    "iter_convert_maildir": "maildir",
}


def __getattr__(name: str) -> Any:
    """Resolve a public export from its defining module on first use."""
    module = _EXPORT_MODULES.get(name)
    if module is None:
        # Submodule imports rely on this being an ordinary AttributeError.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
