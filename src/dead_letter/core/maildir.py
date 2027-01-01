"""Maildir and Maildir++ conversion through the existing EML pipeline.

The standard library's ``mailbox.Maildir`` is not used: it creates missing
directories, follows symlinks and blocks on special files. Folder names, file
names and messages are untrusted, and the mailbox is only ever read.
"""

from __future__ import annotations

import bz2
import errno
import os
import re
import stat
from collections.abc import Collection, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, NamedTuple, TextIO

from dead_letter.core._mime_source import _SOURCE_OPEN_FLAGS, _SYMLINK_NOFOLLOW_ERRNOS
from dead_letter.core._paths import resolve_path
from dead_letter.core._pipeline import (
    _MAX_OUTPUT_SLUG_LENGTH,
    _admitted_file_failure,
    _build_rendered_markdown,
    _convert_error_metadata,
    _device_safe_name,
    _is_plain_child_name,
    _open_collision_safe_output,
    _parse_options,
)
from dead_letter.core.attachments import _sanitize_attachment_filename
from dead_letter.core.mime import CandidateChangedError, NotRegularFileError, _open_regular_file, parse_eml_bytes
from dead_letter.core.render import serialize_markdown
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.types import ConvertOptions, ConvertResult

COMPRESSED_MESSAGE_CODE = "maildir_compressed_message"
COMPRESSED_MESSAGE_ERROR = (
    "Compressed Maildir messages (gzip/bzip2/zstd/xz/lz4) are not supported; decompress first"
)

# "tmp" holds deliveries in progress; the other two are read as messages.
# A client moves a message from "new" to "cur", so reading them in this order
# lists a message that moves meanwhile at least once.
_MESSAGE_SUBDIRS = ("new", "cur")
_RESERVED_SUBDIRS = frozenset({*_MESSAGE_SUBDIRS, "tmp"})
# The standard ":2," and what Windows, NTFS and sync tools write for the colon.
_INFO_MARKER_RE = re.compile(r"[:;!]2,")
_FLAG_NAMES = {"D": "draft", "F": "flagged", "P": "passed", "R": "replied", "S": "seen", "T": "trashed"}
# What Dovecot and Courier keep in a mailbox, in case a copy or sync put it among the messages.
_SERVER_FILES = frozenset({
    "dovecot-uidlist", "dovecot-keywords", "dovecot-uidvalidity", "dovecot.index", "dovecot.list.index",
    "dovecot.mailbox.log", "maildirsize", "subscriptions",
    "courierimapuiddb", "courierimapacl", "courierpop3dsizelist",
})
# Whole names only: a message may have a unique name that merely starts like one of these.
_SERVER_FILE_RE = re.compile(
    r"dovecot-uidvalidity\.[0-9a-fA-F]+"
    r"|dovecot\.index(?:\.(?:log(?:\.[0-9]+)?|cache|pvt|backup|thread|tmp))+"
    r"|dovecot\.list\.index\.(?:log(?:\.[0-9]+)?|backup|tmp)"
    r"|dovecot\.mailbox\.log\.[0-9]+"
)
# gzip, zstd, xz, LZ4 and legacy LZ4 frames. None can start a header line.
_COMPRESSED_MAGIC = (
    b"\x1f\x8b", b"\x28\xb5\x2f\xfd", b"\xfd7zXZ\x00", b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18",
)
# A skippable frame, which may come before the first zstd or LZ4 frame.
_SKIPPABLE_FRAME_RE = re.compile(rb"[\x50-\x5f]\x2a\x4d\x18")
# With the start of the first block, or of the end of an empty stream: "BZh" can start a header name.
_BZIP2_RE = re.compile(rb"BZh[1-9](?:1AY&SY|\x17rE8P\x90)")
# "BZh91AY&SY" is itself a valid header name, so a complete ASCII header line can be mail.
_HEADER_LINE_RE = re.compile(rb"[!-9;-~]+[ \t]*:[\t -~]*\r?\n")
# How much of a message is decompressed to tell a bzip2 stream from such a header line.
_BZIP2_SAMPLE_SIZE = 65536
# A name that is not valid UTF-8 is listed with lone surrogates, which no output name may hold.
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_VANISHED_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR}) | _SYMLINK_NOFOLLOW_ERRNOS
# Whether every step can go through an open directory (POSIX).
_USE_DIR_FD = (
    {os.open, os.mkdir, os.rename, os.stat, os.unlink} <= os.supports_dir_fd
    and os.scandir in os.supports_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)
