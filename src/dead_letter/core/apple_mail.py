"""Classify Apple Mail ``.mbox`` directories without reading their metadata files.

Apple Mail uses one directory name for two layouts: an exported package whose
mail is an inner file named ``mbox``, and a live or archived store of ``.emlx``
files. Everything below such a directory is untrusted. ``Info.plist``,
``table_of_contents`` and ``mbox.plist`` are never opened, links are never
followed out of the directory, and nothing here writes or deletes.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dead_letter.core._emlx import is_emlx_path
from dead_letter.core._mime_source import CandidateChangedError, NotRegularFileError, is_appledouble_sidecar
from dead_letter.core._paths import resolve_path

AppleMailMboxKind = Literal["export_package", "mail_store", "ambiguous", "plain_directory"]

_INNER_NAME = "mbox"


class AppleMailMboxError(ValueError):
    """A refused Apple Mail ``.mbox`` directory; the message is fixed, safe text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class AppleMailMboxClassification:
    """What a ``.mbox`` directory holds.

    ``inner_signature`` is the (st_dev, st_ino, st_size, st_mtime_ns) of the
    opened inner file. Later opens must match it, so a replacement is refused.
    """

    kind: AppleMailMboxKind
    package_root: Path
    default_output: Path
    inner_mbox: Path | None = None
    inner_signature: tuple[int, int, int, int] | None = None


def _is_within(path: Path, root: Path) -> bool:
    """Whether resolved ``path`` is ``root`` or below it, also by another spelling.

    Resolving does not normalize letter case or Unicode form, so on a
    case-insensitive volume the existing ancestors are compared by identity too.
    """
    if path == root or path.is_relative_to(root):
        return True
    try:
        root_stat = os.stat(root)
    except OSError:
        return False
    if not root_stat.st_ino:
        folded = [part.casefold() for part in root.parts]
        return [part.casefold() for part in path.parts[:len(folded)]] == folded
    for ancestor in (path, *path.parents):
        try:
            if os.path.samestat(os.stat(ancestor), root_stat):
                return True
        except (OSError, ValueError):
            continue
    return False


def ensure_output_outside_package(
    package_root: Path, output_root: Path, *, label: str = "Apple Mail .mbox",
) -> Path:
    """Return the resolved output directory, refusing one equal to or inside the package."""
    root_resolved = resolve_path(package_root)
    output_resolved = resolve_path(output_root)
    if _is_within(output_resolved, root_resolved):
        raise AppleMailMboxError(
            "apple_mail_output_inside_source", f"Output must be a directory outside the {label} directory",
        )
    return output_resolved


def _unsafe_package() -> AppleMailMboxError:
    return AppleMailMboxError(
        "apple_mail_unsafe_package",
        "Apple Mail .mbox package inner mbox entry must be a regular file, not a link or special file",
    )


def _has_inner_entry(package_root: Path) -> bool:
    # Compare listed names: a case-insensitive volume would also open "MBOX".
    with os.scandir(package_root) as entries:
        return any(entry.name == _INNER_NAME for entry in entries)


def _admit_inner_mbox(package_root: Path) -> tuple[int, int, int, int] | None:
    """The identity of the inner ``mbox`` file, or None when there is none."""
    if not _has_inner_entry(package_root):
        return None
    candidate = package_root / _INNER_NAME
    try:
        listed = os.lstat(candidate)
        if stat.S_ISDIR(listed.st_mode) and not candidate.is_junction():
            return None  # An ordinary subdirectory; the .emlx scan still walks it.
        if not stat.S_ISREG(listed.st_mode):
            raise _unsafe_package()
        fd = os.open(
            candidate,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            opened = os.fstat(fd)
            resolved = resolve_path(candidate)
        finally:
            os.close(fd)
    except OSError as exc:
        if isinstance(exc, PermissionError):
            raise  # An unreadable export, not a hostile one.
        raise _unsafe_package() from exc
    if (
        not stat.S_ISREG(opened.st_mode)
        or (listed.st_ino != 0 and not os.path.samestat(listed, opened))
        or resolved != candidate
        or not resolved.is_relative_to(package_root)
    ):
        raise _unsafe_package()
    return opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns


def _is_store_message(path: Path, package_root: Path) -> bool:
    """Whether ``path`` is, or links in-tree to, a regular ``.emlx`` file."""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    if not is_emlx_path(resolved) or not resolved.is_relative_to(package_root):
        return False
    if info.st_ino != 0 and (path.name.startswith("._") or resolved.name.startswith("._")):
        # The same sidecar rule as directory conversion, so both agree on
        # whether the directory holds any message.
        try:
            return not is_appledouble_sidecar(resolved)
        except (FileNotFoundError, CandidateChangedError, NotRegularFileError, RuntimeError):
            return False
        except OSError:
            return True
    return True


def _contains_emlx(package_root: Path) -> bool:
    """Look for one ``.emlx`` message, without entering linked directories."""
    pending = [package_root]
    while pending:
        directory = pending.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            continue  # Directory conversion skips it as well.
        with entries:
            while True:
                try:
                    entry = next(entries)
                except (StopIteration, OSError):
                    break
                path = directory / entry.name
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if not entry.is_junction():
                            pending.append(path)
                        continue
                    candidate = is_emlx_path(path) or entry.is_symlink()
                except OSError:
                    continue
                if candidate and _is_store_message(path, package_root):
                    return True
    return False


def classify_apple_mail_mbox(directory: str | Path) -> AppleMailMboxClassification:
    """Classify an existing directory whose name ends in ``.mbox``.

    Raises ``ValueError`` when it is not an existing directory,
    ``AppleMailMboxError`` (``apple_mail_unsafe_package``) when its inner
    ``mbox`` is a link, special file or changing entry, and ``OSError`` when
    the directory itself cannot be read.
    """
    package_root = resolve_path(Path(directory).expanduser())
    if not os.path.isdir(package_root):
        raise ValueError(f"Expected an existing directory: {package_root}")
    inner_signature = _admit_inner_mbox(package_root)
    has_emlx = _contains_emlx(package_root)
    default_output = package_root.with_suffix(".markdown")
    if inner_signature is not None and not has_emlx:
        return AppleMailMboxClassification(
            "export_package", package_root, default_output, package_root / _INNER_NAME, inner_signature,
        )
    kind: AppleMailMboxKind = (
        "ambiguous" if inner_signature is not None else "mail_store" if has_emlx else "plain_directory"
    )
    return AppleMailMboxClassification(kind, package_root, default_output)
