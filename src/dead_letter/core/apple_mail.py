"""Classify Apple Mail ``.mbox`` directories and convert them without touching them.

Apple Mail uses one directory name for two layouts: an exported package whose
mail is an inner file named ``mbox``, and a live or archived store of ``.emlx``
files. Everything below such a directory is untrusted. ``Info.plist``,
``table_of_contents`` and ``mbox.plist`` are never opened, links are never
followed out of the directory, and nothing here writes into it or deletes a
store's messages.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dead_letter.core._emlx import is_emlx_path
from dead_letter.core._mime_source import CandidateChangedError, NotRegularFileError, is_appledouble_sidecar
from dead_letter.core._paths import resolve_path

if TYPE_CHECKING:
    from dead_letter.core.types import ConvertOptions, ConvertResult

AppleMailMboxKind = Literal["export_package", "mail_store", "ambiguous", "plain_directory"]

_INNER_NAME = "mbox"
# Whether directories can be listed and written through open descriptors (POSIX).
_USE_DIR_FD = (
    {os.open, os.mkdir, os.rename, os.stat, os.unlink} <= os.supports_dir_fd
    and os.scandir in os.supports_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)
_DIR_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)
# Errors of a link that leads nowhere.
_BROKEN_LINK_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG})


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
    ``supplied_root`` is set only when a link named ``*.mbox`` led to a directory
    of another name; the link then names the package.
    """

    kind: AppleMailMboxKind
    package_root: Path
    default_output: Path
    inner_mbox: Path | None = None
    inner_signature: tuple[int, int, int, int] | None = None
    supplied_root: Path | None = None

    @property
    def label(self) -> Path:
        """The ``*.mbox`` path that names the package in results."""
        return self.supplied_root or self.package_root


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


