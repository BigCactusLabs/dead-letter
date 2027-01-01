"""Apple Mail ``.emlx`` unwrapping: a byte count line, the message, then an XML plist.

Pure bytes in, bytes out: nothing here opens a file. Everything in the input,
the byte count and the plist included, is untrusted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dead_letter.core.types import PartDefect

MAX_EMLX_LENGTH_LINE_BYTES = 32  # The line break included.
MAX_EMLX_PLIST_BYTES = 1_048_576
MAX_EMLX_REMOTE_ID_CHARS = 512
MAX_EMLX_MAILBOX_CHARS = 1024

_BOM = b"\xef\xbb\xbf"
_BLANK_RE = re.compile(rb"[ \t\r\n]*")
# A valid XML plist prolog/root opener at the current offset (no leading junk).
_XML_DOC_AT_RE = re.compile(rb"(?:<\?|<!--|<!DOCTYPE(?=[ \t\r\n])|<plist(?=[ \t\r\n/>]))")
# Earliest plausible plist document start after leading stray bytes, skipping comments/PIs.
_JUNK_SCAN_RE = re.compile(
    rb"<!--|<\?xml(?=[ \t\r\n])|<\?|<!DOCTYPE(?=[ \t\r\n])|<plist(?=[ \t\r\n/>])"
)
_CLOSE_PLIST_RE = re.compile(rb"</plist[ \t\r\n]*>")
_MISC_AFTER_RE = re.compile(rb"<!--|<\?(?!xml(?=[ \t\r\n]))")
_EXPAT_CHUNK_BYTES = 16_384
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Inclusive start of year 0001 and exclusive start of year 10000 (keeps fractional
# seconds inside 9999-12-31T23:59:59.xxxxxx UTC).
_MIN_TIMESTAMP, _MAX_TIMESTAMP_EXCLUSIVE = -62_135_596_800, 253_402_300_800
# The documented single-bit Apple Mail MessageFlags, in bit order.
_MESSAGE_FLAGS = (
    (1 << 0, "read"),
    (1 << 1, "deleted"),
    (1 << 2, "answered"),
    (1 << 4, "flagged"),
    (1 << 6, "draft"),
    (1 << 8, "forwarded"),
    (1 << 21, "junk"),
)
_ERROR_MESSAGES = {
    "emlx_invalid_length": "The .emlx file does not start with a valid message byte count",
    "emlx_truncated": "The .emlx file is shorter than its declared message byte count",
    "delete_ambiguous_emlx_unsupported": (
        "Cannot delete .emlx source file with unexplained or unverified trailing bytes; "
        "convert without deletion and inspect the source"
    ),
}


class EmlxFormatError(ValueError):
    """An ``.emlx`` file whose message cannot be located. The text is fixed: it never quotes input."""

    def __init__(self, code: str) -> None:
        super().__init__(_ERROR_MESSAGES[code])
        self.code = code


class _StopXmlScan(Exception):
    """Internal control-flow sentinel to halt expat scanning immediately."""


@dataclass(frozen=True, slots=True)
class EmlxUnwrapResult:
    """The RFC 5322 message of an ``.emlx`` file and the allowlisted facts of its plist."""

    message_bytes: bytes
    metadata: dict[str, Any]
    defects: tuple[PartDefect, ...]
    framing_unsafe_to_delete: bool = False


def is_emlx_path(path: Path) -> bool:
    """Whether ``path`` is named like an Apple Mail message, a partial one included."""
    return path.suffix.lower() == ".emlx"


def is_partial_emlx_path(path: Path) -> bool:
    """Whether ``path`` is named like a message Apple Mail did not download in full."""
    return path.name.lower().endswith(".partial.emlx")


def unwrap_emlx(raw: bytes, *, source_name: str) -> EmlxUnwrapResult:
    """Split ``raw`` into its message and metadata.

    Raises EmlxFormatError when the byte count is unusable. Anything wrong after
    the message is only a defect, because the message itself is complete.
    """
    body_start, body_end = _message_span(raw)
    partial = source_name.lower().endswith(".partial.emlx")
    defects: list[PartDefect] = []
    if partial:
        defects.append(_defect(
            "emlx_partial_content_missing",
            "Partial .emlx file may omit undownloaded message content or attachments; "
            "external Attachments directories are not read",
        ))
    plist_bytes, has_stray_bytes, framing_unsafe_to_delete = _extract_plist_document(raw, body_end)
    if has_stray_bytes:
        defects.append(_defect(
            "emlx_trailing_bytes", "Unexpected bytes appeared outside the declared .emlx message length and plist",
        ))
    metadata: dict[str, Any] = {"partial": partial}
    plist = _load_plist(plist_bytes)
    if plist is None:
        defects.append(_defect(
            "emlx_metadata_unreadable", "Apple Mail .emlx plist metadata is missing or unreadable",
        ))
    else:
        metadata.update(_allowed_metadata(plist))
    return EmlxUnwrapResult(
        raw[body_start:body_end],
        metadata,
        tuple(defects),
        framing_unsafe_to_delete=framing_unsafe_to_delete,
    )


def _defect(code: str, message: str) -> PartDefect:
    return PartDefect(part_id="emlx", code=code, message=message, severity="warning")


def _message_span(raw: bytes) -> tuple[int, int]:
    newline = raw.find(b"\n", 0, MAX_EMLX_LENGTH_LINE_BYTES)
    if newline < 0:
        raise EmlxFormatError("emlx_invalid_length")
    line = raw[:newline].removesuffix(b"\r").strip(b" \t")
    # bytes.isdigit() is ASCII-only, and int() alone would accept "+1" and "1_0".
    if not line.isdigit() or (byte_count := int(line)) == 0:
        raise EmlxFormatError("emlx_invalid_length")
    start = newline + 1
    if byte_count > len(raw) - start:
        raise EmlxFormatError("emlx_truncated")
    return start, start + byte_count


def _skip_blank(raw: bytes, offset: int) -> int:
    match = _BLANK_RE.match(raw, offset)
    assert match is not None
    return match.end()


def _has_trailing_after_last_close(raw: bytes, doc_start: int) -> bool:
    close_idx = raw.rfind(b"</plist", doc_start)
    if close_idx < 0:
        return False
    close_match = _CLOSE_PLIST_RE.match(raw, close_idx)
    if close_match is None:
        return False
    return _skip_blank(raw, close_match.end()) < len(raw)


def _find_candidate_after_junk(raw: bytes, pos: int) -> int | None:
    """Find the first plausible XML plist opener after leading junk, skipping comments and PIs."""
    cursor = pos
    while (match := _JUNK_SCAN_RE.search(raw, cursor)) is not None:
        token = match.group(0)
        if token == b"<!--":
            end = raw.find(b"-->", match.end())
            if end < 0:
                return None
            cursor = end + 3
            continue
        if token == b"<?":
            end = raw.find(b"?>", match.end())
            if end < 0:
                return None
            cursor = end + 2
            continue
        return match.start()
    return None


def _opening_tag_end(raw: bytes, tag_start: int, limit: int) -> tuple[int, bool]:
    """Return ``(end_offset_exclusive, is_self_closing)`` for the XML start tag at ``tag_start``."""
    quote = 0
    idx = tag_start
    while idx < limit:
        byte = raw[idx]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in (34, 39):  # '"' or "'"
            quote = byte
        elif byte == 62:  # '>'
            return idx + 1, idx > tag_start and raw[idx - 1] == 47  # '/'
        idx += 1
    return limit, False


def _extract_plist_document(raw: bytes, body_end: int) -> tuple[bytes | None, bool, bool]:
    """Locate and frame the trailing XML plist without copying oversized tails.

    Returns ``(document_bytes_or_none, has_stray_bytes, framing_unsafe_to_delete)``.
    ``document_bytes_or_none`` is sliced only when the framed XML has a genuine
    ``<plist>`` root containing one ``<dict>`` child, has no internal DTD subset
    or entity declarations, and fits within ``MAX_EMLX_PLIST_BYTES``.
    """
    total_len = len(raw)
    pos = _skip_blank(raw, body_end)
    if raw.startswith(_BOM, pos):
        pos = _skip_blank(raw, pos + len(_BOM))
    if pos == total_len:
        return None, False, False

    if _XML_DOC_AT_RE.match(raw, pos) is not None:
        doc_start = pos
        has_leading_junk = False
    else:
        has_leading_junk = True
        found_start = _find_candidate_after_junk(raw, pos)
        if found_start is None:
            return None, True, True
        doc_start = found_start

    import xml.parsers.expat as expat  # Loads XML parser only when an .emlx tail is non-empty.

    mv = memoryview(raw)
    max_end = min(total_len, doc_start + MAX_EMLX_PLIST_BYTES)
    parser = expat.ParserCreate()
    depth = 0
    root_name: str | None = None
    root_children: list[str] = []
    root_self_closing = False
    root_closed = False
    entity_seen = False
    doc_end_rel: int | None = None
    junk_after = False
    syntax_error_code: int | None = None
    oversized = False

    def _start_doctype(
        _name: str, _sysid: str | None, _pubid: str | None, has_internal_subset: int,
    ) -> None:
        nonlocal entity_seen
        # Retain Apple's ordinary external DOCTYPE (never fetched); reject any
        # internal DTD subset so Expat quirks on predefined/undeclared entities
        # can never bypass declaration refusal.
        if has_internal_subset:
            entity_seen = True
            raise _StopXmlScan()

    def _start_element(name: str, _attrs: dict[str, str]) -> None:
        nonlocal depth, root_name, root_self_closing, doc_end_rel
        depth += 1
        if depth == 1:
            root_name = name
            tag_start = doc_start + parser.CurrentByteIndex
            tag_end, is_self_closing = _opening_tag_end(raw, tag_start, max_end)
            if is_self_closing:
                root_self_closing = True
                doc_end_rel = tag_end - doc_start
        elif depth == 2 and len(root_children) < 2:
            root_children.append(name)

    def _end_element(_name: str) -> None:
        nonlocal depth, root_closed, doc_end_rel
        depth -= 1
        if depth == 0:
            root_closed = True
            if not root_self_closing:
                close_start = doc_start + parser.CurrentByteIndex
                gt = raw.find(b">", close_start, max_end)
                if gt >= 0:
                    doc_end_rel = gt + 1 - doc_start

    def _reject_entity(*_args: Any) -> Any:
        nonlocal entity_seen
        entity_seen = True
        raise _StopXmlScan()

    parser.StartDoctypeDeclHandler = _start_doctype
    parser.StartElementHandler = _start_element
    parser.EndElementHandler = _end_element
    parser.EntityDeclHandler = _reject_entity
    parser.UnparsedEntityDeclHandler = _reject_entity
    parser.ExternalEntityRefHandler = _reject_entity

    feed_pos = doc_start
    try:
        while feed_pos < max_end:
            chunk_end = min(feed_pos + _EXPAT_CHUNK_BYTES, max_end)
            parser.Parse(mv[feed_pos:chunk_end], chunk_end == total_len)
            feed_pos = chunk_end
            if root_closed:
                break

        if not root_closed:
            if max_end < total_len:
                oversized = True
        elif feed_pos < total_len:
            # Never feed past max_end. Check whether trailing bytes are pure
            # whitespace, non-XML junk, or trailing XML Misc (comments/PIs).
            trailing_start = doc_start + (doc_end_rel if doc_end_rel is not None else 0)
            in_trailing_misc = _skip_blank(raw, trailing_start) < feed_pos
            if not in_trailing_misc:
                after_ws = _skip_blank(raw, feed_pos)
                if after_ws == total_len:
                    feed_pos = total_len
                elif _MISC_AFTER_RE.match(raw, after_ws) is None:
                    junk_after = True
                    feed_pos = total_len
            if feed_pos < total_len:
                while feed_pos < max_end:
                    chunk_end = min(feed_pos + _EXPAT_CHUNK_BYTES, max_end)
                    parser.Parse(mv[feed_pos:chunk_end], chunk_end == total_len)
                    feed_pos = chunk_end
                if feed_pos < total_len:
                    oversized = True
    except _StopXmlScan:
        pass
    except expat.ExpatError as exc:
        if root_closed:
            junk_after = True
        else:
            syntax_error_code = exc.code
    except Exception:
        return None, has_leading_junk, True

    if entity_seen or oversized:
        has_stray = has_leading_junk or junk_after or _has_trailing_after_last_close(raw, doc_start)
        return None, has_stray, True

    if syntax_error_code is not None or not root_closed or doc_end_rel is None:
        no_elements_code = expat.errors.codes[expat.errors.XML_ERROR_NO_ELEMENTS]
        if (
            root_name is None
            and syntax_error_code is not None
            and syntax_error_code != no_elements_code
            and not raw.startswith((b"<?xml", b"<plist", b"<!DOCTYPE"), doc_start)
        ):
            junk_after = True
        return None, has_leading_junk or junk_after, True

    if doc_end_rel > MAX_EMLX_PLIST_BYTES:
        has_stray = has_leading_junk or junk_after or _has_trailing_after_last_close(raw, doc_start)
        return None, has_stray, True

    has_stray = has_leading_junk or junk_after
    valid_root = root_name == "plist"
    framing_unsafe_to_delete = has_stray or not valid_root
    if not valid_root or root_children != ["dict"]:
        return None, has_stray, framing_unsafe_to_delete
    return raw[doc_start : doc_start + doc_end_rel], has_stray, framing_unsafe_to_delete


def _load_plist(document: bytes | None) -> dict[Any, Any] | None:
    if not document or len(document) > MAX_EMLX_PLIST_BYTES:
        return None
    import plistlib  # Loads an XML parser that no other conversion needs.

    try:
        # XML only: never the binary format. plistlib refuses entity declarations.
        parsed = plistlib.loads(document, fmt=plistlib.FMT_XML)
    except Exception:
        # Untrusted bytes: whatever the parser raises, the message still converts.
        return None
    return parsed if isinstance(parsed, dict) else None


def _allowed_metadata(plist: dict[Any, Any]) -> dict[str, Any]:
    """The four known keys, each only with its expected type; bool is not an integer here."""
    metadata: dict[str, Any] = {}
    flags = plist.get("flags")
    if type(flags) is int and 0 <= flags < 1 << 63:
        metadata["flags_raw"] = flags
        metadata["flags"] = [name for bit, name in _MESSAGE_FLAGS if flags & bit]
    received = plist.get("date-received")
    # The comparison is false for NaN and the infinities, and safe for any int.
    if (
        isinstance(received, (int, float)) and not isinstance(received, bool)
        and _MIN_TIMESTAMP <= received < _MAX_TIMESTAMP_EXCLUSIVE
    ):
        # Not datetime.fromtimestamp(): some platforms refuse dates before 1970.
        try:
            metadata["date_received"] = (_EPOCH + timedelta(seconds=received)).isoformat()
        except OverflowError:
            pass
    for key, name, limit in (
        ("remote-id", "remote_id", MAX_EMLX_REMOTE_ID_CHARS),
        ("original-mailbox", "original_mailbox", MAX_EMLX_MAILBOX_CHARS),
    ):
        value = plist.get(key)
        if isinstance(value, str) and value:
            metadata[name] = value[:limit]
    return metadata
