"""Regular-file opening and AppleDouble sidecar sniffing for MIME sources."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SYMLINK_NOFOLLOW_ERRNOS = frozenset(
    code
    for name in ("ELOOP", "EMLINK", "EFTYPE")
    if (code := getattr(errno, name, None)) is not None
)
_SOURCE_OPEN_FLAGS = (
    os.O_RDONLY
    | _O_NONBLOCK
    | getattr(os, "O_NOCTTY", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)


class NotRegularFileError(OSError):
    """The opened source is a FIFO, device, directory or other non-regular file."""


class CandidateChangedError(OSError):
    """The candidate path changed, escaped, or lost verifiable identity before probing."""


APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"


@contextmanager
def _open_regular_file(
    path: str | Path,
    *,
    nofollow: bool = False,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """Open ``path`` once; yield a binary reader and its ``fstat`` for a regular file.

    The open is nonblocking, so a FIFO or device named like a source returns at
    once and is rejected from the descriptor's own type before any read. A
    regular file is yielded in blocking mode. Callers check identity and read
    through this same descriptor, never through the path again.
    """
    flags = _SOURCE_OPEN_FLAGS | (_O_NOFOLLOW if nofollow else 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise NotRegularFileError(f"Expected a regular file: {path}")
        if _O_NONBLOCK:
            os.set_blocking(descriptor, True)
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with handle:
        yield handle, opened


def is_appledouble_sidecar(path: Path) -> bool:
    """Return True when a resolved regular file starts with the AppleDouble magic.

    Callers should check for a ``._`` filename first to avoid opening ordinary
    mail unnecessarily. Opens nonblocking (with ``O_NOFOLLOW`` where available)
    to reject FIFOs/devices and symlinks, raises ``CandidateChangedError`` if
    the path changes or loses verifiable identity, and lets
    ``FileNotFoundError`` propagate if the entry disappears.
    """
    listed = path.lstat()
    if stat.S_ISLNK(listed.st_mode):
        raise CandidateChangedError(f"Candidate changed before reading its header: {path}")
    if not stat.S_ISREG(listed.st_mode):
        raise NotRegularFileError(f"Expected a regular file: {path}")
    try:
        with _open_regular_file(path, nofollow=True) as (handle, opened):
            try:
                resolved = path.resolve(strict=True)
            except RuntimeError as exc:
                raise CandidateChangedError(
                    f"Candidate changed before reading its header: {path}"
                ) from exc
            if not (
                opened.st_ino != 0
                and os.path.samestat(listed, opened)
                and resolved == path
            ):
                raise CandidateChangedError(
                    f"Candidate changed before reading its header: {path}"
                )
            return handle.read(4) == APPLEDOUBLE_MAGIC
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
            raise CandidateChangedError(
                f"Candidate changed before reading its header: {path}"
            ) from exc
        raise