def mirrors_into_store(store: Path, output_root: Path) -> bool:
    """Whether ``output_root`` is above ``store`` and would mirror a subdirectory back into it.

    Both paths must be resolved. Ancestors are compared by identity, so another
    spelling of one on a case-insensitive volume counts too.
    """
    for ancestor in store.parents:
        if _is_within(ancestor, output_root) and _is_within(output_root, ancestor):
            return os.path.isdir(store / store.relative_to(ancestor))
    return False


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
        # Before opening: O_NOFOLLOW does not exist on every platform.
        if not stat.S_ISREG(listed.st_mode) or resolve_path(candidate) != candidate:
            raise _unsafe_package()
        fd = os.open(
            candidate,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            opened = os.fstat(fd)
            named = os.lstat(candidate)
            resolved = resolve_path(candidate)
        finally:
            os.close(fd)
    except OSError as exc:
        if isinstance(exc, PermissionError):
            raise  # An unreadable export, not a hostile one.
        raise _unsafe_package() from exc
    if (
        not stat.S_ISREG(opened.st_mode)
        or not stat.S_ISREG(named.st_mode)
        or (listed.st_ino != 0 and not (os.path.samestat(listed, opened) and os.path.samestat(named, opened)))
        or resolved != candidate
        or not resolved.is_relative_to(package_root)
    ):
        raise _unsafe_package()
    return opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns


def _is_store_message(path: Path, package_root: Path, dir_fd: int | None = None) -> bool:
    """Whether ``path`` is, or links in-tree to, a regular ``.emlx`` file.

    ``dir_fd`` is the open parent directory, where supported. A link is resolved
    and must stay below ``package_root`` before its target is inspected. Other
    errors than a missing entry or a broken link are raised.
    """
    try:
        info = os.lstat(path) if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        resolved = path
        if stat.S_ISLNK(info.st_mode):
            # Not Path.resolve(): on Python 3.12 that also follows the link with stat().
            resolved = Path(os.path.realpath(path))
            if not resolved.is_relative_to(package_root):
                return False
            info = os.lstat(resolved)
    except OSError as exc:
        if exc.errno in _BROKEN_LINK_ERRNOS:
            return False
        raise
    if not stat.S_ISREG(info.st_mode) or not is_emlx_path(resolved):
        return False
    if info.st_ino != 0 and (path.name.startswith("._") or resolved.name.startswith("._")):
        # The same sidecar rule as directory conversion, so both agree on
        # whether the directory holds any message. Without an inode number the
        # file cannot be opened safely to probe it, and counts as a message.
        try:
            return not is_appledouble_sidecar(resolved)
        except (FileNotFoundError, CandidateChangedError, NotRegularFileError, RuntimeError):
            return False
        except OSError:
            return True
    return True


@contextmanager
def _open_listed_directory(path: Path, listed: os.stat_result) -> Iterator[int | None]:
    """Open the directory that was listed as ``listed``, without following links.

    Yields None where directories cannot be listed through a descriptor.
    """
    fd: int | None = None
    try:
        if _USE_DIR_FD:
            fd = os.open(path, _DIR_FLAGS)
        found = os.lstat(path) if fd is None else os.fstat(fd)
        if (
            not stat.S_ISDIR(found.st_mode)
            or path.is_junction()
            or (listed.st_ino != 0 and not os.path.samestat(listed, found))
            or resolve_path(path) != path
        ):
            raise OSError(f"Directory changed while it was being read: {path}")
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _contains_emlx(package_root: Path) -> bool:
    """Look for one ``.emlx`` message, without entering linked directories.

    A directory that cannot be read raises OSError. Skipping it could take a mail
    store for an ordinary directory and so drop the store's protections.
    """
    pending = [(package_root, os.lstat(package_root))]
    while pending:
        directory, listed = pending.pop()
        with (
            _open_listed_directory(directory, listed) as dir_fd,
            os.scandir(directory if dir_fd is None else dir_fd) as entries,
        ):
            for entry in entries:
                path = directory / entry.name
                if entry.is_dir(follow_symlinks=False):
                    if not entry.is_junction():
                        # DirEntry.stat() reports st_ino 0 on Windows.
                        pending.append((path, os.lstat(path) if dir_fd is None else entry.stat(follow_symlinks=False)))
                elif (is_emlx_path(path) or entry.is_symlink()) and _is_store_message(path, package_root, dir_fd):
                    return True
    return False


def classify_apple_mail_mbox(directory: str | Path) -> AppleMailMboxClassification:
    """Classify an existing directory that is named, or linked to as, ``*.mbox``.

    Raises ``ValueError`` when it is not an existing directory,
    ``AppleMailMboxError`` (``apple_mail_unsafe_package``) when its inner
    ``mbox`` is a link, special file or changing entry, and ``OSError`` when
    the directory or anything below it cannot be read.
    """
    supplied = Path(directory).expanduser()
    package_root = resolve_path(supplied)
    if not os.path.isdir(package_root):
        raise ValueError(f"Expected an existing directory: {package_root}")
    inner_signature = _admit_inner_mbox(package_root)
    has_emlx = _contains_emlx(package_root)
    supplied_root: Path | None = None
    if supplied.suffix.lower() == ".mbox" and package_root.suffix.lower() != ".mbox":
        supplied_root = resolve_path(supplied.parent) / supplied.name
    default_output = (supplied_root or package_root).with_suffix(".markdown")
    if inner_signature is not None and not has_emlx:
        return AppleMailMboxClassification(
            "export_package", package_root, default_output, package_root / _INNER_NAME, inner_signature,
            supplied_root,
        )
    kind: AppleMailMboxKind = (
        "ambiguous" if inner_signature is not None else "mail_store" if has_emlx else "plain_directory"
    )
    return AppleMailMboxClassification(kind, package_root, default_output, supplied_root=supplied_root)


# Directory conversion -------------------------------------------------------


class StoreOutputError(OSError):
    """The output directory of a mail store cannot be used, or was replaced."""


def _linked_back() -> AppleMailMboxError:
    return AppleMailMboxError(
        "apple_mail_output_inside_source",
        "Output would be written through a link or inside the Apple Mail .mbox store",
    )


class StoreOutput:
    """The output directory of one mail store, which never leads back into it.

    The resolved directory is pinned by identity, and by an open descriptor
    where the platform can write through one. Directories below it are entered
    one component at a time; a link, a junction or the store itself on the way
    raises ``AppleMailMboxError``. Use it as a context manager.
    """

    def __init__(self, store: str | Path, output: str | Path) -> None:
        self.store = resolve_path(Path(store))
        self.root = ensure_output_outside_package(
            self.store, Path(output).expanduser(), label="Apple Mail .mbox store",
        )
        self._store_stat = os.stat(self.store)
        self._root_stat: os.stat_result | None = None
        self._root_fd: int | None = None
        if os.path.lexists(self.root):
            self.pin()

    def __enter__(self) -> StoreOutput:
        return self

    def __exit__(self, *_: object) -> None:
        if self._root_fd is not None:
            os.close(self._root_fd)
            self._root_fd = None

    def pin(self) -> None:
        """Create the output directory if needed and hold on to it from now on."""
        if self._root_stat is not None:
            return self._check_root()
        fd: int | None = None
        try:
            if resolve_path(self.root) != self.root:
                raise _linked_back()
            self.root.mkdir(parents=True, exist_ok=True)
            found = self._real_directory(self.root)
            if _USE_DIR_FD:
                fd = os.open(self.root, _DIR_FLAGS)
                found = os.fstat(fd)
            self._root_stat = found
            self._check_root()
        except BaseException as exc:
            self._root_stat = None
            if fd is not None:
                os.close(fd)
            if isinstance(exc, OSError):
                raise StoreOutputError(exc.errno, exc.strerror or str(exc)) from exc
            raise
        self._root_fd = fd

    def _real_directory(self, path: Path, dir_fd: int | None = None) -> os.stat_result:
        """Inspect ``path``, refusing a link and anything that is, or is in, the store."""
        info = os.lstat(path) if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode) or path.is_junction():
            raise _linked_back()
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
        self._refuse_store(path, info)
        return info

    def _refuse_store(self, path: Path, info: os.stat_result) -> None:
        if (info.st_ino != 0 and os.path.samestat(info, self._store_stat)) or _is_within(path, self.store):
            raise _linked_back()

    def _check_root(self) -> None:
        """Confirm that the output path still names the pinned directory."""
        found, pinned = self._real_directory(self.root), self._root_stat
        if (
            pinned is None or found.st_dev != pinned.st_dev or found.st_ino != pinned.st_ino
            or resolve_path(self.root) != self.root
        ):
            raise StoreOutputError("The output directory was replaced during conversion")

    def open_directory(self, parts: tuple[str, ...], *, create: bool) -> int | None:
        """Enter ``parts`` below the output directory; the caller closes the descriptor.

        Returns None where the platform has no usable descriptors, and when a
        directory is missing and ``create`` is false.
        """
        if self._root_stat is None:
            return None  # A dry run into a directory that does not exist yet.
        self._check_root()
        path = self.root
        current = None if self._root_fd is None else os.dup(self._root_fd)
        try:
            for part in parts:
                path /= part
                if create:
                    with suppress(FileExistsError):
                        if current is None:
                            path.mkdir()
                        else:
                            os.mkdir(part, dir_fd=current)
                try:
                    self._real_directory(path, current)
                except FileNotFoundError:
                    if create:
                        raise
                    if current is not None:
                        os.close(current)
                    return None
                if current is not None:
                    child = os.open(part, _DIR_FLAGS, dir_fd=current)
                    os.close(current)
                    current = child
                    self._refuse_store(path, os.fstat(current))
        except BaseException:
            if current is not None:
                with suppress(OSError):
                    os.close(current)
            raise
        return current

    def check_directory(self, parts: tuple[str, ...], dir_fd: int | None) -> None:
        """Confirm, by path, that ``parts`` still leads to the directory entered as ``dir_fd``."""
        self._check_root()
        path, info = self.root, None
        for part in parts:
            path /= part
            info = self._real_directory(path)
        if info is not None and dir_fd is not None and info.st_ino != 0:
            if not os.path.samestat(info, os.fstat(dir_fd)):
                raise StoreOutputError("An output directory was replaced during conversion")

    def write_report(self, report: dict[str, Any], *, filename: str = ".dead-letter-report.json") -> Path:
        """Atomically write a report into the pinned directory; any refusal is an OSError."""
        from dead_letter.core.report import write_report

        try:
            self.pin()
            if self._root_fd is None:
                return write_report(report, self.root, filename=filename)
            temporary = f".{filename}.{uuid.uuid4().hex}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(temporary, flags, 0o666, dir_fd=self._root_fd)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(report, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                self._check_root()
                os.replace(temporary, filename, src_dir_fd=self._root_fd, dst_dir_fd=self._root_fd)
            except BaseException:
                with suppress(OSError):
                    os.unlink(temporary, dir_fd=self._root_fd)
                raise
        except AppleMailMboxError as exc:
            raise StoreOutputError(str(exc)) from exc
        return self.root / filename


