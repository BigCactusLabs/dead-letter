"""Attachment helpers for MIME parsing stage."""

from __future__ import annotations

import base64
import re
from typing import Any

from dead_letter.core.types import AttachmentPart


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
_RESERVED_DEVICE_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{device}{digit}" for device in ("COM", "LPT") for digit in "0123456789\u00b9\u00b2\u00b3"}
)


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
    name = _UNSAFE_FILENAME_CHARS_RE.sub("_", name).lstrip(" ").rstrip(". ")
    if not name:
        return fallback
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_DEVICE_STEMS:
        name = f"_{name}"
    return name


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
            decoded = base64.b64decode(str(part.get("payload") or ""))
        except ValueError:
            continue
        if not decoded:
            continue

        mapping[content_id] = f"data:{content_type};base64,{base64.b64encode(decoded).decode('ascii')}"

    return mapping


def _encode_payload_with_fallback(payload: str, charset: str) -> bytes:
    try:
        return payload.encode(charset, errors="replace")
    # LookupError: unknown or non-text codec. UnicodeError: a codec that rejects
    # the "replace" handler (idna) or refuses all input (undefined).
    except (LookupError, UnicodeError):
        return payload.encode("utf-8", errors="replace")


def collect_attachment_parts(raw_attachments: list[dict[str, Any]]) -> list[AttachmentPart]:
    """Decode raw attachment payloads for bundle-writing workflows."""
    parts: list[AttachmentPart] = []

    for part in raw_attachments:
        filename = _sanitize_attachment_filename(part.get("filename"))
        # An explicitly empty payload is a valid zero-byte attachment.
        # Metadata-only entries still must not invent an attachment file.
        raw_payload = part.get("payload")
        if not filename or raw_payload is None:
            continue
        payload = str(raw_payload)

        transfer_encoding = str(part.get("content_transfer_encoding") or "").strip().lower()
        charset = str(part.get("charset") or "utf-8").strip() or "utf-8"

        if transfer_encoding == "base64":
            try:
                decoded = base64.b64decode(payload)
            except Exception:
                continue
        else:
            decoded = _encode_payload_with_fallback(payload, charset)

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
    """Decode text/calendar attachment payloads as UTF-8 strings."""
    parts: list[str] = []
    for part in raw_attachments:
        content_type = str(part.get("mail_content_type") or "").lower()
        if "text/calendar" not in content_type:
            continue

        payload = str(part.get("payload") or "")
        transfer_encoding = str(part.get("content_transfer_encoding") or "").lower()

        if transfer_encoding == "base64":
            try:
                decoded = base64.b64decode(payload).decode("utf-8", errors="replace")
            except Exception:
                continue
            parts.append(decoded)
            continue

        if payload:
            parts.append(payload)

    return parts