_DIR_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)

type _Identity = tuple[int, int]


class OutputChangedError(OSError):
    """The output directory is no longer the one that was approved, or is inside the Maildir."""


class MaildirName(NamedTuple):
    """The parts of a Maildir file name: its unique name, standard flags and keyword letters."""

    unique_name: str
    flags: tuple[str, ...]
    keywords: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Folder:
    path: Path
    rel_parts: tuple[str, ...]
    display: str
    output_parts: tuple[str, ...]
    # The directories from the top of the Maildir down to this folder, then "new" and "cur".
    chain: tuple[_Identity, ...]
    subdirs: dict[str, _Identity]


@dataclass(frozen=True, slots=True)
class _Message:
    """One message as it was listed: its path and identity, never its content."""

    listed: Path
    identity: _Identity
    folder: _Folder
    subdir: str
    name: MaildirName
    inspection_error: str | None = None


def _identity(info: os.stat_result) -> _Identity:
    return info.st_dev, info.st_ino


def _is_same(found: _Identity, expected: _Identity) -> bool:
    """Whether ``found`` can be ``expected``; without inode numbers only the device tells."""
    return found == expected


def _lstat(path: Path, dir_fd: int | None) -> os.stat_result:
    """``path`` itself; with ``dir_fd``, its name in that open directory."""
    return path.lstat() if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)


def _inspect_dir(path: Path, dir_fd: int | None = None) -> _Identity | None:
    """The identity of a real directory; None for nothing, a link, a Windows junction or another type.

    Any other error is raised: it does not tell what ``path`` is.
    """
    try:
        info = _lstat(path, dir_fd)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return _identity(info) if stat.S_ISDIR(info.st_mode) and not path.is_junction() else None


def _inspect_dir_or_skip(path: Path, dir_fd: int | None = None) -> _Identity | None:
    """``_inspect_dir``, with None also for a directory that cannot be inspected."""
    try:
        return _inspect_dir(path, dir_fd)
    except (OSError, ValueError):
        return None


def detect_maildir(path: str | Path) -> bool:
    """``is_maildir``, but raises OSError when an unexpected error leaves the answer open."""
    directory = resolve_path(Path(path).expanduser())
    return all(
        _inspect_dir(needed) is not None for needed in (directory, *(directory / name for name in _MESSAGE_SUBDIRS))
    )


def is_maildir(path: str | Path) -> bool:
    """Whether ``path`` is a directory with real ``cur`` and ``new`` subdirectories; never raises for a bad path."""
    try:
        return detect_maildir(path)
    except (OSError, ValueError, RuntimeError):
        return False


def parse_maildir_filename(filename: str) -> MaildirName:
    """Split a Maildir file name at its first ``2,`` info marker.

    Without a marker, or with nothing before it, the whole name is the unique
    name and there are no flags. Only the letters up to the next comma count,
    so an extension such as ``,W=100`` never adds a flag or keyword.
    """
    marker = _INFO_MARKER_RE.search(filename)
    if marker is None or marker.start() == 0:
        return MaildirName(filename, (), ())
    info = set(filename[marker.end():].split(",", 1)[0])
    return MaildirName(
        filename[:marker.start()],
        tuple(name for letter, name in _FLAG_NAMES.items() if letter in info),
        tuple(sorted(letter for letter in info if "a" <= letter <= "z")),
    )


def _folder_segments(rel_parts: tuple[str, ...]) -> list[str]:
    """Folder name levels: a Maildir++ ``.Work.Projects`` is ``Work`` and ``Projects``."""
    segments: list[str] = []
    for part in rel_parts:
        segments.extend(part[1:].split(".") if part.startswith(".") else [part])
    return [segment for segment in segments if segment]


def _output_parts(rel_parts: tuple[str, ...], segments: list[str]) -> tuple[str, ...]:
    """Directory names for the output of a folder, each safe as one component on POSIX and Windows."""
    if not rel_parts:
        return ()
    names = (_sanitize_attachment_filename(_SURROGATE_RE.sub("_", segment), fallback="") for segment in segments)
    return tuple(name for name in names if _is_plain_child_name(name)) or ("folder",)


def _make_folder(
    path: Path, rel_parts: tuple[str, ...], chain: tuple[_Identity, ...], subdirs: dict[str, _Identity],
) -> _Folder:
    segments = _folder_segments(rel_parts)
    return _Folder(
        path, rel_parts, "/".join(segments or rel_parts), _output_parts(rel_parts, segments), chain, subdirs,
    )


