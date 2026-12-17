"""dead-letter: Convert .eml and .mbox email to Markdown with YAML front matter."""

# A timeout-only MBOX worker is started with ``-m dead_letter._mbox_worker``,
# so this package is imported before the worker module runs. Arm the worker's
# deadline and parent watch here, before the parser imports below, so a slow
# import cannot outlive a parent that has already exited (#383).
try:
    from dead_letter._mbox_worker import _bound_lifetime as _arm_worker_lifetime

    _arm_worker_lifetime()
except (OSError, ValueError):
    pass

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
__version__ = "0.4.13"