def convert_mail_store(target: StoreOutput, *, options: ConvertOptions | None = None) -> list[ConvertResult]:
    """Convert a store's ``.eml`` and ``.emlx`` files into ``target``; never delete one.

    The store is listed once. An existing output subdirectory that is a link or
    leads into the store raises ``AppleMailMboxError`` before anything is
    written, also in a dry run, and ``StoreOutputError`` means that the output
    directory is unusable. A subdirectory that changes later fails its files.
    """
    from dead_letter.core._pipeline import (
        _SOURCE_FILE_SUFFIXES, _Admission, _admitted_file_failure, _convert, _snapshot_eml_files,
    )
    from dead_letter.core.types import ConvertOptions

    opts = replace(options or ConvertOptions(), delete_eml=False)
    store = target.store
    files = _snapshot_eml_files(store, suffixes=_SOURCE_FILE_SUFFIXES)
    for parts in sorted({listed.relative_to(store).parent.parts for listed, _admitted, _identity in files}):
        # Other problems, such as a file in the way, fail only the files below.
        with suppress(OSError):
            found = target.open_directory(parts, create=False)
            if found is not None:
                os.close(found)
    if opts.report or not opts.dry_run:
        target.pin()

    def convert_one(listed: Path, admitted: Path, identity: tuple[int, int]) -> ConvertResult:
        parts = listed.relative_to(store).parent.parts
        dir_fd: int | None = None
        try:
            dir_fd = target.open_directory(parts, create=not opts.dry_run)
        except (OSError, AppleMailMboxError) as exc:
            failure = _admitted_file_failure(store, listed, opts, error=f"cannot use the output directory: {exc}")
            failure.error_code = exc.code if isinstance(exc, AppleMailMboxError) else "output_unusable"
            return failure
        try:
            resolved = listed.resolve()
            if resolved != admitted or not resolved.is_relative_to(store) or not resolved.is_file():
                return _admitted_file_failure(store, listed, opts)
            return _convert(
                resolved,
                output=f"{target.root.joinpath(*parts)}{os.sep}",
                options=opts,
                admission=_Admission(
                    store, listed, identity,
                    verify_resolved=lambda path: path == admitted and path.is_relative_to(store),
                    allowed_suffixes=_SOURCE_FILE_SUFFIXES,
                ),
                output_dir_fd=dir_fd,
                # Runs right before the note is created and again after it is
                # written; a failure then removes the note.
                before_commit=None if opts.dry_run else partial(target.check_directory, parts, dir_fd),
            )
        except OSError:
            return _admitted_file_failure(store, listed, opts)
        except (ValueError, RuntimeError) as exc:
            return _admitted_file_failure(store, listed, opts, error=str(exc))
        finally:
            if dir_fd is not None:
                os.close(dir_fd)

    return [convert_one(*entry) for entry in files]


def convert_plain_directory(
    directory: str | Path, *, output: str | Path | None = None, options: ConvertOptions | None = None,
) -> list[ConvertResult]:
    """``convert_dir`` for a ``*.mbox`` directory classified as holding no ``.emlx`` file.

    Reads, and with ``delete_eml`` deletes, ``.eml`` files only, so a message
    store that appears after the classification is left alone.
    """
    from dead_letter.core._pipeline import (
        _EML_ONLY_SUFFIXES, _iter_admitted_files, _restrict_source_suffixes, _snapshot_eml_files,
    )
    from dead_letter.core.types import ConvertOptions

    source_dir = resolve_path(Path(directory).expanduser())
    if not source_dir.is_dir():
        raise ValueError(f"Expected a directory: {source_dir}")
    output_root = Path(output).expanduser() if output is not None else None
    with _restrict_source_suffixes(_EML_ONLY_SUFFIXES):
        files = _snapshot_eml_files(source_dir, suffixes=_EML_ONLY_SUFFIXES)
        return list(_iter_admitted_files(source_dir, files, output_root, replace(options or ConvertOptions())))
