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
import shutil
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, TextIO

from dead_letter.core import _pipeline
from dead_letter.core._emlx import is_emlx_path
from dead_letter.core._mime_source import CandidateChangedError, NotRegularFileError, is_appledouble_sidecar
from dead_letter.core._paths import resolve_path

if TYPE_CHECKING:
    from dead_letter.core.types import AttachmentPart, ConvertOptions, ConvertResult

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
    of another name; the link then names the package. ``root_identity`` is the
    (st_dev, st_ino) of the classified directory, which later steps require.
    """

    kind: AppleMailMboxKind
    package_root: Path
    default_output: Path
    inner_mbox: Path | None = None
    inner_signature: tuple[int, int, int, int] | None = None
    supplied_root: Path | None = None
    root_identity: tuple[int, int] | None = field(default=None, compare=False)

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
            target = _pipeline._resolve_within_root(path, package_root)
            if target is None:
                return False
            resolved, info = target, os.lstat(target)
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
    """Look for ``.emlx`` messages, without entering linked directories.

    A directory that cannot be read raises OSError. Skipping it could take a mail
    store for an ordinary directory and so drop the store's protections. The
    whole tree is therefore listed, also after the first message.
    """
    found = False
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
                elif not found and (is_emlx_path(path) or entry.is_symlink()):
                    found = _is_store_message(path, package_root, dir_fd)
    return found


def _directory_identity(path: Path, expected: tuple[int, int] | None = None) -> tuple[int, int]:
    """The (st_dev, st_ino) of the real directory at the resolved ``path``.

    A link, a junction, anything but a directory and, with ``expected``, another
    directory raise OSError.
    """
    info = os.lstat(path)
    identity = info.st_dev, info.st_ino
    if (
        not stat.S_ISDIR(info.st_mode) or path.is_junction() or resolve_path(path) != path
        or (expected is not None and identity != expected)
    ):
        raise OSError(f"Directory was replaced: {path}")
    return identity


def classify_apple_mail_mbox(directory: str | Path) -> AppleMailMboxClassification:
    """Classify an existing directory that is named, or linked to as, ``*.mbox``.

    Raises ``ValueError`` when it is not an existing directory,
    ``AppleMailMboxError`` (``apple_mail_unsafe_package``) when its inner
    ``mbox`` is a link, special file or changing entry, and ``OSError`` when
    the directory or anything below it cannot be read, or the directory is
    replaced meanwhile.
    """
    supplied = Path(directory).expanduser()
    package_root = resolve_path(supplied)
    if not os.path.isdir(package_root):
        raise ValueError(f"Expected an existing directory: {package_root}")
    root_identity = _directory_identity(package_root)
    inner_signature = _admit_inner_mbox(package_root)
    has_emlx = _contains_emlx(package_root)
    _directory_identity(package_root, root_identity)
    supplied_root: Path | None = None
    if supplied.suffix.lower() == ".mbox" and package_root.suffix.lower() != ".mbox":
        supplied_root = resolve_path(supplied.parent) / supplied.name
    default_output = (supplied_root or package_root).with_suffix(".markdown")
    if inner_signature is not None and not has_emlx:
        return AppleMailMboxClassification(
            "export_package", package_root, default_output, package_root / _INNER_NAME, inner_signature,
            supplied_root, root_identity,
        )
    kind: AppleMailMboxKind = (
        "ambiguous" if inner_signature is not None else "mail_store" if has_emlx else "plain_directory"
    )
    return AppleMailMboxClassification(
        kind, package_root, default_output, supplied_root=supplied_root, root_identity=root_identity,
    )


# Directory conversion -------------------------------------------------------


class StoreOutputError(OSError):
    """The output directory cannot be used, or was replaced."""


class SourceReplacedError(OSError):
    """The Apple Mail directory is no longer the one that was classified."""


_OUTPUT_REPLACED = "An output directory was replaced during conversion"
_PACKAGE_LABEL = "Apple Mail .mbox package"


class StoreOutput:
    """The output directory of one Apple Mail directory, which never leads back into it.

    The resolved directory is pinned by identity, and by an open descriptor
    where the platform can write through one. Directories below it are entered
    one component at a time and must stay the ones entered first; a link, a
    junction or the source itself on the way raises ``AppleMailMboxError``.
    ``label`` names the source in messages. With ``expected_store_identity``,
    ``store`` must be a resolved path that still names that directory, or
    ``SourceReplacedError`` is raised. Use it as a context manager.

    Where no descriptor is available, a file is removed after a failure only
    while its path still leads to it; otherwise it is left behind.
    """

    def __init__(
        self, store: str | Path, output: str | Path, *, label: str = "Apple Mail .mbox store",
        expected_store_identity: tuple[int, int] | None = None,
    ) -> None:
        self.label = label
        self.store = resolve_path(Path(store)) if expected_store_identity is None else Path(store)
        self._store_identity = expected_store_identity
        self._store_identity = self.check_source()
        self.root = ensure_output_outside_package(self.store, Path(output).expanduser(), label=label)
        self._root_stat: os.stat_result | None = None
        self._root_fd: int | None = None
        # The identity of every directory entered below the root, by its parts.
        self._dir_identities: dict[tuple[str, ...], tuple[int, int]] = {}
        if os.path.lexists(self.root):
            self.pin()

    def __enter__(self) -> StoreOutput:
        return self

    def __exit__(self, *_: object) -> None:
        if self._root_fd is not None:
            os.close(self._root_fd)
            self._root_fd = None

    def check_source(self) -> tuple[int, int]:
        """Confirm that the source path still names the admitted directory."""
        try:
            return _directory_identity(self.store, self._store_identity)
        except OSError as exc:
            raise SourceReplacedError(f"The {self.label} directory was replaced or cannot be read") from exc

    def _linked_back(self) -> AppleMailMboxError:
        return AppleMailMboxError(
            "apple_mail_output_inside_source",
            f"Output would be written through a link or inside the {self.label}",
        )

    def pin(self) -> None:
        """Create the output directory if needed and hold on to it from now on."""
        if self._root_stat is not None:
            return self._check_root()
        fd: int | None = None
        try:
            if resolve_path(self.root) != self.root:
                raise self._linked_back()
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
        """Inspect ``path``, refusing a link and anything that is, or is in, the source."""
        info = os.lstat(path) if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode) or path.is_junction():
            raise self._linked_back()
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
        self._refuse_store(path, info)
        return info

    def _refuse_store(self, path: Path, info: os.stat_result) -> None:
        same = info.st_ino != 0 and (info.st_dev, info.st_ino) == self._store_identity
        if same or _is_within(path, self.store):
            raise self._linked_back()

    def _check_root(self) -> None:
        """Confirm that the output path still names the pinned directory."""
        found, pinned = self._real_directory(self.root), self._root_stat
        if (
            pinned is None or found.st_dev != pinned.st_dev or found.st_ino != pinned.st_ino
            or resolve_path(self.root) != self.root
        ):
            raise StoreOutputError("The output directory was replaced during conversion")

    def open_directory(self, parts: tuple[str, ...], *, create: bool, mode: int = 0o777) -> int | None:
        """Enter ``parts`` below the output directory; the caller closes the descriptor.

        Returns None where the platform has no usable descriptors, and when a
        directory is missing and ``create`` is false. A directory that is not the
        one entered under this name before raises ``StoreOutputError``.
        """
        if self._root_stat is None:
            return None  # A dry run into a directory that does not exist yet.
        self._check_root()
        path = self.root
        current = None if self._root_fd is None else os.dup(self._root_fd)
        try:
            for depth, part in enumerate(parts, 1):
                path /= part
                if create:
                    with suppress(FileExistsError):
                        if current is None:
                            path.mkdir(mode)
                        else:
                            os.mkdir(part, mode, dir_fd=current)
                try:
                    info = self._real_directory(path, current)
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
                    info = os.fstat(current)
                    self._refuse_store(path, info)
                identity = info.st_dev, info.st_ino
                if self._dir_identities.setdefault(parts[:depth], identity) != identity:
                    raise StoreOutputError(_OUTPUT_REPLACED)
        except BaseException:
            if current is not None:
                with suppress(OSError):
                    os.close(current)
            raise
        return current

    def check_directory(self, parts: tuple[str, ...], dir_fd: int | None) -> None:
        """Confirm, by path, that ``parts`` still leads to the directories entered before."""
        self._check_root()
        path, info = self.root, None
        for depth, part in enumerate(parts, 1):
            path /= part
            info = self._real_directory(path)
            if self._dir_identities.get(parts[:depth]) != (info.st_dev, info.st_ino):
                raise StoreOutputError(_OUTPUT_REPLACED)
        if info is not None and dir_fd is not None:
            entered = os.fstat(dir_fd)
            if (info.st_dev, info.st_ino) != (entered.st_dev, entered.st_ino):
                raise StoreOutputError(_OUTPUT_REPLACED)

    # Publication ------------------------------------------------------------

    @contextmanager
    def _entered(self, directory: Path | None) -> Iterator[tuple[Path, int | None, Callable[[], None]]]:
        """Enter ``directory``, the root or an existing directory below it, for one publication.

        Yields its path, its descriptor where available and a check that the path
        still leads to it.
        """
        self.pin()
        path = self.root if directory is None else directory
        parts = path.relative_to(self.root).parts
        known = parts in self._dir_identities
        dir_fd = self.open_directory(parts, create=False)
        check = partial(self.check_directory, parts, dir_fd)
        try:
            check()
            yield path, dir_fd, check
        finally:
            if not known:
                # Resume staging has one directory per record; do not collect them.
                self._dir_identities.pop(parts, None)
            if dir_fd is not None:
                os.close(dir_fd)

    def _discard_file(
        self, path: Path, identity: tuple[int, int] | None, dir_fd: int | None, check: Callable[[], None],
    ) -> None:
        """Remove a file created here, unless its name may now belong to something else."""
        with suppress(OSError, ValueError, RuntimeError):
            if dir_fd is None:
                check()
            info = os.lstat(path) if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                os.unlink(path if dir_fd is None else path.name, dir_fd=dir_fd)

    def publish_note(self, name: str, write: Callable[[TextIO], object], *, directory: Path | None = None) -> Path:
        """Create ``name`` or a free variant in ``directory`` and fill it with ``write``."""
        with self._entered(directory) as (parent, dir_fd, check):
            handle, created = _pipeline._open_collision_safe_output(parent / name, dir_fd=dir_fd)
            identity: tuple[int, int] | None = None
            try:
                with handle:
                    info = os.fstat(handle.fileno())
                    identity = info.st_dev, info.st_ino
                    write(handle)
                check()
            except BaseException:
                self._discard_file(created, identity, dir_fd, check)
                raise
            return created

    def publish_bundle(
        self, stem: str, fill: Callable[[PinnedBundle], object], *, directory: Path | None = None,
    ) -> Path:
        """Create the bundle directory ``stem`` or a free variant and fill it with ``fill``."""
        with self._entered(directory) as (parent, dir_fd, check):
            if dir_fd is None:
                path, bundle_fd = _pipeline._collision_safe_bundle_dir(parent / stem), None
            else:
                path, bundle_fd = _pipeline._open_bundle_dir_at(parent / stem, dir_fd)
            bundle = PinnedBundle(path, bundle_fd, check)
            try:
                bundle.open()
                fill(bundle)
                bundle.check()
            except BaseException:
                bundle.discard(dir_fd)
                raise
            finally:
                bundle.close()
            return path

    def refuse_source_at(self, filename: str = ".dead-letter-report.json") -> os.stat_result | None:
        """Refuse a report name that the source itself has; return what is there now.

        A source that is a file can be in the output directory, and a link with
        another name can lead to it, so its path alone does not tell.
        """
        try:
            info = (
                os.lstat(self.root / filename) if self._root_fd is None
                else os.stat(filename, dir_fd=self._root_fd, follow_symlinks=False)
            )
        except FileNotFoundError:
            return None
        if info.st_ino != 0 and (info.st_dev, info.st_ino) == self._store_identity:
            raise StoreOutputError(f"The report would replace the {self.label}")
        return info

    def require_replaceable(self, filename: str = ".dead-letter-report.json") -> None:
        """Refuse to replace anything but a regular file, or the source."""
        info = self.refuse_source_at(filename)
        if info is not None and (not stat.S_ISREG(info.st_mode) or (self.root / filename).is_junction()):
            raise StoreOutputError("The report path is not a regular file")

    def _replace_file(self, filename: str, write: Callable[[TextIO], object], *, mode: int) -> Path:
        """Atomically publish a file in the pinned directory; any refusal is an OSError."""
        if Path(filename).name != filename:
            raise ValueError("report filename must be a basename")
        try:
            self.pin()
            self.require_replaceable(filename)
            temporary = self.root / f".{filename}.{uuid.uuid4().hex}.tmp"
            by_fd = self._root_fd is not None
            self._check_root()
            fd = os.open(temporary.name if by_fd else temporary, _pipeline._CREATE_FLAGS, mode, dir_fd=self._root_fd)
            info = os.fstat(fd)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    write(handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                self._check_root()
                self.require_replaceable(filename)
                if by_fd:
                    os.replace(temporary.name, filename, src_dir_fd=self._root_fd, dst_dir_fd=self._root_fd)
                else:
                    os.replace(temporary, self.root / filename)
                self._check_root()
            except BaseException:
                self._discard_file(temporary, (info.st_dev, info.st_ino), self._root_fd, self._check_root)
                raise
        except AppleMailMboxError as exc:
            raise StoreOutputError(str(exc)) from exc
        return self.root / filename

    def write_report(self, report: dict[str, Any], *, filename: str = ".dead-letter-report.json") -> Path:
        """Atomically write a report into the pinned directory; any refusal is an OSError."""

        def write(handle: TextIO) -> None:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

        return self._replace_file(filename, write, mode=0o666)

    def publish_stream_report(
        self, write: Callable[[TextIO], object], *, filename: str = ".dead-letter-report.json",
        collision_safe: bool = False,
    ) -> Path:
        """``write_report`` for a body written by ``write``; any refusal is an OSError.

        With ``collision_safe`` an existing report is kept, and the new one gets
        the first free ``-N`` name.
        """
        if not collision_safe:
            return self._replace_file(filename, write, mode=0o600)
        try:
            reserved = self.publish_note(filename, lambda _handle: None)
            identity = _file_identity(reserved, self._root_fd)
            try:
                return self._replace_file(reserved.name, write, mode=0o600)
            except BaseException:
                # Not the finished report: that is another file.
                self._discard_file(reserved, identity, self._root_fd, self._check_root)
                raise
        except AppleMailMboxError as exc:
            raise StoreOutputError(str(exc)) from exc


def _file_identity(path: Path, dir_fd: int | None) -> tuple[int, int]:
    info = os.lstat(path) if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    return info.st_dev, info.st_ino


class PinnedBundle:
    """One new bundle directory that ``StoreOutput.publish_bundle`` is filling.

    Files are created through descriptors where available. Elsewhere every
    directory on the way is checked again before each file is created.
    """

    def __init__(self, path: Path, fd: int | None, check_parent: Callable[[], None]) -> None:
        self.path = path
        self._fd = fd
        self._check_parent = check_parent
        self._attachments_fd: int | None = None
        # The bundle directory and, once created, its attachments directory.
        self._identities: dict[Path, tuple[int, int]] = {}

    def open(self) -> None:
        self._identities[self.path] = self._identity(self.path, self._fd)

    def close(self) -> None:
        for fd in (self._attachments_fd, self._fd):
            if fd is not None:
                os.close(fd)

    @staticmethod
    def _identity(path: Path, fd: int | None) -> tuple[int, int]:
        info = os.lstat(path) if fd is None else os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or path.is_junction():
            raise StoreOutputError(_OUTPUT_REPLACED)
        return info.st_dev, info.st_ino

    def check(self) -> None:
        """Confirm that every path still leads to the directory created here."""
        self._check_parent()
        for path, identity in self._identities.items():
            if self._identity(path, None) != identity:
                raise StoreOutputError(_OUTPUT_REPLACED)

    def discard(self, parent_fd: int | None) -> None:
        """Remove the partial bundle, unless its name now belongs to something else."""
        if self._fd is not None and parent_fd is not None:
            _pipeline._remove_bundle_dir_at(self.path, self._fd, parent_fd)
            return
        with suppress(OSError, ValueError, RuntimeError):
            if self._identities:
                self.check()
                shutil.rmtree(self.path, ignore_errors=True)

    def _create(self, directory: Path, fd: int | None, name: str) -> tuple[BinaryIO, str]:
        if fd is not None:
            descriptor, created = _pipeline._create_at(name, fd)
        else:
            self.check()
            target = _pipeline._collision_safe_target(directory / name)
            descriptor, created = os.open(target, _pipeline._CREATE_FLAGS, 0o666), target.name
        return os.fdopen(descriptor, "wb"), created

    def write(self, name: str, data: bytes) -> None:
        with self._create(self.path, self._fd, name)[0] as handle:
            handle.write(data)

    def copy(self, source: Path, name: str) -> None:
        with source.open("rb") as stream, self._create(self.path, self._fd, name)[0] as handle:
            shutil.copyfileobj(stream, handle, length=64 * 1024)

    def _attachments(self) -> Path:
        path = self.path / "attachments"
        if path not in self._identities:
            if self._fd is None:
                self.check()
                path.mkdir()
            else:
                os.mkdir(path.name, dir_fd=self._fd)
                self._attachments_fd = _pipeline._open_dir_at(path.name, self._fd)
            self._identities[path] = self._identity(path, self._attachments_fd)
        return path

    def write_attachments(self, parts: list[AttachmentPart]) -> list[str]:
        """Write ``parts`` and return their paths relative to the bundle."""
        names = []
        for part in parts:
            name = part.filename if _pipeline._is_plain_child_name(part.filename) else "attachment"
            handle, created = self._create(self._attachments(), self._attachments_fd, name)
            with handle:
                handle.write(part.payload)
            names.append(f"attachments/{created}")
        return names

    def copy_attachment(self, source: Path) -> None:
        with source.open("rb") as stream:
            handle, _created = self._create(self._attachments(), self._attachments_fd, source.name)
            with handle:
                shutil.copyfileobj(stream, handle, length=64 * 1024)


def package_output(
    package_root: str | Path, output: str | Path, *, expected_identity: tuple[int, int] | None = None,
) -> StoreOutput:
    """The pinned output directory of one export-package import."""
    return StoreOutput(
        package_root, output, label=_PACKAGE_LABEL, expected_store_identity=expected_identity,
    )


def convert_mail_store(target: StoreOutput, *, options: ConvertOptions | None = None) -> list[ConvertResult]:
    """Convert a store's ``.eml`` and ``.emlx`` files into ``target``; never delete one.

    The store is listed once. An existing output subdirectory that is a link or
    leads into the store raises ``AppleMailMboxError`` before anything is
    written, also in a dry run, and ``StoreOutputError`` means that the output
    directory is unusable. A subdirectory that changes later fails its files.
    A store that is not the admitted directory raises ``SourceReplacedError``.
    """
    from dead_letter.core._pipeline import (
        _SOURCE_FILE_SUFFIXES, _Admission, _admitted_file_failure, _convert, _snapshot_eml_files,
    )
    from dead_letter.core.types import ConvertOptions

    opts = replace(options or ConvertOptions(), delete_eml=False)
    store = target.store
    target.check_source()
    files = _snapshot_eml_files(store, suffixes=_SOURCE_FILE_SUFFIXES)
    target.check_source()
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
    expected_identity: tuple[int, int] | None = None,
) -> list[ConvertResult]:
    """``convert_dir`` for a ``*.mbox`` directory classified as holding no ``.emlx`` file.

    Reads, and with ``delete_eml`` deletes, ``.eml`` files only, so a message
    store that appears after the classification is left alone. With
    ``expected_identity``, the classification's ``root_identity``, ``directory``
    must be the resolved path and still name that directory; it is never resolved
    again. A directory replaced before the listing ends raises ``OSError``.
    """
    from dead_letter.core._pipeline import (
        _EML_ONLY_SUFFIXES, _iter_admitted_files, _restrict_source_suffixes, _snapshot_eml_files,
    )
    from dead_letter.core.types import ConvertOptions

    if expected_identity is None:
        source_dir = resolve_path(Path(directory).expanduser())
        if not source_dir.is_dir():
            raise ValueError(f"Expected a directory: {source_dir}")
    else:
        source_dir = Path(directory)
    identity = _directory_identity(source_dir, expected_identity)
    output_root = Path(output).expanduser() if output is not None else None
    with _restrict_source_suffixes(_EML_ONLY_SUFFIXES):
        files = _snapshot_eml_files(source_dir, suffixes=_EML_ONLY_SUFFIXES)
        _directory_identity(source_dir, identity)
        return list(_iter_admitted_files(source_dir, files, output_root, replace(options or ConvertOptions())))