@contextmanager
def _open_source_dir(
    source_dir: Path, parts: tuple[str, ...], identities: tuple[_Identity, ...],
) -> Iterator[int | None]:
    """Yield the directory ``parts`` below ``source_dir``, opened one level at a time without following links.

    ``identities`` holds what ``source_dir`` and each level were when they were
    listed; CandidateChangedError is raised for another directory. Yields None
    where the platform has no ``dir_fd``; every level was then checked by path.
    """
    def check(found: _Identity | None, expected: _Identity) -> None:
        if found is None or not _is_same(found, expected):
            raise CandidateChangedError(f"A Maildir directory was replaced: {source_dir.joinpath(*parts)}")

    steps = tuple(zip(parts, identities[1:], strict=True))
    if not _USE_DIR_FD:
        current = source_dir
        check(_inspect_dir(current), identities[0])
        for part, identity in steps:
            current /= part
            check(_inspect_dir(current), identity)
        if resolve_path(current) != current:
            check(None, identities[-1])
        yield None
        return
    fd = os.open(source_dir, _DIR_FLAGS)
    try:
        check(_identity(os.fstat(fd)), identities[0])
        for part, identity in steps:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            check(_identity(os.fstat(fd)), identity)
        yield fd
    finally:
        os.close(fd)


def _entry_names(directory: Path, dir_fd: int | None = None) -> list[str]:
    """Names in ``directory``; an unreadable one has none, and a failed listing keeps what it gave."""
    names: list[str] = []
    try:
        with os.scandir(directory if dir_fd is None else dir_fd) as entries:
            for entry in entries:
                names.append(entry.name)
    except OSError:
        pass
    return names


def _is_reserved(
    name: str, identity: _Identity, reserved: dict[str, _Identity], uncertain_reserved: Collection[str] = (),
) -> bool:
    """Whether a directory entry is ``cur``, ``new`` or ``tmp``, also spelled ``TMP`` where case is ignored.

    ``reserved`` holds the ones that exist beside it. On a case-sensitive
    volume ``TMP`` is another directory and can be a folder, but not while
    ``tmp`` is in ``uncertain_reserved``: it could not be inspected, so nothing
    tells them apart.
    """
    if name in _RESERVED_SUBDIRS or name.casefold() in uncertain_reserved:
        return True
    if identity[1]:
        return identity in reserved.values()
    return name.casefold() in reserved


def _find_folders(source_dir: Path) -> list[_Folder]:
    """Every Maildir folder at or below ``source_dir``, in order, without following links."""
    root = _inspect_dir(source_dir)
    if root is None:
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(source_dir))
    folders: list[_Folder] = []
    pending: list[tuple[Path, tuple[str, ...], tuple[_Identity, ...]]] = [(source_dir, (), (root,))]
    while pending:
        directory, rel_parts, chain = pending.pop()
        # By path: this also ends the search where a path gets too long to be opened.
        if rel_parts and _inspect_dir_or_skip(directory) is None:
            continue
        try:
            with _open_source_dir(source_dir, rel_parts, chain) as dir_fd:
                reserved: dict[str, _Identity] = {}
                uncertain_reserved: set[str] = set()
                for name in sorted(_RESERVED_SUBDIRS):
                    try:
                        found = _inspect_dir(directory / name, dir_fd)
                    except (OSError, ValueError):
                        uncertain_reserved.add(name)
                    else:
                        if found is not None:
                            reserved[name] = found
                children = [
                    (directory / name, (*rel_parts, name), (*chain, identity))
                    for name in _entry_names(directory, dir_fd)
                    if (identity := _inspect_dir_or_skip(directory / name, dir_fd)) is not None
                    and not _is_reserved(name, identity, reserved, uncertain_reserved)
                ]
        except OSError:
            if rel_parts:
                continue
            raise
        subdirs = {name: reserved[name] for name in _MESSAGE_SUBDIRS if name in reserved}
        # Never "tmp" under another name, for example through a bind mount.
        unfinished = reserved.get("tmp", (0, 0))
        if len(subdirs) == len(_MESSAGE_SUBDIRS) and not (unfinished[1] and unfinished in subdirs.values()):
            folders.append(_make_folder(directory, rel_parts, chain, subdirs))
        elif not rel_parts:
            raise OSError(f"The Maildir changed while it was listed: {source_dir}")
        pending.extend(children)
    return sorted(folders, key=lambda folder: folder.rel_parts)


