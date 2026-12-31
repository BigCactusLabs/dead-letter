"""Adapters that expose dead-letter to document-ingestion frameworks.

The framework adapters live in the ``markitdown``, ``langchain`` and
``llamaindex`` submodules and are imported explicitly. Importing this package
loads neither a framework nor the conversion pipeline.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dead_letter.integrations._common import (
        ADAPTER_SAFETY_METADATA_KEYS,
        DEFAULT_EXCLUDED_EMBED_METADATA_KEYS,
        DEFAULT_EXCLUDED_LLM_METADATA_KEYS,
        ConversionFailure,
        DeadLetterConversionError,
    )

__all__ = [
    "ADAPTER_SAFETY_METADATA_KEYS",
    "DEFAULT_EXCLUDED_EMBED_METADATA_KEYS",
    "DEFAULT_EXCLUDED_LLM_METADATA_KEYS",
    "ConversionFailure",
    "DeadLetterConversionError",
]


def __getattr__(name: str) -> Any:
    """Resolve a shared export from ``_common`` on first use."""
    if name not in __all__:
        # Submodule imports rely on this being an ordinary AttributeError.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}._common"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
