"""Read-only compressed MBOX staging. Archive names never become disk paths."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import struct
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import IO, Any, BinaryIO, Literal

from dead_letter.core._paths import resolve_path
from dead_letter.core.mbox import MboxFormatError, MboxLimits, UnescapeMode, _check_source, _source_signature, _raise_if_cancelled
from dead_letter.core.mbox_import import MboxConversion, _convert_mbox, _worker_settings
from dead_letter.core.mbox_resume import StagedDigest
from dead_letter.core.types import ConvertOptions

_CHUNK = 64 * 1024


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    """Container entry and decompression budgets; no compression-ratio cap."""

    max_decompressed_bytes: int = 256 * 1024**3
    max_members: int = 100_000
    max_metadata_bytes: int = 16 * 1024**2

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 1 for value in (
            self.max_decompressed_bytes, self.max_members, self.max_metadata_bytes,
        )):
            raise ValueError("Archive limits must be positive integers")


class _ArchiveError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = f"mbox_archive_{code}"
        super().__init__(message)


def _safe_name(name: str) -> str:
    # Escape control/bidi characters in terminal errors; retain exact names for
    # selection and structured provenance. Cap diagnostics, never the identity.
    return json.dumps(name[:512], ensure_ascii=True)


def _macos_metadata(name: str) -> bool:
    # AppleDouble ``._*`` resource forks and Finder's ``__MACOSX/`` tree carry
    # file metadata, never mail, even when named ``*.mbox``.
    normalized = name.replace("\\", "/")
    return normalized.startswith("__MACOSX/") or normalized.rsplit("/", 1)[-1].startswith("._")


def _validate_name(name: str) -> None:
    if ("\x00" in name or name.startswith(("/", "\\"))
            or PureWindowsPath(name).drive or ".." in name.replace("\\", "/").split("/")):
        raise _ArchiveError("unsupported", "Unsafe archive member name: " + _safe_name(name))


class _Selection:
    def __init__(self, member: str | None, limits: ArchiveLimits,
                 cancel_requested: Callable[[], bool] | None = None,
                 staging_check: Callable[[Path, int], None] | None = None):
        self.cancel_requested = cancel_requested
        self.staging_check = staging_check
        self.copy_hooks: dict[str, Any] = {
            name: hook for name, hook in (
                ("cancel_requested", cancel_requested), ("staging_check", staging_check),
            ) if hook is not None
        }
        self.member = member
        self.limits = limits
        self.names: set[str] = set()
        self.candidates: list[str] = []
        self.count = 0
        self.staged: StagedDigest | None = None

    def consider(self, name: str, regular: bool) -> bool:
        _raise_if_cancelled(self.cancel_requested)
        self.count += 1
        if self.count > self.limits.max_members:
            raise _ArchiveError("limit_exceeded", "Archive member count exceeds configured limit")
        _validate_name(name)
        if not name.lower().endswith(".mbox") or _macos_metadata(name):
            if name == self.member:
                raise _ArchiveError("unsupported", "Selected member must be a regular .mbox file")
            return False
        if name in self.names:
            raise _ArchiveError("duplicate_member", "Duplicate MBOX member: " + _safe_name(name))
        self.names.add(name)
        if not regular:
            # Do not silently downgrade a mailbox link to an ignored attachment.
            raise _ArchiveError("unsupported", "MBOX member is not a regular file: " + _safe_name(name))
        self.candidates.append(name)
        return name == self.member if self.member is not None else len(self.candidates) == 1

    def finish(self) -> None:
        if not self.candidates or (self.member is not None and self.member not in self.candidates):
            raise _ArchiveError("no_mbox", "No matching regular MBOX member found")
        if self.member is None and len(self.candidates) > 1:
            names = ", ".join(_safe_name(name) for name in self.candidates[:20])
            raise _ArchiveError("multiple_mbox", "Select an exact MBOX member name: " + names)


def _copy_member(
    stream: IO[bytes], target: Path, limits: ArchiveLimits, *,
    cancel_requested: Callable[[], bool] | None = None,
    staging_check: Callable[[Path, int], None] | None = None,
) -> tuple[int, str, StagedDigest | None]:
    digest = hashlib.sha256()
    size = 0
    written = None
    with target.open("wb") as out:
        while True:
            _raise_if_cancelled(cancel_requested)
            if staging_check is not None:
                staging_check(target, size)
            chunk = stream.read(min(_CHUNK, limits.max_decompressed_bytes - size + 1))
            if not chunk:
                break
            size += len(chunk)
            if size > limits.max_decompressed_bytes:
                raise _ArchiveError("limit_exceeded", "Decompressed bytes exceed configured limit")
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        written = os.fstat(out.fileno())
    # Bind the digest to the staged file's post-write identity, so resume can
    # skip rehashing exactly this file and rehash anything else.
    closed = os.lstat(target)
    identity = (written.st_dev, written.st_ino, written.st_size, written.st_mtime_ns)
    fingerprint = None
    if (
        stat.S_ISREG(closed.st_mode) and written.st_size == size
        and (closed.st_dev, closed.st_ino, closed.st_size, closed.st_mtime_ns) == identity
    ):
        fingerprint = StagedDigest(identity, size, digest.hexdigest())
    return size, digest.hexdigest(), fingerprint


def _stage_zip(raw: BinaryIO, target: Path, selection: _Selection) -> dict[str, Any]:
    _check_zip_directory(raw, selection.limits)
    with zipfile.ZipFile(raw) as container:
        chosen = None
        for info in container.infolist():
            # orig_filename preserves NULs that ZipInfo.filename truncates.
            mode = info.external_attr >> 16
            regular = not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG)
            selected = selection.consider(info.orig_filename, regular)
            if selected:
                chosen = info
        selection.finish()
        assert chosen is not None
        # Flag bits 0 (encrypted), 5 (patched data) and 6 (strong encryption)
        # are refused before zipfile.open() raises its own exceptions for them.
        if chosen.flag_bits & 0x61 or chosen.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _ArchiveError("unsupported", "Encrypted or unsupported ZIP compression")
        if chosen.file_size > selection.limits.max_decompressed_bytes:
            raise _ArchiveError("limit_exceeded", "Declared MBOX size exceeds configured limit")
        if selection.staging_check is None and shutil.disk_usage(target.parent).free < chosen.file_size:
            raise _ArchiveError("insufficient_space", "Insufficient staging space for declared MBOX size")
        with container.open(chosen) as stream:
            size, digest, selection.staged = _copy_member(
                stream, target, selection.limits, **selection.copy_hooks,
            )
        if size != chosen.file_size:
            raise _ArchiveError("corrupt", "MBOX member size does not match its declaration")
        return {
            "format": "zip", "member_name": chosen.orig_filename,
            "member_compressed_bytes": chosen.compress_size,
            "member_uncompressed_bytes": chosen.file_size, "crc32": f"{chosen.CRC:08x}",
            "staged_bytes": size, "member_sha256": digest,
            "ignored_member_count": selection.count - 1,
        }


def _format(source: Path, raw: BinaryIO) -> str:
    magic = raw.read(4)
    raw.seek(0)
    name = source.name.lower()
    if name.endswith(".zip") and magic in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x06\x06"):
        if sys.version_info < (3, 12, 3):
            raise _ArchiveError("python_too_old", "ZIP input requires Python 3.12.3 or newer")
        return "zip"
    if name.endswith((".tgz", ".tar.gz")) and magic.startswith(b"\x1f\x8b"):
        return "tgz"
    raise _ArchiveError("unsupported", "Expected ZIP or TGZ with matching filename extension and magic bytes")


def convert_mbox_archive(
    path: str | Path,
    *,
    member: str | None = None,
    staging_dir: str | Path | None = None,
    archive_limits: ArchiveLimits | None = None,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    limits: MboxLimits | None = None,
    unescape: UnescapeMode = "preserve",
    bundles: bool = False,
    timeout_seconds: float | None = None,
    memory_limit_mib: int | None = None,
    cpu_seconds: int | None = None,
    max_output_mib: int | None = None,
    workers: int | Literal["auto"] = 1,
    cancel_requested: Callable[[], bool] | None = None,
    staging_check: Callable[[Path, int], None] | None = None,
    resume: bool = False,
) -> Generator[MboxConversion, None, None]:
    """Fully stage one ZIP/TGZ mailbox, then use the ordinary MBOX pipeline.

    The original is only opened read-only. Close the iterator on early exit.
    Fatal staging failures produce one result with ``mbox is None`` and no
    message conversion. Offsets/hashes locate bytes in the decompressed member.
    ``cancel_requested`` cooperatively stops staging and conversion. The optional
    ``staging_check`` receives the private staged path and bytes written before
    each copy chunk (64 KiB), including the final check; exceptions stop the import.
    When supplied it owns staging free-space policy instead of the default
    declared-member-size check.
    Worker ``timeout_seconds``, resource budgets and ``workers`` behave as in ``convert_mbox``
    and are validated before the archive is read.
    ``resume=True`` uses the ``convert_mbox`` resume journal. Each run stages the
    member again; the journal binds the resolved archive path, the selected
    member's metadata and the staged member's SHA-256, not the staging path.
    """
    yield from _convert_mbox_archive(
        path, member=member, staging_dir=staging_dir, archive_limits=archive_limits,
        output=output, options=options, limits=limits, unescape=unescape,
        bundles=bundles, timeout_seconds=timeout_seconds, memory_limit_mib=memory_limit_mib,
        cpu_seconds=cpu_seconds, max_output_mib=max_output_mib, workers=workers,
        cancel_requested=cancel_requested, staging_check=staging_check, resume=resume,
    )


def _convert_mbox_archive(
    path: str | Path, *, member: str | None = None,
    staging_dir: str | Path | None = None, archive_limits: ArchiveLimits | None = None,
    archive_summary: dict[str, Any] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    staging_check: Callable[[Path, int], None] | None = None, **conversion_options: Any,
) -> Generator[MboxConversion, None, None]:
    if cancel_requested is not None and not callable(cancel_requested):
        raise ValueError("MBOX cancel_requested must be callable")
    if staging_check is not None and not callable(staging_check):
        raise ValueError("MBOX staging_check must be callable")
    _raise_if_cancelled(cancel_requested)
    if cancel_requested is not None:
        conversion_options["cancel_requested"] = cancel_requested
    source = resolve_path(Path(path).expanduser())
    if conversion_options.get("resume"):
        conversion_options["container"] = source
    # Reject invalid or unsupported worker settings before staging any bytes.
    _worker_settings(
        conversion_options.get("timeout_seconds"),
        conversion_options.get("memory_limit_mib"),
        conversion_options.get("cpu_seconds"),
        conversion_options.get("max_output_mib"),
        conversion_options.get("workers", 1),
    )
    opts = conversion_options.get("options") or ConvertOptions()
    if opts.delete_eml:
        raise ValueError("--delete-eml is not supported for MBOX; the archive is always preserved")
    output = conversion_options.pop("output", None)
    root = resolve_path(Path(output).expanduser()) if output is not None else source.with_suffix(".markdown")
    if root == source or root.suffix.lower() == ".md" or (root.exists() and not root.is_dir()):
        raise ValueError("MBOX output must be a directory distinct from the source")
    selection = _Selection(member, archive_limits or ArchiveLimits(), cancel_requested, staging_check)
    try:
        # Validate the destination before reading even the archive's magic bytes.
        with _staging_file(staging_dir) as staged:
            if not source.is_file():
                raise _ArchiveError("error", "Expected a regular exported archive file")
            with source.open("rb") as raw:
                initial, initial_path = os.fstat(raw.fileno()), source.stat()
                if not stat.S_ISREG(initial.st_mode):
                    raise _ArchiveError("error", "Expected a regular exported archive file")
                _check_container(raw, source, initial, initial_path)
                format_name = _format(source, raw)
                try:
                    metadata = (_stage_zip if format_name == "zip" else _stage_tgz)(raw, staged, selection)
                except Exception as exc:
                    _check_container(raw, source, initial, initial_path)
                    if _parser_error(exc):
                        code = "unsupported" if isinstance(exc, NotImplementedError) else "corrupt"
                        raise _ArchiveError(code, f"Archive staging failed ({type(exc).__name__})") from None
                    raise
                _check_container(raw, source, initial, initial_path)
                # Only this detached, restricted object reaches Markdown, records
                # and worker requests. Filesystem locations stay in the summary.
                record_metadata = {key: value for key, value in metadata.items()
                                   if key != "ignored_member_count"}
                record_metadata["container_basename"] = source.name
                if archive_summary is not None:
                    archive_summary.update(metadata)
                    archive_summary.update({
                        "container_basename": source.name,
                        "container_path": str(path), "container_size": initial.st_size,
                        "container_stat_signature": dict(zip(
                            ("device", "inode", "size", "mtime_ns", "ctime_ns"),
                            _source_signature(initial), strict=True,
                        )),
                    })
                if conversion_options.get("resume"):
                    conversion_options["staged"] = selection.staged
                with closing(_convert_mbox(staged, output=root, archive=record_metadata, **conversion_options)) as results:
                    yield from results
    except _ArchiveError as exc:
        yield MboxConversion(source.name, None, False, error={
            "code": exc.code, "message": str(exc), "stage": "mbox",
        })
    except (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError, zlib.error, RecursionError) as exc:
        code = ("insufficient_space" if exc.errno == errno.ENOSPC else "error") if isinstance(exc, OSError) else "corrupt"
        yield MboxConversion(source.name, None, False, error={
            "code": f"mbox_archive_{code}", "message": f"Archive staging failed ({type(exc).__name__})",
            "stage": "mbox",
        })


_ZIP_PACKAGE = os.path.dirname(zipfile.__file__) + os.sep


def _parser_error(exc: Exception) -> bool:
    """Whether zipfile or tarfile itself raised this ValueError/NotImplementedError.

    Backstop for parser errors on hostile input (UnicodeDecodeError included).
    The innermost traceback frame decides, so errors from caller callbacks
    (``staging_check``, ``cancel_requested``) and from dead-letter's own code
    propagate unchanged, even when a parser read calls back into them.
    """
    if not isinstance(exc, (ValueError, NotImplementedError)) or isinstance(exc, _ArchiveError):
        return False
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    filename = tb.tb_frame.f_code.co_filename
    return filename == tarfile.__file__ or filename.startswith(_ZIP_PACKAGE)


def _check_container(raw: BinaryIO, source: Path, initial: os.stat_result, initial_path: os.stat_result) -> None:
    try:
        _check_source(raw.fileno(), source, initial, initial_path)
    except MboxFormatError:
        raise _ArchiveError("changed", "Container changed during staging; use an immutable export") from None


class _CheckedGzipInput:
    """Inflate one gzip stream once, verifying framing/CRC, for tarfile's r| reader.

    tarfile's own streaming gzip adapter does not check the trailer and
    inflates without a max_length, so it is not used. Each read returns at most
    one bounded chunk of expanded TAR bytes, counted against the limit before
    tarfile sees them. zlib verifies the CRC and length at the trailer; data
    after it, a second member or truncation is corrupt. finish() drains through
    the trailer, so a damaged stream fails before staging is accepted.
    """

    def __init__(self, raw: BinaryIO, limit: int, cancel_requested: Callable[[], bool] | None = None):
        self.cancel_requested = cancel_requested
        self.raw = raw
        self.validator = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self.limit = limit
        self.size = 0
        self.pending = b""

    def read(self, size: int = _CHUNK) -> bytes:
        want = _CHUNK if size is None or size < 1 else min(size, _CHUNK)
        while True:
            _raise_if_cancelled(self.cancel_requested)
            if not self.pending:
                self.pending = self.raw.read(4096)
                if not self.pending:
                    if not self.validator.eof:
                        raise _ArchiveError("corrupt", "Truncated gzip stream")
                    return b""
            expanded = self.validator.decompress(self.pending, min(want, self.limit - self.size + 1))
            self.size += len(expanded)
            if self.size > self.limit:
                raise _ArchiveError("limit_exceeded", "Expanded TAR bytes exceed configured limit")
            self.pending = self.validator.unconsumed_tail
            if self.validator.unused_data:
                # Read exactly one gzip stream; do not ignore a second one.
                raise _ArchiveError("corrupt", "Unexpected bytes after gzip stream")
            if expanded:
                return expanded

    def finish(self) -> None:
        while self.read(_CHUNK):
            pass


_TAR_HOOKS_MISSING = "This Python's tarfile lacks the header hooks TGZ metadata limits require"


def _stage_tgz(raw: BinaryIO, target: Path, selection: _Selection) -> dict[str, Any]:
    # The metadata/sparse limits below rely on a private tarfile hook. Fail
    # closed if this CPython does not provide it, rather than parse unbounded.
    if not all(callable(getattr(tarfile.TarInfo, hook, None)) for hook in ("_proc_member", "_apply_pax_info")):
        raise _ArchiveError("unsupported", _TAR_HOOKS_MISSING)
    checked = _CheckedGzipInput(raw, selection.limits.max_decompressed_bytes, selection.cancel_requested)
    metadata_bytes = depth = hook_calls = 0
    saw_end_marker = False

    class BoundedTarInfo(tarfile.TarInfo):
        @classmethod
        def _parse_header(cls, buf, encoding, errors, **kwargs):
            nonlocal saw_end_marker
            # Python 3.14 calls _frombuf internally; 3.12 uses frombuf.
            parse = getattr(tarfile.TarInfo, "_frombuf", tarfile.TarInfo.frombuf)
            try:
                return parse.__func__(cls, buf, encoding, errors, **kwargs)
            except tarfile.EOFHeaderError:  # pyright: ignore[reportAttributeAccessIssue]  # CPython tarfile internals.
                saw_end_marker = True
                raise
            except tarfile.HeaderError:
                raise _ArchiveError("corrupt", "Missing, truncated or invalid TAR header") from None

        @classmethod
        def frombuf(cls, buf, encoding, errors):
            return cls._parse_header(buf, encoding, errors)

        @classmethod
        def _frombuf(cls, buf, encoding, errors, **kwargs):
            return cls._parse_header(buf, encoding, errors, **kwargs)

        def _proc_member(self, tar):
            # This hook runs before extension processing on both 3.12 and newer
            # readers (newer readers bypass the public frombuf/fromtarfile).
            nonlocal metadata_bytes, depth, hook_calls
            hook_calls += 1
            if self.size < 0:
                raise _ArchiveError("corrupt", "Negative TAR member size")
            if self.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                             tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
                metadata_bytes += self.size
                if self.size > 64 * 1024 or metadata_bytes > selection.limits.max_metadata_bytes:
                    raise _ArchiveError("limit_exceeded", "TAR extension metadata exceeds configured limit")
            if self.type == tarfile.GNUTYPE_SPARSE:
                raise _ArchiveError("unsupported", "Sparse TAR members are not supported")
            depth += 1
            try:
                if depth > 64:
                    raise _ArchiveError("limit_exceeded", "TAR metadata nesting exceeds 64 headers")
                return super()._proc_member(tar)  # pyright: ignore[reportAttributeAccessIssue]  # CPython tarfile internals.
            finally:
                depth -= 1

        def _reject_sparse(self, *args):
            raise _ArchiveError("unsupported", "Sparse TAR members are not supported")

        def _apply_pax_info(self, pax_headers, encoding, errors):
            # Local and global PAX records reach members here. Any GNU sparse
            # keyword (numeric or not) would rewrite the size or need a map.
            if any(key.startswith("GNU.sparse.") for key in pax_headers):
                self._reject_sparse()
            return super()._apply_pax_info(pax_headers, encoding, errors)  # pyright: ignore[reportAttributeAccessIssue]  # CPython tarfile internals.

        _proc_gnusparse_00 = _reject_sparse
        _proc_gnusparse_01 = _reject_sparse
        _proc_gnusparse_10 = _reject_sparse

    class BoundedTarFile(tarfile.TarFile):
        def next(self):
            try:
                return super().next()
            finally:
                # Stream mode still caches TarInfo on older Python versions.
                # Neither link lookup nor getmembers() is used by this importer.
                self.members.clear()  # pyright: ignore[reportAttributeAccessIssue]  # CPython tarfile internals.

    metadata = None
    checked_calls = 0
    with BoundedTarFile.open(fileobj=checked, mode="r|", tarinfo=BoundedTarInfo) as container:  # pyright: ignore[reportCallIssue, reportArgumentType]  # Stream mode only reads.
        while (info := container.next()) is not None:
            if hook_calls <= checked_calls:
                # A reader that bypassed the hook applied none of the limits.
                raise _ArchiveError("unsupported", _TAR_HOOKS_MISSING)
            checked_calls = hook_calls
            if info.size < 0:
                raise _ArchiveError("corrupt", "Negative TAR member size")
            regular = info.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and info.sparse is None
            if selection.consider(info.name, regular):
                if info.size > selection.limits.max_decompressed_bytes:
                    raise _ArchiveError("limit_exceeded", "Declared MBOX size exceeds configured limit")
                if selection.staging_check is None and shutil.disk_usage(target.parent).free < info.size:
                    raise _ArchiveError("insufficient_space", "Insufficient staging space for declared MBOX size")
                with container.extractfile(info) as stream:
                    size, digest, selection.staged = _copy_member(
                        stream, target, selection.limits, **selection.copy_hooks,
                    )
                if size != info.size:
                    raise _ArchiveError("corrupt", "MBOX member size does not match its declaration")
                metadata = {
                    "format": "tgz", "member_name": info.name,
                    "member_compressed_bytes": None, "member_uncompressed_bytes": info.size,
                    "crc32": None, "staged_bytes": size, "member_sha256": digest,
                }
        # Consume through the gzip trailer, including TAR padding after its EOF
        # blocks. Even damage after a fully staged MBOX must prevent conversion.
        if not saw_end_marker:
            raise _ArchiveError("corrupt", "Missing TAR end-of-archive marker")
        checked.finish()
    selection.finish()
    assert metadata is not None
    metadata["ignored_member_count"] = selection.count - 1
    return metadata


@contextmanager
def _staging_file(staging_dir: str | Path | None) -> Iterator[Path]:
    with ExitStack() as stack:
        try:
            parent = Path(staging_dir).expanduser() if staging_dir is not None else None
            temporary = stack.enter_context(TemporaryDirectory(prefix="dead-letter-archive-", dir=parent))
            staged = Path(temporary) / "member.mbox"
            # A real create proves access; os.access alone is subject to races
            # and ACL/platform differences. No archive read precedes this check.
            with staged.open("xb"):
                pass
        except OSError:
            raise _ArchiveError("staging_unavailable", "Staging directory is unavailable or not writable") from None
        yield staged


def _check_zip_directory(raw: BinaryIO, limits: ArchiveLimits) -> None:
    """Bound the central index before ZipFile can allocate it.

    Read at most the 22-byte EOCD plus its 65535-byte comment, then fixed-size
    ZIP64 records if present. Only after the declared directory size passes the
    metadata limit is the directory read and its entries counted.
    """
    def corrupt() -> None:
        raise _ArchiveError("corrupt", "Malformed ZIP end-of-central-directory records")

    def read_at(offset: int, size: int) -> bytes:
        if offset < 0 or offset + size > length:
            corrupt()
        raw.seek(offset)
        data = raw.read(size)
        if len(data) != size:
            corrupt()
        return data

    raw.seek(0, os.SEEK_END)
    length = raw.tell()
    tail_size = min(length, 22 + 65535)
    tail = read_at(length - tail_size, tail_size)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        corrupt()
    _, disk, cd_disk, disk_count, count, cd_size, cd_offset, comment_size = struct.unpack_from("<4s4H2IH", tail, at)
    if at + 22 + comment_size != len(tail):
        corrupt()
    eocd_offset = length - tail_size + at
    directory_end = eocd_offset
    locator = read_at(eocd_offset - 20, 20) if eocd_offset >= 20 else b""
    if locator.startswith(b"PK\x06\x07"):
        _, locator_disk, record_offset, disks = struct.unpack("<4sIQI", locator)
        if locator_disk != 0 or disks != 1 or record_offset + 56 > eocd_offset - 20:
            corrupt()
        record = struct.unpack("<4sQ2H2I4Q", read_at(record_offset, 56))
        signature, record_size, _, _, disk64, cd_disk64, disk_count64, count64, cd_size64, cd_offset64 = record
        if signature != b"PK\x06\x06" or record_size < 44 or record_offset + 12 + record_size != eocd_offset - 20:
            corrupt()
        for legacy, actual, sentinel in (
            (disk, disk64, 0xFFFF), (cd_disk, cd_disk64, 0xFFFF),
            (disk_count, disk_count64, 0xFFFF), (count, count64, 0xFFFF),
            (cd_size, cd_size64, 0xFFFFFFFF), (cd_offset, cd_offset64, 0xFFFFFFFF),
        ):
            if legacy != sentinel and legacy != actual:
                corrupt()
        disk, cd_disk, disk_count, count = disk64, cd_disk64, disk_count64, count64
        cd_size, cd_offset = cd_size64, cd_offset64
        directory_end = record_offset
    elif cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        corrupt()
    if disk != 0 or cd_disk != 0 or disk_count != count or cd_offset + cd_size != directory_end:
        corrupt()
    if count > limits.max_members or cd_size > limits.max_metadata_bytes:
        raise _ArchiveError("limit_exceeded", "ZIP central directory exceeds configured member or metadata limit")
    # zipfile ignores the declared count and builds every entry within cd_size,
    # so count the (already size-bounded) fixed headers ourselves.
    directory = read_at(cd_offset, cd_size)
    walked = consumed = 0
    while consumed < cd_size:
        if cd_size - consumed < 46 or directory[consumed:consumed + 4] != b"PK\x01\x02":
            corrupt()
        (flags,) = struct.unpack_from("<H", directory, consumed + 8)
        name_size, extra_size, comment_size = struct.unpack_from("<3H", directory, consumed + 28)
        if flags & 0x800:
            # ZipFile decodes names flagged UTF-8 without catching the error.
            try:
                directory[consumed + 46:consumed + 46 + name_size].decode("utf-8")
            except UnicodeDecodeError:
                raise _ArchiveError("corrupt", "ZIP member name is flagged UTF-8 but is not valid UTF-8") from None
        consumed += 46 + name_size + extra_size + comment_size
        walked += 1
        if walked > limits.max_members:
            raise _ArchiveError("limit_exceeded", "ZIP central directory exceeds configured member or metadata limit")
    if consumed != cd_size or walked != count:
        corrupt()
    raw.seek(0)