def _is_server_file(filename: str) -> bool:
    return filename in _SERVER_FILES or _SERVER_FILE_RE.fullmatch(filename) is not None


def _list_folder(source_dir: Path, folder: _Folder) -> list[_Message]:
    """The messages of one folder, one per unique name, and every entry that cannot be inspected, in order."""
    # A message caught between "new" and "cur", or renamed twice by a crashed
    # client, is listed twice: prefer "cur", then the greatest file name.
    messages: dict[str, _Message] = {}
    # Kept apart: nothing tells whether one of these is a copy of a message.
    inspection_failures: list[_Message] = []
    for subdir in _MESSAGE_SUBDIRS:
        try:
            with _open_source_dir(
                source_dir, (*folder.rel_parts, subdir), (*folder.chain, folder.subdirs[subdir]),
            ) as dir_fd:
                found, failures = _list_subdir(folder, subdir, dir_fd)
        except OSError:
            continue
        # "cur" is listed last, so it replaces an entry kept from "new".
        messages.update(found)
        inspection_failures.extend(failures)
    return sorted(
        [*messages.values(), *inspection_failures],
        key=lambda message: (
            message.name.unique_name, message.inspection_error is not None, message.subdir, message.listed.name,
        ),
    )


def _list_subdir(folder: _Folder, subdir: str, dir_fd: int | None) -> tuple[dict[str, _Message], list[_Message]]:
    """The messages of ``cur`` or ``new`` by unique name, and its entries that cannot be inspected."""
    messages: dict[str, _Message] = {}
    inspection_failures: list[_Message] = []
    directory = folder.path / subdir
    for filename in _entry_names(directory, dir_fd):
        if filename.startswith(".") or _is_server_file(filename):
            continue
        listed = directory / filename
        name = parse_maildir_filename(filename)
        try:
            # Not DirEntry.stat(), which reports st_ino 0 on Windows.
            info = _lstat(listed, dir_fd)
        except (FileNotFoundError, NotADirectoryError):
            continue  # Moved or removed meanwhile.
        except (OSError, ValueError) as exc:
            # Perhaps a message: it must fail in the results, not disappear from them.
            inspection_failures.append(_Message(listed, (0, 0), folder, subdir, name, str(exc)))
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        previous = messages.get(name.unique_name)
        if previous is None or previous.listed.name < filename:
            messages[name.unique_name] = _Message(listed, _identity(info), folder, subdir, name)
    return messages, inspection_failures


def is_inside_maildir(path: Path, source_dir: Path) -> bool:
    """Whether ``path`` is ``source_dir`` or below it, also through another spelling or a link."""
    resolved = resolve_path(path)
    if resolved.is_relative_to(source_dir):
        return True
    try:
        root = os.stat(source_dir)
    except OSError:
        return False
    if not root.st_ino:
        # Nothing tells a letter-case alias from another directory: refuse both.
        folded = [part.casefold() for part in source_dir.parts]
        return [part.casefold() for part in resolved.parts[:len(folded)]] == folded
    for ancestor in (resolved, *resolved.parents):
        try:
            if os.path.samestat(os.stat(ancestor), root):
                return True
        except OSError:
            continue
    return False


def default_output_root(source_dir: Path) -> Path:
    """The directory beside the Maildir that receives the notes when none is given."""
    return resolve_path(source_dir.parent / f"{source_dir.name}.markdown")


