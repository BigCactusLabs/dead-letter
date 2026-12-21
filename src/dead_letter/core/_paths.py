"""Path resolution shared by the core importers and the backend."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_path(path: Path) -> Path:
    """``Path.resolve()`` with the Python 3.13+ result for a symlink loop.

    Python 3.12 raises RuntimeError for a loop; 3.13+ returns the non-strict
    ``os.path.realpath`` result, which this returns on every version, so the
    loop is refused only when the path is used. NUL bytes and lone surrogates
    still raise ValueError (UnicodeEncodeError).
    """
    try:
        return path.resolve()
    except RuntimeError:
        return Path(os.path.realpath(path))
