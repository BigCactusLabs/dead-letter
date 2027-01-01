"""Bounded, read-only framing of exported MBOX files (not a MIME parser)."""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import stat
from collections.abc import Callable, Generator
from contextlib import ExitStack, closing, nullcontext, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal

from dead_letter.core._paths import resolve_path

UnescapeMode = Literal["preserve", "mboxrd", "mboxo", "mboxcl", "mboxcl2"]
# Opt-in Content-Length dialects; never auto-detected from the archive.
_LENGTH_FRAMED = ("mboxcl", "mboxcl2")
_LENGTH_WSP = b" \t\r"
_MAX_LENGTH_DIGITS = 20
# ctime-style postmarks, plus Gmail's numeric timezone before the year.
# Requiring a full postmark avoids splitting ordinary prose beginning "From ".
# The remote-host tail is possessive: its trailing whitespace must not be
# redistributed quadratically against the optional padding on malformed input.
_ENVELOPE = re.compile(
    rb"From [^\s]+[ \t]+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[ \t]+"
    rb"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[ \t]+"
    rb"[0-3]?\d[ \t]+[0-2]\d:[0-5]\d:[0-6]\d[ \t]+"
    rb"(?:(?:[+-]\d{4}|[A-Z]{1,5})[ \t]+)?\d{4}"
    rb"(?:[ \t]+(?:[+-]\d{4}|[A-Z]{1,5}))?"
    rb"(?:[ \t]+remote from [^\r\n]++)?[ \t]*(?:\r?\n)?\Z"
)
_RD_QUOTE = re.compile(rb"^>+From ")
_RD_QUOTES = re.compile(rb"^>(?=>*From )", re.MULTILINE)
# Body bytes are framed in reads of this size rather than line by line. A chunk
# never exceeds max_line_bytes (smaller line limits keep the line-by-line path),
# so no complete line inside one can be over-long.
_BODY_CHUNK_BYTES = 64 * 1024
# Each record starts small and doubles, so archives of tiny messages do not
# re-read a full chunk per message.
_FIRST_CHUNK_BYTES = 4 * 1024


class _ContentLength:
    """Parse top-level Content-Length fields one read fragment at a time.

    The unfolded value, trimmed of SP/HTAB/CR, must be 1-20 ASCII digits: no
    sign or inner whitespace. Duplicates must agree; a missing or conflicting
    field is invalid. Memory is bounded by the digit limit, not the field size.
    """

    __slots__ = ("digits", "phase", "valid", "value")

    def __init__(self) -> None:
        self.value: int | None = None
        self.valid = True
        self.digits = b""
        # None: outside the field; 0 leading WSP; 1 digits; 2 trailing WSP; -1 invalid.
        self.phase: int | None = None

    def open(self) -> None:
        self.close()
        self.digits = b""
        self.phase = 0

    def feed(self, chunk: bytes) -> None:
        if self.phase is None or self.phase < 0:
            return
        # Unfolding removes only the line break; the continuation WSP remains.
        chunk = chunk.removesuffix(b"\n")
        core = chunk.strip(_LENGTH_WSP)
        if not core:
            if chunk and self.phase == 1:
                self.phase = 2
            return
        if (
            not core.isdigit() or self.phase == 2
            or (self.phase == 1 and chunk[0] in _LENGTH_WSP)
            or len(self.digits) + len(core) > _MAX_LENGTH_DIGITS
        ):
            self.phase = -1
            return
        self.digits += core
        self.phase = 2 if chunk[-1] in _LENGTH_WSP else 1

    def close(self) -> None:
        if self.phase is None:
            return
        if self.phase in (1, 2):
            length = int(self.digits)
            if self.value is not None and self.value != length:
                self.valid = False
            self.value = length
        else:
            self.valid = False
        self.phase = None

    def result(self) -> int | None:
        self.close()
        return self.value if self.valid else None


def _framed_end(stream: BinaryIO, body_start: int, length: int, size: int, max_line: int) -> int | None:
    """Return the validated end of a length-framed record, or None.

    The integer range check precedes any seek. At most two separator bytes and
    one postmark line are read, never the declared body. The caller restores
    the stream position. The record keeps its one separator EOL, like the
    trailing storage blank line of delimiter-framed records.
    """
    end = body_start + length
    if end > size:
        return None
    stream.seek(end)
    tail = stream.read(min(2, size - end))
    if size - end <= 2 and tail in (b"\n", b"\r\n"):
        return size
    separator = 1 if tail[:1] == b"\n" else 2 if tail == b"\r\n" else 0
    if not separator or end + separator >= size:
        return None
    stream.seek(end + separator)
    line = stream.readline(min(max_line + 1, size - end - separator))
    if len(line) > max_line or not _ENVELOPE.fullmatch(line):
        return None
    return end + separator