class PinnedOutput:
    """An output directory outside a Maildir that must stay the one it was when it was pinned.

    ``path`` is resolved. Every use checks the directory again and goes through
    a handle opened then, so replacing it, or a directory below it, with a link
    cannot redirect a file. No handle is kept between uses.
    """

    def __init__(self, path: Path, source_dir: Path) -> None:
        self.path = path
        self._source_dir = source_dir
        self._source_identity = _identity(os.stat(source_dir))
        self._pinned: tuple[_Identity, Path] | None = None

    def pin(self, *, create: bool) -> None:
        """Remember the directory, if that was not done yet; without ``create``, one that is missing can wait.

        Any other error is raised, also without ``create``: a directory that
        exists must be pinned now, or a replacement would be accepted later.
        """
        if self._pinned is not None:
            return
        self._refuse_inside(self.path)
        if create:
            self.path.mkdir(parents=True, exist_ok=True)
        try:
            info = _lstat(self.path, None)
        except FileNotFoundError:
            if create:
                raise
            return
        if not stat.S_ISDIR(info.st_mode) or self.path.is_junction():
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(self.path))
        self._refuse_inside(self.path)
        self._pinned = _identity(info), resolve_path(self.path)

    def require_source(self, source_dir: Path) -> None:
        """Raise ValueError unless this output was checked against ``source_dir``."""
        if self._source_dir != source_dir:
            raise ValueError(f"The output was pinned for another Maildir: {self._source_dir}")

    def _refuse_inside(self, path: Path) -> None:
        if is_inside_maildir(path, self._source_dir):
            raise OutputChangedError(f"Maildir output must be outside the source Maildir: {path}")

    def _check_identity(self, found: _Identity | None) -> None:
        if self._pinned is None or found is None or not _is_same(found, self._pinned[0]):
            raise OutputChangedError("the output directory was replaced during the conversion")

    def verify(self) -> None:
        """Raise OutputChangedError unless the path still names the pinned directory outside the Maildir."""
        self._check_identity(_inspect_dir(self.path))
        if self._pinned is None or resolve_path(self.path) != self._pinned[1]:
            self._check_identity(None)
        self._refuse_inside(self.path)

    @contextmanager
    def _open(self, parts: tuple[str, ...]) -> Iterator[tuple[int | None, tuple[_Identity, ...]]]:
        """Yield the directory ``parts`` below this one, created as needed, without following links.

        Yields None where the platform has no ``dir_fd``; every level was then
        checked by path, and what each one was comes with it.
        """
        self.verify()
        if not _USE_DIR_FD:
            current = self.path
            chain: list[_Identity] = []
            for part in parts:
                current /= part
                try:
                    current.mkdir()
                except FileExistsError:
                    pass
                found = _inspect_dir(current)
                if found is None:
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(current))
                self._refuse_inside(current)
                chain.append(found)
            self.verify()
            yield None, tuple(chain)
            return
        fd = os.open(self.path, _DIR_FLAGS)
        try:
            self._check_identity(_identity(os.fstat(fd)))
            for part in parts:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                if self._source_identity[1] and _identity(os.fstat(fd)) == self._source_identity:
                    raise OutputChangedError(f"Maildir output must be outside the source Maildir: {self.path}")
            yield fd, ()
        finally:
            os.close(fd)

    @contextmanager
    def create(
        self, name: str, parts: tuple[str, ...] = (), *, reserved: Collection[str] = (),
    ) -> Iterator[tuple[TextIO, Path, int | None]]:
        """Yield a new file ``name``, or a free variant, in the directory ``parts``, with its ``dir_fd`` if any.

        The file is removed again when the block fails, but only while its name
        still belongs to it.
        """
        with self._open(parts) as (dir_fd, chain):
            handle, created = _open_collision_safe_output(
                self.path.joinpath(*parts, name), dir_fd=dir_fd, reserved=reserved,
            )
            created_id: _Identity | None = None
            try:
                with handle:
                    created_id = _identity(os.fstat(handle.fileno()))
                    yield handle, created, dir_fd
            except BaseException:
                if created_id is not None:
                    self._remove_created(created, created_id, dir_fd, parts, chain)
                raise

    def _remove_created(
        self, created: Path, created_id: _Identity, dir_fd: int | None,
        parts: tuple[str, ...], chain: tuple[_Identity, ...],
    ) -> None:
        """Remove a partial file, unless ``created`` may now name another one."""
        try:
            if dir_fd is None:
                self.verify()
                current = self.path
                for part, identity in zip(parts, chain, strict=True):
                    current /= part
                    found = _inspect_dir(current)
                    if found is None or not _is_same(found, identity):
                        return
            info = _lstat(created, dir_fd)
            if not stat.S_ISREG(info.st_mode) or not _is_same(_identity(info), created_id):
                return
            if dir_fd is None:
                created.unlink()
            else:
                os.unlink(created.name, dir_fd=dir_fd)
        except OSError:
            pass


def convert_maildir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
) -> list[ConvertResult]:
    """Convert every message of a Maildir or Maildir++ tree; see ``iter_convert_maildir``."""
    return _convert_maildir(directory, output=output, options=options)


