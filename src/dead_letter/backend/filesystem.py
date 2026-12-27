"""Shared filesystem helpers for browse and watch features."""

from __future__ import annotations

import errno
import os
import posixpath
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Literal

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


@dataclass(slots=True)
class FsEntry:
    name: str
    path: str
    input_path: str
    type: Literal["file", "directory"]
    size: int
    modified: str


class FilesystemBrowser:
    """Browse the local filesystem within a configured root directory."""

    def __init__(self, *, root: str | Path | None = None) -> None:
        self._root = Path(root or Path.home()).expanduser().resolve()

    @property
    def root(self) -> Path:
        return self._root

    def normalize_relative(self, relative_path: str | None) -> str:
        raw = (relative_path or "").strip()
        if raw in {"", "."}:
            return ""

        if raw.startswith(("\\\\", "//")):
            raise PermissionError(f"absolute or UNC paths are not allowed: {relative_path}")
        win_path = PureWindowsPath(raw)
        if win_path.drive or win_path.root:
            raise PermissionError(f"absolute or drive-relative paths are not allowed: {relative_path}")
        candidate_path = Path(raw)
        if candidate_path.is_absolute():
            raise PermissionError(f"absolute paths are not allowed: {relative_path}")

        normalized = posixpath.normpath(candidate_path.as_posix())
        if normalized in {"", "."}:
            return ""
        if normalized == ".." or normalized.startswith("../"):
            raise PermissionError(f"path escapes configured root: {relative_path}")
        return normalized

    def resolve_relative(self, relative_path: str | None) -> Path:
        normalized = self.normalize_relative(relative_path)
        if normalized == "":
            return self._root

        resolved = resolve_path(self._root / Path(normalized))
        if not resolved.is_relative_to(self._root):
            raise PermissionError(f"path escapes configured root: {relative_path}")
        return resolved

    def to_relative(self, path: str | Path) -> str:
        resolved = Path(path).expanduser().resolve()
        if resolved == self._root:
            return ""
        if not resolved.is_relative_to(self._root):
            raise PermissionError(f"path escapes configured root: {path}")
        return resolved.relative_to(self._root).as_posix()

    def list_dir(self, relative_path: str | None, *, filter_ext: str | None = None) -> list[FsEntry]:
        normalized_path = self.normalize_relative(relative_path)
        target = self.resolve_relative(normalized_path)
        if not path_exists(target):
            raise FileNotFoundError(f"path does not exist: {relative_path}")
        if not path_is_dir(target):
            raise ValueError(f"path is not a directory: {relative_path}")

        entries: list[FsEntry] = []
        filter_lower = filter_ext.lower() if filter_ext else None
        with os.scandir(target) as scan:
            for dirent in scan:
                name = dirent.name
                if name.startswith("."):
                    continue

                try:
                    is_dir = dirent.is_dir()
                    if not is_dir and filter_lower and Path(name).suffix.lower() != filter_lower:
                        continue

                    stat = dirent.stat()
                    item = Path(dirent.path)
                    input_path = str(item.resolve())
                    if not Path(input_path).is_relative_to(self._root):
                        raise PermissionError(f"path escapes configured root: {item}")
                    entry_path = name if normalized_path == "" else f"{normalized_path}/{name}"
                except (OSError, PermissionError, ValueError):
                    continue

                entries.append(
                    FsEntry(
                        name=name,
                        path=entry_path,
                        input_path=input_path,
                        type="directory" if is_dir else "file",
                        size=0 if is_dir else stat.st_size,
                        modified=datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                    )
                )

        entries.sort(key=lambda entry: (0 if entry.type == "directory" else 1, entry.name.lower()))
        return entries
