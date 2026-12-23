"""dead-letter: Convert .eml and .mbox email to Markdown with YAML front matter."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dead_letter.core import (
        BundleResult,
        ConvertOptions,
        ConvertResult,
        ThreadMode,
        ThreadOrder,
        convert,
        convert_dir,
        convert_to_bundle,
    )

__all__ = [
    "__version__",
    "BundleResult",
    "ConvertOptions",
    "ConvertResult",
    "ThreadMode",
    "ThreadOrder",
    "convert",
    "convert_dir",
    "convert_to_bundle",
]
__version__ = "0.4.21"


def __getattr__(name: str) -> Any:
    """Load the conversion package only when one of its exports is used."""
    if name == "core":
        value = import_module("dead_letter.core")
    elif name in __all__:
        value = getattr(import_module("dead_letter.core"), name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, "core"})
