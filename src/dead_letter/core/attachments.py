"""Attachment helpers for MIME parsing stage."""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import PurePosixPath
from typing import Any

from dead_letter.core.types import AttachmentPart, PartDefect

CALENDAR_TYPES = frozenset({"text/calendar", "application/ics"})
# Fixed across operating systems. Unknown MIME types use .bin.
_ATTACHMENT_EXTENSIONS = {
    "application/json": ".json", "application/pdf": ".pdf", "application/rtf": ".rtf",
    "application/zip": ".zip", "application/ics": ".ics", "application/xml": ".xml",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "image/gif": ".gif",
    "image/jpeg": ".jpg", "image/png": ".png", "image/svg+xml": ".svg",
    "image/tiff": ".tif", "image/webp": ".webp", "text/calendar": ".ics",
    "text/csv": ".csv", "text/html": ".html", "text/plain": ".txt",
    "text/rtf": ".rtf", "text/vcard": ".vcf", "video/mp4": ".mp4",
}


def generated_attachment_name(index: int, content_type: str, disposition: str, content_id: str) -> str:
    inline = disposition == "inline" or (not disposition and content_id)
    prefix = "inline" if inline else "attachment"
    extension = _ATTACHMENT_EXTENSIONS.get(content_type, ".bin")
    return f"{prefix}-{index}{extension}"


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


def _sanitize_attachment_filename(raw_name: object, *, fallback: str = "attachment") -> str:
    name = str(raw_name or "").strip().replace("\x00", "")
    if not name:
        return ""

    parts = [part for part in re.split(r"[\\/]+", name) if part not in {"", ".", ".."}]
    if not parts:
        return fallback
    basename = parts[-1]
    if len(basename.encode("utf-8")) <= 240:
        return basename
    path = PurePosixPath(basename)
    # Keep at least one complete stem character even if the extension alone
    # exceeds the component budget. The filesystem still has room for -N.
    stem = path.stem.encode("utf-8")
    suffix = path.suffix.encode("utf-8")[:240 - len(path.stem[0].encode("utf-8"))].decode("utf-8", "ignore")
    return stem[:240 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore") + suffix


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


def collect_inline_cid_data_uris(raw_attachments: list[dict[str, Any]]) -> dict[str, str]:
    """Build CID -> data URI mapping for inline attachments with base64 payloads."""
    mapping: dict[str, str] = {}
    for part in raw_attachments:
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        content_type = str(part.get("mail_content_type") or "").strip().lower()
        # MIME folds base64 across lines; Markdown destinations cannot contain
        # that whitespace. Encode the same bytes the bundle would write.
        payload = "".join(str(part.get("payload") or "").split())
        transfer_encoding = str(part.get("content_transfer_encoding") or "").strip().lower()

        if not content_id or not content_type or not payload:
            continue
        if transfer_encoding != "base64":
            continue

        try:
            decoded = decode_mime_base64(payload)
        except binascii.Error:
            continue
        canonical = base64.b64encode(decoded).decode("ascii")
        mapping[content_id] = f"data:{content_type};base64,{canonical}"

    return mapping


def _encode_payload_with_fallback(payload: str, charset: str) -> bytes:
    try:
        return payload.encode(charset, errors="replace")
    # LookupError: unknown or non-text codec. UnicodeError: a codec that rejects
    # the "replace" handler (idna) or refuses all input (undefined).
    except (LookupError, UnicodeError):
        return payload.encode("utf-8", errors="replace")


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
                decoded = _encode_payload_with_fallback(str(raw_payload), charset)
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
    """Decode calendar attachment payloads as UTF-8 strings."""
    parts: list[str] = []
    for part in raw_attachments:
        content_type = str(part.get("mail_content_type") or "").lower()
        if content_type not in CALENDAR_TYPES:
            continue

        payload = str(part.get("payload") or "")
        transfer_encoding = str(part.get("content_transfer_encoding") or "").lower()

        if transfer_encoding == "base64":
            try:
                decoded = decode_mime_base64(payload).decode("utf-8", errors="replace")
            except Exception:
                continue
            parts.append(decoded)
            continue

        if payload:
            parts.append(payload)

    return parts