def _length_fallback(unescape: UnescapeMode, index: int, envelope_offset: int) -> str:
    if unescape == "mboxcl2":
        # Unquoted body postmarks make scanning unsafe; earlier records stand.
        raise MboxFormatError(
            f"Message {index} at byte {envelope_offset} has a missing or invalid "
            "Content-Length; mboxcl2 cannot fall back to postmark scanning"
        )
    return "mbox_content_length_fallback"


@dataclass(frozen=True, slots=True)
class MboxLimits:
    """Limits apply to one stored message/physical line, never the archive."""

    max_message_bytes: int = 64 * 1024 * 1024
    max_line_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        if type(self.max_message_bytes) is not int or type(self.max_line_bytes) is not int:
            raise ValueError("MBOX limits must be integer byte counts")
        if self.max_message_bytes < 1 or self.max_line_bytes < 128:
            raise ValueError("MBOX limits require message bytes >= 1 and line bytes >= 128")


class MboxFormatError(ValueError):
    """Archive-level framing failure; earlier yielded messages remain usable."""


class _BoundSourceChangedError(MboxFormatError):
    """The source was replaced, removed or modified after it was admitted."""


_SOURCE_CHANGED = "MBOX changed during import; use an immutable export and rerun"
# What opening or inspecting a missing, replaced or linked source reports.
_REPLACED_ERRNOS = frozenset(
    getattr(errno, name) for name in ("ENOENT", "ENOTDIR", "ELOOP", "EMLINK") if hasattr(errno, name)
)


class MboxCancelled(Exception):
    """Cooperative cancellation; already yielded results remain usable."""


def _raise_if_cancelled(cancel_requested: Callable[[], bool] | None) -> None:
    if cancel_requested is not None and cancel_requested():
        raise MboxCancelled("MBOX import cancelled")


@dataclass(frozen=True, slots=True)
class MboxRecord:
    """A staged message; its path is valid only until the iterator advances.

    Offsets and SHA-256 refer to the ORIGINAL stored bytes, before unquoting.
    The range excludes the envelope, includes any trailing storage blank line,
    and uses an exclusive end offset. No cross-export deduplication is implied.
    ``framing_diagnostic`` names a non-fatal framing fallback: an mboxcl record
    whose Content-Length was missing or invalid and was scanned by postmark.
    """

    index: int
    envelope_offset: int
    message_offset: int
    end_offset: int
    sha256: str
    path: Path | None
    error_code: str | None = None
    framing_diagnostic: str | None = None

    def provenance(self, source: Path) -> dict[str, str | int]:
        provenance: dict[str, str | int] = {
            "archive": source.name,
            "index": self.index,
            "envelope_offset": self.envelope_offset,
            "message_offset": self.message_offset,
            "end_offset": self.end_offset,
            "stored_bytes": self.end_offset - self.message_offset,
            "sha256": self.sha256,
        }
        if self.framing_diagnostic is not None:
            provenance["framing_diagnostic"] = self.framing_diagnostic
        return provenance


def _source_signature(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev, value.st_ino, value.st_size,
        value.st_mtime_ns, value.st_ctime_ns,
    )


def _check_source(
    fd: int, source: Path, initial: os.stat_result, initial_path: os.stat_result,
) -> None:
    """Bind the opened bytes to the named export, not just two path stats.

    These metadata checks detect ordinary mutation/replacement, not malicious
    metadata restoration or a filesystem snapshot. Callers still need an
    immutable export. Previously emitted results cannot be retracted.
    """
    try:
        unchanged = (
            os.path.samestat(initial, initial_path)
            and _source_signature(os.fstat(fd)) == _source_signature(initial)
            and _source_signature(source.stat()) == _source_signature(initial_path)
        )
    except OSError:
        unchanged = False
    if not unchanged:
        raise _BoundSourceChangedError(_SOURCE_CHANGED)


