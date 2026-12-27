"""Attachment helpers for MIME parsing stage."""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import PurePosixPath
from typing import Any

from dead_letter.core.charset_labels import decode_labelled, encode_labelled
from dead_letter.core.types import AttachmentPart, PartDefect

CALENDAR_TYPES = frozenset({"text/calendar", "application/ics"})
# Fixed across operating systems. Unknown MIME types use .bin.
_ATTACHMENT_EXTENSIONS = {
    "application/json": ".json", "application/pdf": ".pdf", "application/rtf": ".rtf",
    "application/zip": ".zip", "application/ics": ".ics", "application/xml": ".xml",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "image/gif": ".gif",
    "image/jpeg": ".jpg", "image/png": ".png", "image/svg+xml": ".svg",
    "image/tiff": ".tif", "image/webp": ".webp", "text/calendar": ".ics",
    "text/csv": ".csv", "text/html": ".html", "text/markdown": ".md",
    "text/plain": ".txt", "text/rtf": ".rtf", "text/vcard": ".vcf",
    "text/x-vcard": ".vcf", "video/mp4": ".mp4",
}


def generated_attachment_name(index: int, content_type: str, disposition: str, content_id: str) -> str:
    inline = disposition == "inline" or (not disposition and content_id)
    prefix = "inline" if inline else "attachment"
    extension = _ATTACHMENT_EXTENSIONS.get(content_type, ".bin")
    return f"{prefix}-{index}{extension}"


# Attached messages: rendered as their own sections, named from their Subject.
FORWARDED_TYPES = frozenset({"message/rfc822", "message/global"})
# Machine-readable reports, kept as attachments and rendered as report sections.
REPORT_TYPES = frozenset({
    "message/delivery-status", "message/global-delivery-status",
    "message/disposition-notification", "message/global-disposition-notification",
    "message/feedback-report",
})
# Names for message/* parts (other than attached messages) and returned headers
# that declare no filename. Every other message/* subtype is a message-part.txt.
_ISOLATED_PART_NAMES = {
    "message/delivery-status": "delivery-status.txt",
    "message/global-delivery-status": "delivery-status.txt",
    "message/disposition-notification": "disposition-notification.txt",
    "message/global-disposition-notification": "disposition-notification.txt",
    "message/feedback-report": "feedback-report.txt",
    "text/rfc822-headers": "original-headers.txt",
    "message/global-headers": "original-headers.txt",
    "message/partial": "message-fragment.txt",
    "message/external-body": "external-body.txt",
}


def is_isolated_type(content_type: str) -> bool:
    """True for a part that never contributes to the body of the message holding it."""
    return content_type.startswith("message/") or content_type == "text/rfc822-headers"


def is_opaque_type(content_type: str) -> bool:
    """True for an isolated part kept only as decoded bytes, never parsed as a message."""
    return is_isolated_type(content_type) and content_type not in FORWARDED_TYPES


def isolated_part_name(content_type: str) -> str:
    """Descriptive name for an opaque part that declares no filename."""
    return _ISOLATED_PART_NAMES.get(content_type, "message-part.txt")


_BASE64_NOISE = re.compile(rb"[^A-Za-z0-9+/]+")
_BASE64_PADDING = re.compile(rb"=+")


