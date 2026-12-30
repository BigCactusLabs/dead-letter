"""Shared filesystem helpers for CLI, MCP, and watch commands."""

from __future__ import annotations

import errno
import os
import stat
import sys
import unicodedata
from pathlib import Path

from dead_letter.core._paths import resolve_path as resolve_path


def expand_user_path(path: str | Path, *, label: str = "path") -> Path:
    """Expand a leading ``~`` or ``~user`` in a caller-supplied path.

    ``Path.expanduser()`` raises RuntimeError when the home directory cannot
    be determined, as for an unknown ``~user``; this raises ValueError
    instead, so callers report it like any other invalid path.
    """
    try:
        return Path(path).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"{label} names a home directory that cannot be determined") from exc


def resolve_user_path(path: str | Path, *, label: str = "path") -> Path:
    """Expand ``~`` and resolve a caller path.

    Raises ValueError for an indeterminate home, a NUL byte or a surrogate. A
    symlink loop or an overlong name resolves without error on every Python
    and is refused only when the path is used.
    """
    return resolve_path(expand_user_path(path, label=label))


# Errors that mean "no such usable path". Anything else, such as
# PermissionError, propagates as the bare pathlib predicate would raise it.
_MISSING_PATH_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG})


def _probe(path: Path, predicate: str) -> bool:
    try:
        return getattr(path, predicate)()
    except ValueError:
        return False
    except OSError as exc:
        if exc.errno in _MISSING_PATH_ERRNOS:
            return False
        raise


def path_exists(path: Path) -> bool:
    """``Path.exists()``, but False for a path too long or looping to name a file.

    Python 3.12 and 3.13 raise ENAMETOOLONG or ELOOP here where 3.14 returns False.
    """
    return _probe(path, "exists")


def path_is_dir(path: Path) -> bool:
    """``Path.is_dir()`` with the same handling as ``path_exists``."""
    return _probe(path, "is_dir")


def path_is_file(path: Path) -> bool:
    """``Path.is_file()`` with the same handling as ``path_exists``."""
    return _probe(path, "is_file")


def _folded(name: str) -> str:
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _requested_link(path: Path, reported: Path) -> Path:
    """Return the canonical spelling of the link `path` names.

    F_GETPATH may report any hard link of a file, whichever one was opened.
    """
    real = Path(os.path.realpath(path, strict=True))
    if reported == real:
        return reported
    parent = _os_canonical_path(real.parent, directory_only=True)
    if reported.parent == parent and _folded(reported.name) == _folded(real.name):
        return reported
    return parent / real.name


def _os_canonical_path(path: Path, *, directory_only: bool = False) -> Path:
    """Return the filesystem's canonical spelling for an existing path."""
    if sys.platform == "darwin":
        try:
            import fcntl

            get_path = fcntl.F_GETPATH  # type: ignore[attr-defined]
            # Open only directories and regular files: opening a FIFO or device
            # can block the event loop (a FIFO with no writer never returns).
            mode = os.stat(path).st_mode
            if not (stat.S_ISDIR(mode) or (stat.S_ISREG(mode) and not directory_only)):
                raise OSError(errno.EINVAL, "not a directory or regular file", str(path))
            # O_NONBLOCK guards against the path being replaced after the stat.
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0)
            if directory_only:
                flags |= getattr(os, "O_DIRECTORY", 0)
            fd = os.open(path, flags)
        except (ImportError, AttributeError, OSError):
            pass
        else:
            try:
                # F_GETPATH fills a MAXPATHLEN (1024 byte) buffer and NUL-terminates it.
                raw = fcntl.fcntl(fd, get_path, bytes(1024))
                if b"\0" in raw:
                    spelled = os.fsdecode(raw.split(b"\0", 1)[0])
                    if spelled and Path(spelled).is_absolute():
                        # RustNotify rejects surrogate-escaped non-UTF-8 strings.
                        spelled.encode("utf-8")
                        reported = Path(spelled)
                        return _requested_link(path, reported) if stat.S_ISREG(mode) else reported
            except (OSError, UnicodeEncodeError):
                pass
            finally:
                os.close(fd)
    try:
        resolved = os.path.realpath(path, strict=True)
        resolved.encode("utf-8")
        return Path(resolved)
    except (OSError, UnicodeEncodeError):
        return path


def canonicalize_existing_prefix(path: Path) -> Path:
    """Resolve ``path`` and spell its deepest existing ancestor as the OS reports it."""
    resolved = resolve_path(path)
    tail: list[str] = []
    current = resolved
    while True:
        try:
            mode = os.stat(current).st_mode
        except OSError:
            if current == current.parent:
                return resolved
            tail.append(current.name)
            current = current.parent
            continue
        return _os_canonical_path(current, directory_only=stat.S_ISDIR(mode)).joinpath(*reversed(tail))


def is_link(path: Path) -> bool:
    """Whether ``path`` itself is a symlink or a Windows junction.

    Uses ``os.path.islink``/``os.path.isjunction`` so Python 3.12 matches 3.14+
    and returns False when an ancestor directory cannot be searched.
    """
    return os.path.islink(path) or os.path.isjunction(path)


def path_is_within(path: Path, root: Path) -> bool:
    """Compare resolved paths, including filesystem aliases of existing ancestors.

    If the root cannot be inspected, match its nearest accessible ancestor
    by identity and the remaining components exactly. Volumes without inode
    information cannot tell a letter-case or Unicode alias from another
    directory, so names that differ only that way count as the same.
    """
    if path.is_relative_to(root):
        return True
    anchor = root
    while True:
        try:
            root_stat = anchor.stat()
            break
        except OSError:
            if anchor == anchor.parent:
                return False
            anchor = anchor.parent
    if not root_stat.st_ino:
        folded_root = [_folded(part) for part in root.parts]
        return [_folded(part) for part in path.parts[:len(folded_root)]] == folded_root
    tail = root.relative_to(anchor).parts
    for ancestor in (path, *path.parents):
        try:
            if os.path.samestat(ancestor.stat(), root_stat):
                return path.relative_to(ancestor).parts[:len(tail)] == tail
        except OSError:
            continue
    return False


def check_directory_destination(path: Path) -> None:
    """Raise OSError if ``path`` cannot be an existing or creatable directory.

    Changes nothing on disk. A missing directory is fine as long as its
    nearest existing ancestor is a directory; a symlink loop, an overlong
    name or a non-directory along the way raises the OSError the later
    ``mkdir`` or write would have raised. Permission is not checked.
    """
    current = path
    while True:
        try:
            info = os.stat(current)
        except FileNotFoundError:
            if current.parent == current:
                raise
            current = current.parent
            continue
        if not stat.S_ISDIR(info.st_mode):
            code = errno.EEXIST if current == path else errno.ENOTDIR
            raise OSError(code, os.strerror(code), str(path))
        return