def _require_named_file(source: Path, opened: os.stat_result | None = None) -> None:
    """Refuse a link, junction, special file or missing entry at ``source``.

    Checked by path, so it also holds where ``O_NOFOLLOW`` does not exist. With
    ``opened``, the entry must be that file too, where inode numbers can tell.
    """
    try:
        named = os.lstat(source)
        unchanged = (
            stat.S_ISREG(named.st_mode) and not source.is_junction() and resolve_path(source) == source
            and (opened is None or not opened.st_ino or os.path.samestat(named, opened))
        )
    except OSError as exc:
        if exc.errno not in _REPLACED_ERRNOS:
            raise
        unchanged = False
    if not unchanged:
        raise _BoundSourceChangedError(_SOURCE_CHANGED)


def _open_bound_source(source: Path, expected_signature: tuple[int, int, int, int]) -> BinaryIO:
    """Open an already admitted source, or refuse whatever replaced it.

    ``source`` must be a resolved path. Never follows a link swapped in since
    and never blocks on a FIFO. The (st_dev, st_ino, st_size, st_mtime_ns)
    identity must match before any byte is read.
    """
    _require_named_file(source)
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        if exc.errno in _REPLACED_ERRNOS:
            raise _BoundSourceChangedError(_SOURCE_CHANGED) from exc
        raise
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or expected_signature != (
            opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns,
        ):
            raise _BoundSourceChangedError(_SOURCE_CHANGED)
        _require_named_file(source, opened)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def iter_mbox(
    path: str | Path,
    *,
    limits: MboxLimits | None = None,
    unescape: UnescapeMode = "preserve",
    cancel_requested: Callable[[], bool] | None = None,
) -> Generator[MboxRecord, None, None]:
    """Yield one disk-backed EML at a time, with no mailbox-wide index.

    Use ``contextlib.closing`` when stopping early. Oversized records are drained
    in bounded reads and yielded as failures; scanning resumes at the next
    postmark or validated length-framed boundary. In ``preserve``, ``mboxrd``
    and ``mboxo`` modes a top-level Content-Length field is refused before
    reading the body: ignoring it could silently invent messages from body text.
    The opt-in ``mboxcl``/``mboxcl2`` modes trust it only when the declared body
    ends with one EOL followed by a valid postmark, or by EOF; that body is never
    scanned for postmarks. A missing or invalid length falls back to postmark
    scanning with a ``framing_diagnostic`` for mboxcl and raises
    ``MboxFormatError`` for mboxcl2. Read only immutable exported files, not
    live mail spools. An unescaped, valid postmark in body text is inherently
    ambiguous in delimiter-framed MBOX.

    ``cancel_requested`` is checked between bounded framing reads and before
    yielding. A true value raises ``MboxCancelled`` and removes private staging;
    it does not interrupt a blocked filesystem call or alter the source.
    """
    with closing(_frame_mbox(
        path, limits=limits, unescape=unescape, cancel_requested=cancel_requested,
    )) as frames:
        for record, _materialize in frames:
            yield record


def _stored_line(fragment: bytes, in_headers: bool, line_start: bool, unescape: UnescapeMode) -> bytes:
    """The bytes a stored line contributes to the staged EML."""
    if not in_headers and line_start:
        if unescape == "mboxrd" and _RD_QUOTE.match(fragment):
            return fragment[1:]
        if unescape in ("mboxo", "mboxcl") and fragment.startswith(b">From "):
            return fragment[1:]
    return fragment


def _stored_lines(lines: bytes, unescape: UnescapeMode) -> bytes:
    """``_stored_line`` applied to every line of a run of whole body lines."""
    # A one-byte search is far cheaper, and rules out base64 attachments.
    if b" " not in lines or b">From " not in lines:
        return lines
    if unescape == "mboxrd":
        return _RD_QUOTES.sub(b"", lines)
    if unescape in ("mboxo", "mboxcl"):
        return lines[lines.startswith(b">From "):].replace(b"\n>From ", b"\nFrom ")
    return lines


def _read_whole_lines(stream: BinaryIO, start: int, size: int) -> bytes:
    """Read at most ``size`` bytes from ``start``, keeping only complete lines.

    The stream is left just after the returned bytes, which are empty when no
    line ends within the read.
    """
    chunk = stream.read(size)
    end = chunk.rfind(b"\n") + 1
    if end != len(chunk):
        stream.seek(start + end)
        chunk = chunk[:end]
    return chunk


