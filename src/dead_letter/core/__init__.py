"""Core conversion package for dead-letter."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dead_letter.core._pipeline import convert, convert_dir, convert_to_bundle
    from dead_letter.core.mbox_archive import ArchiveLimits, convert_mbox_archive
    from dead_letter.core.mbox_import import convert_mbox
    from dead_letter.core.types import (
        BundleResult,
        ConvertOptions,
        ConvertResult,
        ThreadMode,
        ThreadOrder,
    )

__all__ = [
    "ArchiveLimits",
    "convert_mbox",
    "convert_mbox_archive",
    "BundleResult",
    "ConvertOptions",
    "ConvertResult",
    "ThreadMode",
    "ThreadOrder",
    "convert",
    "convert_dir",
    "convert_to_bundle",
]

# Defining module of each export. Importing this package must stay cheap: the
# pipeline pulls in the MIME, HTML and calendar parsers.
_EXPORT_MODULES = {
    "ArchiveLimits": "mbox_archive",
    "convert_mbox": "mbox_import",
    "convert_mbox_archive": "mbox_archive",
    "BundleResult": "types",
    "ConvertOptions": "types",
    "ConvertResult": "types",
    "ThreadMode": "types",
    "ThreadOrder": "types",
    "convert": "_pipeline",
    "convert_dir": "_pipeline",
    "convert_to_bundle": "_pipeline",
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