def _convert_maildir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    pinned_output: PinnedOutput | None = None,
) -> list[ConvertResult]:
    """``convert_maildir``, into ``pinned_output`` if it is given."""
    return list(_iter_convert_maildir(directory, output=output, options=options, pinned_output=pinned_output))


def iter_convert_maildir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[ConvertResult]:
    """Convert the messages of a Maildir tree one at a time, as they are consumed.

    The arguments are checked and the messages listed before this returns. The
    notes go to ``output``, by default ``<directory>.markdown`` beside the
    Maildir, and never inside it. The mailbox is always preserved:
    ``delete_eml`` raises ValueError. A message that was replaced since the
    listing, or that is stored compressed, is a per-file failure.
    """
    return _iter_convert_maildir(directory, output=output, options=options)


def _iter_convert_maildir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    pinned_output: PinnedOutput | None = None,
) -> Iterator[ConvertResult]:
    """``iter_convert_maildir``, into ``pinned_output`` if it is given; ``output`` is then not used.

    A pinned directory is never resolved or pinned again. Every note checks it,
    so the messages fail one by one if it was replaced.
    """
    source_dir = resolve_path(Path(directory).expanduser())
    if not source_dir.exists():
        raise FileNotFoundError(str(source_dir))
    if not source_dir.is_dir():
        raise ValueError(f"Expected a Maildir directory: {source_dir}")
    if not detect_maildir(source_dir):
        raise ValueError(f"Expected a Maildir directory containing cur/ and new/: {source_dir}")
    # A copy: the caller may change its options while it consumes the results.
    opts = replace(options or ConvertOptions())
    if opts.delete_eml:
        raise ValueError("--delete-eml is not supported for Maildir; the mailbox is always preserved")
    if pinned_output is None:
        output_root = default_output_root(source_dir) if output is None else resolve_path(Path(output).expanduser())
        if output_root.exists() and not output_root.is_dir():
            raise ValueError(f"Maildir output must be a directory: {output_root}")
        if is_inside_maildir(output_root, source_dir):
            raise ValueError("Maildir output must be a directory outside the source Maildir")
        pinned_output = PinnedOutput(output_root, source_dir)
        pinned_output.pin(create=False)
    else:
        pinned_output.require_source(source_dir)
    messages = [message for folder in _find_folders(source_dir) for message in _list_folder(source_dir, folder)]
    return _iter_messages(source_dir, messages, pinned_output, opts)


def _planned_dirs(messages: list[_Message]) -> dict[tuple[str, ...], set[str]]:
    """The case-folded directory names that the notes need below each case-folded output directory."""
    planned: dict[tuple[str, ...], set[str]] = {}
    for folder_parts in {message.folder.output_parts for message in messages}:
        parts = tuple(part.casefold() for part in folder_parts)
        for depth, part in enumerate(parts):
            planned.setdefault(parts[:depth], set()).add(part)
    return planned


def _iter_messages(
    source_dir: Path, messages: list[_Message], output: PinnedOutput, options: ConvertOptions,
) -> Generator[ConvertResult, None, None]:
    planned = _planned_dirs(messages)
    for message in messages:
        try:
            result = _convert_message(source_dir, message, output, planned, options)
        except Exception as exc:
            # One message never ends the run, as in an MBOX import.
            result = _failure(source_dir, message, options, exc)
        yield result


def _failure(source_dir: Path, message: _Message, options: ConvertOptions, exc: Exception) -> ConvertResult:
    error: str | None
    if isinstance(exc, (CandidateChangedError, NotRegularFileError)):
        error = None
    elif isinstance(exc, (OSError, ValueError, RuntimeError)):
        error = str(exc)
    else:
        error = f"Message conversion failed ({type(exc).__name__})"
    failure = _admitted_file_failure(source_dir, message.listed, options, error=error)
    code, fallback_available, repair_available = _convert_error_metadata(exc)
    failure.error_code = code
    failure.plain_text_fallback_available = fallback_available
    failure.html_repair_available = repair_available
    return failure