def decode_mime_base64(
    payload: bytes | str, *, defects: list[PartDefect] | None = None, part_id: str = "attachment",
) -> bytes:
    """Recover the first MIME segment leniently and concatenate valid padded continuations."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    data = payload.translate(None, b" \t\r\n\v\f")
    try:
        return base64.b64decode(data, validate=True)
    except binascii.Error:
        pass

    # Before the terminator MIME allows non-alphabet characters, and real
    # attachments can omit padding. A padding run after complete quanta also
    # marks the end (e.g. QUJD followed by a line containing only ==).
    start = 0
    first = bytearray()
    padding_runs = _BASE64_PADDING.finditer(data)
    for padding in padding_runs:
        first.extend(_BASE64_NOISE.sub(b"", data[start:padding.start()]))
        start = padding.end()
        remainder = len(first) % 4
        if first and remainder != 1 and padding.end() - padding.start() >= (-remainder % 4):
            break
    else:
        first.extend(_BASE64_NOISE.sub(b"", data[start:]))
        start = len(data)

    first.extend(b"=" * (-len(first) % 4))
    decoded = bytearray(base64.b64decode(first, validate=True))
    # From here require each further segment to be complete and explicitly
    # padded. Stripping punctuation or inventing padding here would turn a
    # signature or other trailing text into attachment bytes.
    for padding in padding_runs:
        stop = padding.end()
        if (stop - start) % 4 or stop - padding.start() > 2:
            break
        try:
            chunk = base64.b64decode(data[start:stop], validate=True)
        except binascii.Error:
            break
        decoded.extend(chunk)
        start = stop
    if start < len(data) and defects is not None:
        defects.append(PartDefect(
            part_id=part_id, code="mime_defect", severity="warning",
            message=f"Attachment {part_id!r} has undecodable data after base64 padding",
        ))
    return bytes(decoded)


# Applied on every platform, following the Windows file naming rules: a MIME
# name must never select a drive, an NTFS alternate data stream or a device.
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
# Characters Windows rejects in names, every control character (C0, DEL, C1),
# line/paragraph separators, bidirectional controls that can disguise an
# extension ("a\u202egnp.exe"), and Unicode Tag characters, which render as
# nothing and can carry invisible text. Joiners, variation selectors and other
# format characters stay. Replaced rather than removed so "ab:c.txt" stays apart
# from "abc.txt".
_UNSAFE_FILENAME_CHARS_RE = re.compile(
    r'[<>:"|?*\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\U000e0000-\U000e007f]'
)
# Default-ignorable invisible characters and non-emoji variation selectors
# that can smuggle hidden text into attachment filenames while rendering blank.
# Keeps ZWJ (U+200D) for emoji sequences, ZWNJ (U+200C) for Persian/Indic text,
# soft hyphen (U+00AD), and emoji presentation selectors (U+FE0E/U+FE0F) after
# non-ASCII base characters.
_HIDDEN_FILENAME_INVISIBLES_RE = re.compile(
    r'[\u034f\u200b\u2060-\u2064\ufe00-\ufe0d\ufeff\U000e0100-\U000e01ef]'
    r'|(?<=[\x00-\x7f])[\ufe0e\ufe0f]+'
)
_RESERVED_DEVICE_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{device}{digit}" for device in ("COM", "LPT") for digit in "0123456789\u00b9\u00b2\u00b3"}
)


def has_reserved_device_stem(name: str) -> bool:
    """Whether Windows reads ``name`` as a device, whatever extensions follow the stem."""
    return name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_DEVICE_STEMS


def _sanitize_attachment_filename(raw_name: object, *, fallback: str = "attachment") -> str:
    """Return a safe basename for a MIME-supplied name, or "" when there is none.

    Keeps the last `/` or `\\` segment, drops a drive prefix, replaces
    `<>:"|?*`, control characters, line/paragraph separators and
    bidirectional controls with `_`, strips leading spaces and
    trailing dots and spaces, and prefixes `_` to a reserved device stem
    (`CON`, `NUL.txt`, `COM1`, ...). A name with nothing usable left
    becomes `fallback`.
    """
    name = str(raw_name or "").strip()
    if not name:
        return ""

    parts = [part for part in re.split(r"[\\/]+", name) if part not in {"", ".", ".."}]
    if not parts:
        return fallback
    name = _DRIVE_PREFIX_RE.sub("", parts[-1])
    name = _HIDDEN_FILENAME_INVISIBLES_RE.sub("", name)
    name = _shorten_filename(_UNSAFE_FILENAME_CHARS_RE.sub("_", name).lstrip(" ").rstrip(". "))
    if not name:
        return fallback
    if has_reserved_device_stem(name):
        # The prefix is the first stem character, so shortening keeps it.
        name = _shorten_filename(f"_{name}")
    return name


def _shorten_filename(name: str) -> str:
    """Cut `name` to at most 240 UTF-8 bytes, keeping its extension where it fits.

    Cuts only at character boundaries; a cut that leaves only dots and spaces
    returns "".
    """
    if len(name.encode("utf-8")) <= 240:
        return name
    path = PurePosixPath(name)
    # Keep at least one complete stem character even if the extension alone
    # exceeds the component budget. The filesystem still has room for -N.
    stem = path.stem.encode("utf-8")
    suffix = path.suffix.encode("utf-8")[:240 - len(path.stem[0].encode("utf-8"))].decode("utf-8", "ignore")
    name = stem[:240 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore") + suffix
    # Shortening can leave a dot or space at the end again.
    return name.rstrip(". ")


def collect_attachment_names(raw_attachments: list[dict[str, Any]]) -> list[str]:
    """Extract non-empty attachment filenames in source order."""
    names: list[str] = []
    for part in raw_attachments:
        name = _sanitize_attachment_filename(part.get("filename"))
        if name:
            names.append(name)
    return names


def collect_inline_cid_map(raw_attachments: list[dict[str, Any]]) -> dict[str, str]:
    """Build CID -> filename mapping for inline attachments."""
    mapping: dict[str, str] = {}
    for part in raw_attachments:
        filename = _sanitize_attachment_filename(part.get("filename"))
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        if filename and content_id:
            mapping[content_id] = filename
    return mapping


# RFC 2045 token characters: US-ASCII except SPACE, CTLs and tspecials.
_MIME_TOKEN = r"[!#$%&'*+\-.^_`{|}~0-9A-Za-z]+"
_INLINE_MEDIA_TYPE_RE = re.compile(rf"{_MIME_TOKEN}/{_MIME_TOKEN}")


def collect_inline_cid_data_uris(raw_attachments: list[dict[str, Any]]) -> dict[str, str]:
    """Build CID -> data URI mapping for inline attachments with base64 payloads.

    The URI is written from the decoded bytes, re-encoded as canonical base64,
    and a bare ``type/subtype`` of RFC 2045 token characters: nothing of the
    part's transfer-encoded text reaches the Markdown. A part whose type has
    other characters or whose payload does not decode is not embedded.
    """
    mapping: dict[str, str] = {}
    for part in raw_attachments:
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        content_type = str(part.get("mail_content_type") or "").strip().lower()
        transfer_encoding = str(part.get("content_transfer_encoding") or "").strip().lower()

        if not content_id or _INLINE_MEDIA_TYPE_RE.fullmatch(content_type) is None:
            continue
        if transfer_encoding != "base64":
            continue
        # Decode as collect_attachment_parts does, so the embedded image holds
        # the same bytes a bundle would write.
        try:
            decoded = decode_mime_base64(str(part.get("payload") or ""))
        except ValueError:
            continue
        if not decoded:
            continue

        mapping[content_id] = f"data:{content_type};base64,{base64.b64encode(decoded).decode('ascii')}"

    return mapping


def collect_attachment_parts(
    raw_attachments: list[dict[str, Any]], *, defects: list[PartDefect] | None = None,
) -> list[AttachmentPart]:
    """Decode raw attachment payloads for bundle-writing workflows."""
    parts: list[AttachmentPart] = []

    for part in raw_attachments:
        filename = _sanitize_attachment_filename(part.get("filename"))
        # An explicitly empty payload is a valid zero-byte attachment.
        # Metadata-only entries still must not invent an attachment file.
        raw_payload = part.get("payload")
        if not filename:
            continue

        transfer_encoding = str(part.get("content_transfer_encoding") or "").strip().lower()
        charset = str(part.get("charset") or "utf-8").strip() or "utf-8"

        decoded = None
        if raw_payload is not None:
            if transfer_encoding == "base64":
                try:
                    decoded = decode_mime_base64(str(raw_payload), defects=defects, part_id=filename)
                except Exception:
                    # A decoder failure is local to this attachment. Isolated
                    # MBOX workers also observe allocation failures at raise time.
                    pass
            else:
                decoded = encode_labelled(str(raw_payload), charset)
        if decoded is None:
            if defects is not None:
                defects.append(PartDefect(
                    part_id=filename, code="mime_defect", severity="warning",
                    message=f"Attachment {filename!r} has no decodable payload",
                ))
            continue

        parts.append(
            AttachmentPart(
                filename=filename,
                content_type=str(part.get("mail_content_type") or "").strip().lower(),
                payload=decoded,
                content_id=str(part.get("content-id") or "").strip().strip("<>") or None,
                disposition=str(part.get("content-disposition") or "").strip().lower() or "attachment",
            )
        )

    return parts


def extract_calendar_parts(raw_attachments: list[dict[str, Any]]) -> list[str]:
    """Decode calendar attachment payloads with each part's declared charset.

    RFC 5545 makes UTF-8 the default and requires the MIME ``charset``
    parameter for any other charset. A missing, unknown or non-text charset
    decodes as UTF-8 with replacement characters.
    """
    parts: list[str] = []
    for part in raw_attachments:
        content_type = str(part.get("mail_content_type") or "").lower()
        if content_type not in CALENDAR_TYPES:
            continue

        payload = str(part.get("payload") or "")
        transfer_encoding = str(part.get("content_transfer_encoding") or "").lower()

        if transfer_encoding == "base64":
            try:
                data = decode_mime_base64(payload)
            except Exception:
                continue
            charset = str(part.get("charset") or "utf-8").strip() or "utf-8"
            parts.append(decode_labelled(data, charset))
            continue

        if payload:
            parts.append(payload)

    return parts