def _find_envelope(lines: bytes) -> int:
    """Offset of the first valid postmark in a run of whole lines, or -1."""
    if b" " not in lines:  # Cheaply rules out base64 attachments.
        return -1
    start = 0 if lines.startswith(b"From ") else lines.find(b"\nFrom ") + 1 or -1
    while start >= 0:
        end = lines.find(b"\n", start) + 1
        if _ENVELOPE.fullmatch(lines, start, end):
            return start
        start = lines.find(b"\nFrom ", end - 1) + 1 or -1
    return -1


def _frame_mbox(
    path: str | Path,
    *,
    limits: MboxLimits | None = None,
    unescape: UnescapeMode = "preserve",
    cancel_requested: Callable[[], bool] | None = None,
    defer: Callable[[int], bool] | None = None,
    expected_signature: tuple[int, int, int, int] | None = None,
    unique_staging: bool = False,
    staging_dir: Path | None = None,
) -> Generator[tuple[MboxRecord, Callable[[], Path] | None], None, None]:
    """The ``iter_mbox`` framer, yielding ``(record, materialize)`` pairs.

    When ``defer(index)`` is true, that record is framed and hashed without
    writing its EML: it is yielded with ``path=None`` and, if it is admitted
    (no error, non-empty), a ``materialize`` callable. Calling it before the
    iterator advances re-reads the record's byte range from the same open
    source, applies the same unescaping, requires the same SHA-256, and returns
    the staged path exactly as an eager record would carry it. Otherwise
    ``materialize`` is None and the record is the one ``iter_mbox`` yields.
    ``expected_signature`` (st_dev, st_ino, st_size, st_mtime_ns) must match
    the opened descriptor before any byte is framed. ``path`` must then be
    resolved already; a link or special file in its place is refused.

    By default every record reuses one staged file. With ``unique_staging`` each
    admitted record gets its own closed ``message-<index>.eml`` that advancing
    the iterator leaves alone, so parallel workers can read several at once; the
    caller removes each file. ``staging_dir`` is an existing private directory
    the caller owns. Pass it to keep staged files usable after this generator
    ends or raises; otherwise they go with its own temporary directory.
    """
    if cancel_requested is not None and not callable(cancel_requested):
        raise ValueError("MBOX cancel_requested must be callable")
    _raise_if_cancelled(cancel_requested)
    if unescape not in {"preserve", "mboxrd", "mboxo", "mboxcl", "mboxcl2"}:
        raise ValueError(f"Unsupported MBOX unescape mode: {unescape}")
    limits = limits or MboxLimits()
    if expected_signature is None:
        source = resolve_path(Path(path).expanduser())
        if not source.is_file():
            raise ValueError(f"Expected a regular exported MBOX file: {source}")
    else:
        # Already resolved at admission. Resolving again would follow a link
        # that has replaced the source since.
        source = Path(path)

    with (
        source.open("rb") if expected_signature is None else _open_bound_source(source, expected_signature)
    ) as stream, (
        TemporaryDirectory(prefix="dead-letter-mbox-") if staging_dir is None else nullcontext(str(staging_dir))
    ) as temp:
        fd = stream.fileno()
        initial = os.fstat(fd)
        # Keep independent baselines: Windows stat/fstat can expose different
        # ctime semantics. Compare identity across APIs, timestamps within each.
        try:
            initial_path = source.stat()
        except OSError as exc:
            if expected_signature is None or exc.errno not in _REPLACED_ERRNOS:
                raise
            raise _BoundSourceChangedError(_SOURCE_CHANGED) from exc
        if not stat.S_ISREG(initial.st_mode):
            raise MboxFormatError("Expected a regular exported MBOX file")
        _check_source(fd, source, initial, initial_path)
        staged = Path(temp) / "message.eml"

        def unique_path(token: int) -> Path:
            return Path(temp) / f"message-{token:08d}.eml"

        index = 0
        offset = 0
        line_start = True
        envelope_offset = message_offset = 0
        in_headers = True
        error: str | None = None
        digest = hashlib.sha256()
        size = 0
        framed = unescape in _LENGTH_FRAMED
        lengths = _ContentLength()
        framing: str | None = None
        # Validated end of a length-framed record; its body is never scanned.
        record_end: int | None = None
        deferred = False
        unquotes = unescape in ("mboxrd", "mboxo", "mboxcl")
        chunk_limit = _BODY_CHUNK_BYTES if limits.max_line_bytes >= _BODY_CHUNK_BYTES else 0
        # Size of the next body chunk; 0 reads the rest of the record by line.
        chunk_size = 0
        # Identifies the record a materialize() call may still stage.
        current = 0
        with ExitStack() as opened:
            output: BinaryIO
            if unique_staging:
                # A closed placeholder: each eager record opens its own file.
                output = io.BytesIO()
                output.close()

                def discard_partial() -> None:
                    # Only a record still being framed has its file open.
                    if not output.closed:
                        output.close()
                        with suppress(OSError):
                            unique_path(index).unlink(missing_ok=True)

                opened.callback(discard_partial)
            else:
                output = opened.enter_context(staged.open("wb"))

            def replay(begin: int, end: int, expected: str, token: int) -> Path:
                if token != current:
                    raise RuntimeError("MBOX record can only be materialized before the iterator advances")
                if not unique_staging:
                    copy_record(output, begin, end, expected)
                    return staged
                path = unique_path(token)
                try:
                    with path.open("wb") as sink:
                        copy_record(sink, begin, end, expected)
                except BaseException:
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
                    raise
                return path

            def copy_record(sink: BinaryIO, begin: int, end: int, expected: str) -> None:
                _check_source(fd, source, initial, initial_path)
                resume_at = stream.tell()
                try:
                    # A seek within the read buffer can reuse the bytes framed earlier.
                    # Force a raw seek before replay so the digest checks the file again.
                    stream.seek(0, os.SEEK_END)
                    stream.seek(begin)
                    sink.seek(0)
                    sink.truncate()
                    hasher = hashlib.sha256()
                    position, headers = begin, True
                    while position < end:
                        _raise_if_cancelled(cancel_requested)
                        if chunk_limit and not headers:
                            # Admitted, so limits and postmarks need no second
                            # look; only unquoting depends on line boundaries.
                            wanted = min(chunk_limit, end - position)
                            chunk = (
                                _read_whole_lines(stream, position, wanted) if unquotes
                                else stream.read(wanted)
                            )
                            _raise_if_cancelled(cancel_requested)
                            if chunk:
                                position += len(chunk)
                                hasher.update(chunk)
                                sink.write(_stored_lines(chunk, unescape) if unquotes else chunk)
                                continue
                        # An admitted record has only complete lines within the
                        # line limit, so these reads repeat the framing reads.
                        line = stream.readline(min(limits.max_line_bytes + 1, end - position))
                        _raise_if_cancelled(cancel_requested)
                        if not line:
                            raise _BoundSourceChangedError(_SOURCE_CHANGED)
                        position += len(line)
                        hasher.update(line)
                        sink.write(_stored_line(line, headers, True, unescape) if unquotes else line)
                        if headers and line in {b"\n", b"\r\n"}:
                            headers = False
                    if hasher.hexdigest() != expected:
                        raise _BoundSourceChangedError(_SOURCE_CHANGED)
                    sink.flush()
                finally:
                    stream.seek(resume_at)
                _check_source(fd, source, initial, initial_path)

            while True:
                _raise_if_cancelled(cancel_requested)
                start = offset
                # Never follow an export that is being appended indefinitely.
                remaining = initial.st_size - offset
                if record_end is not None and start < record_end:
                    remaining = record_end - start
                if chunk_size and remaining and line_start and not in_headers and start != record_end:
                    lines = _read_whole_lines(stream, start, min(chunk_size, remaining))
                    _raise_if_cancelled(cancel_requested)
                    chunk_size = min(chunk_size * 2, chunk_limit)
                    # A validated length-framed body is never scanned.
                    found = _find_envelope(lines) if record_end is None else -1
                    if found >= 0:
                        # The line path below owns record boundaries.
                        stream.seek(start + found)
                        lines = lines[:found]
                        chunk_size = 0
                    if lines:
                        offset += len(lines)
                        digest.update(lines)
                        size += len(lines)
                        # No line here can be over-long, so this is the only
                        # limit the chunk can be first to exceed.
                        if size > limits.max_message_bytes:
                            error = error or "mbox_message_too_large"
                        if error is None and not deferred:
                            output.write(_stored_lines(lines, unescape) if unquotes else lines)
                        continue
                    # A postmark, or a line that does not end within the chunk.
                fragment = stream.readline(min(limits.max_line_bytes + 1, remaining)) if remaining else b""
                _raise_if_cancelled(cancel_requested)
                offset += len(fragment)
                complete_line = fragment.endswith(b"\n")
                envelope = (
                    line_start and (record_end is None or start == record_end)
                    and fragment.startswith(b"From ")
                    and len(fragment) <= limits.max_line_bytes
                    and bool(_ENVELOPE.fullmatch(fragment))
                )
                if record_end is not None and start == record_end:
                    if fragment and not envelope:
                        raise _BoundSourceChangedError(_SOURCE_CHANGED)
                    record_end = None
                if envelope or not fragment:
                    _check_source(fd, source, initial, initial_path)
                    if not fragment and offset != initial.st_size:
                        raise _BoundSourceChangedError("MBOX ended before its original size")
                    if index and framed and in_headers:
                        # No header-ending blank line, so no declared body start.
                        framing = _length_fallback(unescape, index, envelope_offset)
                    if index:
                        admitted = error is None and size > 0
                        if not unique_staging:
                            output.flush()
                        elif not deferred:
                            output.close()
                            if not admitted:
                                unique_path(index).unlink()
                        _raise_if_cancelled(cancel_requested)
                        materialize = None
                        if deferred and admitted:
                            materialize = partial(replay, message_offset, start, digest.hexdigest(), index)
                        current = index
                        path_staged = unique_path(index) if unique_staging else staged
                        yield MboxRecord(
                            index, envelope_offset, message_offset, start,
                            digest.hexdigest(), path_staged if admitted and not deferred else None,
                            error or ("mbox_empty_message" if not size else None),
                            framing,
                        ), materialize
                        current = 0
                        _raise_if_cancelled(cancel_requested)
                        _check_source(fd, source, initial, initial_path)
                        if not unique_staging:
                            output.seek(0)
                            output.truncate()
                    if not fragment:
                        break
                    index += 1
                    envelope_offset, message_offset = start, offset
                    digest = hashlib.sha256()
                    size = 0
                    error = None
                    in_headers = True
                    line_start = True
                    lengths = _ContentLength()
                    framing = None
                    deferred = defer is not None and bool(defer(index))
                    if unique_staging and not deferred:
                        output = unique_path(index).open("wb")
                    chunk_size = min(_FIRST_CHUNK_BYTES, chunk_limit)
                    continue
                if not index:
                    raise MboxFormatError("Non-empty MBOX must begin with a supported From postmark")

                digest.update(fragment)
                size += len(fragment)
                if size > limits.max_message_bytes:
                    error = error or "mbox_message_too_large"
                if len(fragment) > limits.max_line_bytes or not line_start:
                    error = error or "mbox_line_too_long"
                if not in_headers:
                    if error is None and not deferred:
                        output.write(
                            _stored_line(fragment, False, line_start, unescape) if unquotes else fragment
                        )
                    line_start = complete_line
                    continue
                if line_start and not fragment.startswith((b" ", b"\t")):
                    # RFC 5322 section 2.2.3: WSP starts a continuation, not a new field.
                    # Header names are ASCII and case-insensitive. Do not trust a
                    # Content-Length received from a sender or silently ignore it.
                    name, colon, value = fragment.partition(b":")
                    field = bool(colon) and name.rstrip(b" \t").lower() == b"content-length"
                    if field and not framed:
                        raise MboxFormatError(
                            f"Message {index} at byte {envelope_offset} uses Content-Length; "
                            "mboxcl/mboxcl2 framing requires selecting that dialect explicitly"
                        )
                    if framed:
                        lengths.close()
                        if field:
                            lengths.open()
                            lengths.feed(value)
                elif framed:
                    # A folded continuation, or the rest of an over-long line.
                    lengths.feed(fragment)
                if error is None and not deferred:
                    output.write(fragment)
                if fragment in {b"\n", b"\r\n"} and line_start:
                    in_headers = False
                    if framed:
                        length = lengths.result()
                        if length is not None:
                            try:
                                record_end = _framed_end(
                                    stream, offset, length, initial.st_size, limits.max_line_bytes,
                                )
                            finally:
                                stream.seek(offset)
                            _check_source(fd, source, initial, initial_path)
                        if record_end is None:
                            framing = _length_fallback(unescape, index, envelope_offset)
                line_start = complete_line
        _check_source(fd, source, initial, initial_path)