@contextmanager
def _open_message(listed: Path, dir_fd: int | None) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """``_open_regular_file`` without following a link, in the open directory ``dir_fd`` if there is one."""
    if dir_fd is None:
        with _open_regular_file(listed, nofollow=True) as opened:
            yield opened
        return
    descriptor = os.open(listed.name, _SOURCE_OPEN_FLAGS | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError(f"Expected a regular file: {listed}")
        os.set_blocking(descriptor, True)
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with handle:
        yield handle, info


def _read_message(source_dir: Path, message: _Message) -> bytes:
    """Read the admitted file once; raises CandidateChangedError, before any read, if it is another one."""
    folder, subdir = message.folder, message.subdir
    try:
        with (
            _open_source_dir(
                source_dir, (*folder.rel_parts, subdir), (*folder.chain, folder.subdirs[subdir]),
            ) as dir_fd,
            _open_message(message.listed, dir_fd) as (handle, opened),
        ):
            if not _is_same(_identity(opened), message.identity) or (
                dir_fd is None and resolve_path(message.listed) != message.listed
            ):
                raise CandidateChangedError(f"Cannot verify the admitted source file: {message.listed}")
            return handle.read()
    except OSError as exc:
        if exc.errno in _VANISHED_ERRNOS:
            raise CandidateChangedError(f"Cannot verify the admitted source file: {message.listed}") from exc
        raise


def _is_compressed(raw: bytes) -> bool:
    """Whether the stored message is compressed, as Dovecot's zlib plugin does without renaming it."""
    if raw.startswith(_COMPRESSED_MAGIC) or _SKIPPABLE_FRAME_RE.match(raw):
        return True
    if _BZIP2_RE.match(raw) is None:
        return False
    if _HEADER_LINE_RE.match(raw) is None:
        return True
    # The checksum after "BZh91AY&SY" can read as the rest of a header line, so only a stream that decodes counts.
    decompressor = bz2.BZ2Decompressor()
    try:
        sample = decompressor.decompress(raw[:_BZIP2_SAMPLE_SIZE], max_length=1)
    except OSError:
        return False
    # One block can be larger than the sample and give nothing yet.
    return bool(sample or decompressor.eof) or (len(raw) > _BZIP2_SAMPLE_SIZE and not raw[:4096].isascii())


def _convert_message(
    source_dir: Path,
    message: _Message,
    output: PinnedOutput,
    planned: dict[tuple[str, ...], set[str]],
    options: ConvertOptions,
) -> ConvertResult:
    if message.inspection_error is not None:
        return _admitted_file_failure(source_dir, message.listed, options, error=message.inspection_error)
    raw = _read_message(source_dir, message)
    if _is_compressed(raw):
        failure = _admitted_file_failure(source_dir, message.listed, options, error=COMPRESSED_MESSAGE_ERROR)
        failure.error_code = COMPRESSED_MESSAGE_CODE
        return failure
    # Always RFC 5322, whatever suffix the file name ends in.
    parsed = parse_eml_bytes(
        raw, source=message.listed, _source_resolved=True,
        **_parse_options(options, include_attachment_payloads=False),
    )
    del raw
    parsed.source_metadata = {
        "source_maildir": {
            "folder": message.folder.display,
            "subdir": message.subdir,
            "flags": list(message.name.flags),
            "keywords": list(message.name.keywords),
        },
    }
    result, _parsed, rendered, _diagnostics = _build_rendered_markdown(
        message.listed, options, include_attachment_payloads=False, parsed=parsed,
        _source_display_name=message.name.unique_name,
    )
    markdown = serialize_markdown(rendered)
    markdown.encode("utf-8")  # Fails before a file is created, and also in a dry run.
    result.source = message.listed

    parts = message.folder.output_parts
    target_dir = output.path.joinpath(*parts)
    if is_inside_maildir(target_dir, source_dir):
        # With an output above the Maildir, a folder name can lead back into it.
        raise ValueError(f"Maildir output must be outside the source Maildir: {target_dir}")
    if not options.dry_run:
        output.pin(create=True)
        reserved = planned.get(tuple(part.casefold() for part in parts), set())
        result.output = _write_note(output, parts, result.subject, markdown, reserved)
    return result


def _write_note(
    output: PinnedOutput, parts: tuple[str, ...], subject: str, markdown: str, reserved: Collection[str],
) -> Path:
    # Never named after the source file: a Maildir name can hold ":" and other
    # characters that Windows rejects. A name in ``reserved`` is left to a folder.
    slug = slugify_subject(subject, fallback="")[:_MAX_OUTPUT_SLUG_LENGTH].rstrip("-")
    name = f"{_device_safe_name(slug or 'message')}.md"
    with output.create(name, parts, reserved=reserved) as (handle, created, dir_fd):
        handle.write(markdown)
    # Opened level by level from the resolved output, so it is resolved already.
    return resolve_path(created) if dir_fd is None else created
