"""Apple Mail ``.emlx`` unwrapping: a byte count line, the message, then an XML plist.

Pure bytes in, bytes out: nothing here opens a file. Everything in the input,
the byte count and the plist included, is untrusted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dead_letter.core.types import PartDefect

MAX_EMLX_LENGTH_LINE_BYTES = 32  # The line break included.
MAX_EMLX_PLIST_BYTES = 1_048_576
MAX_EMLX_REMOTE_ID_CHARS = 512
MAX_EMLX_MAILBOX_CHARS = 1024

_BLANK = b" \t\r\n"
_BOM = b"\xef\xbb\xbf"
_PLIST_END = b"</plist>"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The first and last whole second of the years 0001 to 9999.
_MIN_TIMESTAMP, _MAX_TIMESTAMP = -62_135_596_800, 253_402_300_799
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
}


class EmlxFormatError(ValueError):
    """An ``.emlx`` file whose message cannot be located. The text is fixed: it never quotes input."""

    def __init__(self, code: str) -> None:
        super().__init__(_ERROR_MESSAGES[code])
        self.code = code


@dataclass(frozen=True, slots=True)
class EmlxUnwrapResult:
    """The RFC 5322 message of an ``.emlx`` file and the allowlisted facts of its plist."""

    message_bytes: bytes
    metadata: dict[str, Any]
    defects: tuple[PartDefect, ...]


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
    plist_bytes, has_stray_bytes = _plist_document(raw[body_end:])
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
    return EmlxUnwrapResult(raw[body_start:body_end], metadata, tuple(defects))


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


def _plist_document(tail: bytes) -> tuple[bytes, bool]:
    """The plist after the message (empty if there is none), and whether other bytes surround it."""
    tail = tail.lstrip(_BLANK).removeprefix(_BOM).lstrip(_BLANK)
    starts = [index for marker in (b"<?xml", b"<plist") if (index := tail.find(marker)) >= 0]
    if not starts:
        return b"", bool(tail)
    start = min(starts)
    end = tail.find(_PLIST_END, start)
    if end < 0:
        return tail[start:], start > 0
    end += len(_PLIST_END)
    return tail[start:end], start > 0 or bool(tail[end:].strip(_BLANK))


def _load_plist(document: bytes) -> dict[Any, Any] | None:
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
        and _MIN_TIMESTAMP <= received <= _MAX_TIMESTAMP
    ):
        # Not datetime.fromtimestamp(): some platforms refuse dates before 1970.
        metadata["date_received"] = (_EPOCH + timedelta(seconds=received)).isoformat()
    for key, name, limit in (
        ("remote-id", "remote_id", MAX_EMLX_REMOTE_ID_CHARS),
        ("original-mailbox", "original_mailbox", MAX_EMLX_MAILBOX_CHARS),
    ):
        value = plist.get(key)
        if isinstance(value, str) and value:
            metadata[name] = value[:limit]
    return metadata
