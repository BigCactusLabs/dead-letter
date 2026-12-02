"""Atomic rename that never replaces an existing destination."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path


class NoReplaceRenameUnavailable(OSError):
    """This platform's C library has no atomic no-replace rename call."""


def rename_noreplace(source: Path, target: Path) -> None:
    """Rename ``source`` to ``target`` atomically unless ``target`` exists.

    A taken ``target``, even an empty file or directory, raises FileExistsError
    and leaves both paths as they were. Uses renameat2(RENAME_NOREPLACE) on
    Linux, renamex_np(RENAME_EXCL) on macOS and os.rename on Windows. Raises
    NoReplaceRenameUnavailable when the call is missing. A filesystem that
    rejects the flag fails with the call's own OSError (EINVAL on Linux, ENOTSUP
    on macOS FAT and exFAT) and renames nothing.
    """
    if os.name == "nt":
        os.rename(source, target)  # Windows rename never replaces an existing path.
        return
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "linux":
            rename = libc.renameat2
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            args = (-100, os.fsencode(source), -100, os.fsencode(target), 1)  # AT_FDCWD, RENAME_NOREPLACE
        elif sys.platform == "darwin":
            rename = libc.renamex_np
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            args = (os.fsencode(source), os.fsencode(target), 4)  # RENAME_EXCL
        else:
            raise AttributeError("No supported exclusive rename")
    except (AttributeError, OSError) as exc:
        raise NoReplaceRenameUnavailable("Atomic no-replace rename is unavailable") from exc
    rename.restype = ctypes.c_int
    # ctypes calls must not bypass the Python audit event used by os.rename.
    sys.audit("os.rename", os.fspath(source), os.fspath(target), -1, -1)
    if rename(*args):
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))
