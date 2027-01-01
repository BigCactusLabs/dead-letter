"""Attachment helpers for MIME parsing stage."""

from __future__ import annotations

import base64
import binascii
import codecs
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from dead_letter.core.calendar import MAX_CALENDAR_PARSE_BYTES, unfold_calendar_bytes
from dead_letter.core.charset_labels import decode_labelled, encode_labelled, is_not_charset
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
    "application/pkcs7-mime": ".p7m", "application/x-pkcs7-mime": ".p7m",
    "application/pkcs7-signature": ".p7s", "application/x-pkcs7-signature": ".p7s",
    "application/pgp-signature": ".asc", "text/x-amp-html": ".amp.html",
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


# Outlook containers. Only the bytes decide whether a part is one, see ``_tnef``.
TNEF_TYPES = frozenset({"application/ms-tnef", "application/vnd.ms-tnef"})
TNEF_SIGNATURE = b"\x78\x9f\x3e\x22"


def may_be_tnef(content_type: str, filename: str) -> bool:
    """Whether the type or the name of a part makes it worth looking for a TNEF signature in it."""
    name = filename.lower()
    return content_type in TNEF_TYPES or name in {"winmail.dat", "win.dat"} or name.endswith(".tnef")


def is_tnef_entry(part: Mapping[str, Any]) -> bool:
    """``may_be_tnef`` for an entry of the attachment inventory."""
    content_type = str(part.get("mail_content_type") or "").strip().lower()
    return not is_isolated_type(content_type) and may_be_tnef(
        content_type, _sanitize_attachment_filename(part.get("filename")),
    )


_BASE64_NOISE = re.compile(rb"[^A-Za-z0-9+/]+")
_BASE64_PADDING = re.compile(rb"=+")
_BASE64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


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


def collect_ambiguous_inline_cids(
    raw_attachments: list[dict[str, Any]],
    *,
    extra_content_ids: Sequence[str] = (),
) -> frozenset[str]:
    """Return same-scope Content-IDs declared by more than one outer MIME part."""
    cid_counts: Counter[str] = Counter()
    for part in raw_attachments:
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        if content_id:
            cid_counts[content_id] += 1
    for raw_cid in extra_content_ids:
        content_id = str(raw_cid or "").strip().strip("<>")
        if content_id:
            cid_counts[content_id] += 1
    return frozenset(cid for cid, count in cid_counts.items() if count > 1)


def collect_inline_cid_map(
    raw_attachments: list[dict[str, Any]],
    *,
    extra_content_ids: Sequence[str] = (),
) -> dict[str, str]:
    """Build CID -> filename mapping for unambiguous inline attachments."""
    duplicate_cids = collect_ambiguous_inline_cids(
        raw_attachments,
        extra_content_ids=extra_content_ids,
    )
    mapping: dict[str, str] = {}
    for part in raw_attachments:
        filename = _sanitize_attachment_filename(part.get("filename"))
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        if filename and content_id and content_id not in duplicate_cids:
            mapping[content_id] = filename
    return mapping


# Explicit allowlist of raster image types permitted in inline ``data:`` URIs.
# Active/scriptable media types (such as ``image/svg+xml``, ``text/html``, or
# ``application/*``) and non-raster types are never embedded as data URIs.
EMBEDDABLE_INLINE_IMAGE_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
})
# Per-image and per-message inline data URI embedding budgets.
# Byte caps count decoded image bytes; occurrence and repeat caps bound
# repeated-reference expansion across rendered ``img`` and ``a`` targets.
MAX_INLINE_IMAGE_BYTES = 2 * 1024 * 1024
MAX_EMBEDDED_INLINE_IMAGE_BYTES = 4 * 1024 * 1024
MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES = 64
MAX_EMBEDDED_INLINE_IMAGE_REPEATS = 16


def _matches_raster_magic(content_type: str, data: bytes) -> bool:
    """Return True when leading bytes match the declared allowlisted raster type.

    Checks header-signature consistency only; this stops crude media-type
    spoofing (such as SVG or HTML labelled ``image/png``) without claiming to
    decode or prove safety of the full image stream.
    """
    if content_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if content_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if content_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


# Base64 characters holding the 12 leading bytes the longest raster signature needs.
_RASTER_MAGIC_BASE64_CHARS = 16


def _decode_inline_base64_bounded(
    payload: str, *, content_type: str, max_image_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Return ``(decoded, None)`` for an eligible image, else ``(None, skip_reason)``."""
    try:
        data = payload.encode("utf-8").translate(None, b" \t\r\n\v\f")
        reason = _strict_base64_skip_reason(data, content_type, max_image_bytes)
        if reason is not None:
            return None, reason
        decoded = decode_mime_base64(data)
    except ValueError:
        return None, "undecodable_payload"
    reason = _inline_image_skip_reason(content_type, decoded, len(decoded), max_image_bytes)
    return (decoded, None) if reason is None else (None, reason)


def _strict_base64_skip_reason(data: bytes, content_type: str, max_image_bytes: int) -> str | None:
    """Why whitespace-free base64 is not embedded, if known without decoding it in full.

    Only strictly valid base64 has an exact decoded length and reliable leading
    bytes. Anything else returns None and needs the lenient decode: how much of
    it is image data is unknown up front. So does an image that looks eligible,
    whose full decode validates it anyway; only a rejection scans every byte here.
    """
    if not data or len(data) % 4:
        return None
    try:
        leading = base64.b64decode(data[:_RASTER_MAGIC_BASE64_CHARS], validate=True)
    except binascii.Error:
        return None
    padding = b"=" * data[-2:].count(b"=")
    decoded_size = len(data) // 4 * 3 - len(padding)
    reason = _inline_image_skip_reason(content_type, leading, decoded_size, max_image_bytes)
    if reason is None:
        return None
    # Strict: alphabet bytes, then at most two "=" completing the last quantum.
    strict = data.endswith(padding) and data.translate(None, _BASE64_ALPHABET) == padding
    return reason if strict else None


def _inline_image_skip_reason(
    content_type: str, leading: bytes, decoded_size: int, max_image_bytes: int,
) -> str | None:
    """Classify an image from its leading bytes and decoded size; magic precedes size."""
    if not decoded_size:
        return "undecodable_payload"
    if not _matches_raster_magic(content_type, leading):
        return "magic_byte_mismatch"
    if decoded_size > max_image_bytes:
        return "size_limit_exceeded"
    return None


def collect_inline_cid_data_uris_with_skips(
    raw_attachments: list[dict[str, Any]],
    *,
    max_image_bytes: int = MAX_INLINE_IMAGE_BYTES,
    extra_content_ids: Sequence[str] = (),
    decoded_payloads: Mapping[int, bytes] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build CID -> data URI and CID -> skip-reason mappings for inline parts.

    Only base64 parts whose bare ``type/subtype`` is in
    ``EMBEDDABLE_INLINE_IMAGE_TYPES``, whose decoded bytes match the declared
    raster type's leading magic bytes, and whose decoded size is at most
    ``max_image_bytes`` are embedded. The URI is written from the decoded
    bytes, re-encoded as canonical base64, and the bare lowercased media type:
    nothing of the part's transfer-encoded text reaches the Markdown. Rejected
    parts are recorded in the skip map with a fixed reason label.

    ``decoded_payloads`` holds already decoded base64 payloads by ``id()`` of
    their entry in ``raw_attachments``; the other parts are decoded here.
    """
    mapping: dict[str, str] = {}
    skipped: dict[str, str] = {}
    duplicate_cids = collect_ambiguous_inline_cids(
        raw_attachments,
        extra_content_ids=extra_content_ids,
    )
    for part in raw_attachments:
        content_id = str(part.get("content-id") or "").strip().strip("<>")
        if not content_id:
            continue
        if content_id in duplicate_cids:
            skipped[content_id] = "ambiguous_content_id"
            continue
        content_type = str(part.get("mail_content_type") or "").strip().lower()
        transfer_encoding = str(part.get("content_transfer_encoding") or "").strip().lower()

        if content_type not in EMBEDDABLE_INLINE_IMAGE_TYPES:
            skipped[content_id] = "disallowed_media_type"
            continue
        if transfer_encoding != "base64":
            skipped[content_id] = "non_base64_payload"
            continue
        # Decode as collect_attachment_parts does, so the embedded image holds
        # the same bytes a bundle would write.
        decoded = decoded_payloads.get(id(part)) if decoded_payloads is not None else None
        if decoded is not None:
            reason = _inline_image_skip_reason(content_type, decoded, len(decoded), max_image_bytes)
        else:
            decoded, reason = _decode_inline_base64_bounded(
                str(part.get("payload") or ""),
                content_type=content_type,
                max_image_bytes=max_image_bytes,
            )
        if decoded is None or reason is not None:
            skipped[content_id] = reason or "undecodable_payload"
            continue

        mapping[content_id] = f"data:{content_type};base64,{base64.b64encode(decoded).decode('ascii')}"

    for raw_cid in extra_content_ids:
        content_id = str(raw_cid or "").strip().strip("<>")
        if not content_id:
            continue
        if content_id in duplicate_cids:
            skipped[content_id] = "ambiguous_content_id"
        elif content_id not in mapping and content_id not in skipped:
            skipped[content_id] = "disallowed_media_type"

    return mapping, skipped


def collect_inline_cid_data_uris(
    raw_attachments: list[dict[str, Any]],
    *,
    max_image_bytes: int = MAX_INLINE_IMAGE_BYTES,
) -> dict[str, str]:
    """Build CID -> data URI mapping for eligible inline raster attachments."""
    mapping, _skipped = collect_inline_cid_data_uris_with_skips(
        raw_attachments,
        max_image_bytes=max_image_bytes,
    )
    return mapping


def collect_attachment_parts(
    raw_attachments: list[dict[str, Any]],
    *,
    defects: list[PartDefect] | None = None,
    base64_parts: dict[int, AttachmentPart] | None = None,
    slot_kinds: list[str] | None = None,
    content_types: Collection[str] | None = None,
) -> list[AttachmentPart]:
    """Decode raw attachment payloads for bundle-writing workflows.

    ``base64_parts``, when given, receives each returned part that was decoded
    from base64 to at least one byte, by ``id()`` of its ``raw_attachments``
    entry. It holds parts, not bytes, because the caller may still replace a
    stub marker payload. ``slot_kinds``, when given, receives ``"part"`` or
    ``"damaged"`` for each entry with a name. With ``content_types``, an entry of any
    other type is not decoded: it gives no part and no defect, and is ``"skipped"``.
    """
    parts: list[AttachmentPart] = []

    for part in raw_attachments:
        filename = _sanitize_attachment_filename(part.get("filename"))
        # An explicitly empty payload is a valid zero-byte attachment.
        # Metadata-only entries still must not invent an attachment file.
        raw_payload = part.get("payload")
        if not filename:
            continue
        content_type = str(part.get("mail_content_type") or "").strip().lower()
        if content_types is not None and content_type not in content_types:
            if slot_kinds is not None:
                slot_kinds.append("skipped")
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
        if slot_kinds is not None:
            slot_kinds.append("damaged" if decoded is None else "part")
        if decoded is None:
            if defects is not None:
                defects.append(PartDefect(
                    part_id=filename, code="mime_defect", severity="warning",
                    message=f"Attachment {filename!r} has no decodable payload",
                ))
            continue

        attachment_part = AttachmentPart(
            filename=filename,
            content_type=content_type,
            payload=decoded,
            content_id=str(part.get("content-id") or "").strip().strip("<>") or None,
            disposition=str(part.get("content-disposition") or "").strip().lower() or "attachment",
            from_attached_message=bool(part.get("_from_attached_message")),
            embedded_depth=part.get("_embedded_depth", 0),
        )
        parts.append(attachment_part)
        if base64_parts is not None and transfer_encoding == "base64" and decoded:
            base64_parts[id(part)] = attachment_part

    return parts


# Charsets in which every ASCII byte is that ASCII character, also inside text:
# the single-byte ones and the East Asian ones whose trail bytes are never a
# line break, a space or a tab. UTF-16, UTF-32 and EBCDIC are not among them.
_ASCII_COMPATIBLE_RE = re.compile(
    r"ascii|utf-8(?:-sig)?|iso8859-\d+|cp(?:125\d|874|932|949|950)|koi8-[rtu]|mac-\w+|tis-620"
    r"|gb(?:2312|k|18030)|big5(?:hkscs)?|euc_\w+|shift_jis\w*|johab"
)


def _is_ascii_compatible(label: str) -> bool:
    """Whether text with this label can be split into lines before it is decoded.

    A label that names no charset counts: its text is read as UTF-8.
    """
    if is_not_charset(label):
        return True
    try:
        # bytes.decode() refuses the same codecs that are not for text.
        b"".decode(label)
        name = codecs.lookup(label).name
    except (LookupError, ValueError):
        return True
    return _ASCII_COMPATIBLE_RE.fullmatch(name) is not None


def _is_own_calendar(part: dict[str, Any]) -> bool:
    """Whether a part is a calendar of the message itself, not of a message attached to it."""
    return (
        str(part.get("mail_content_type") or "").lower() in CALENDAR_TYPES
        and not part.get("_from_attached_message")
    )


def _calendar_bytes(part: dict[str, Any]) -> bytes | None:
    """The MIME-decoded bytes of a calendar part, or ``None`` when they cannot be decoded."""
    payload = str(part.get("payload") or "")
    if str(part.get("content_transfer_encoding") or "").lower() != "base64":
        return encode_labelled(payload, _part_charset_label(part))
    try:
        return decode_mime_base64(payload)
    except Exception:
        return None


def _part_charset_label(part: dict[str, Any]) -> str:
    return str(part.get("charset") or "utf-8").strip() or "utf-8"


def decode_calendar_bytes(data: bytes, charset: str) -> str:
    """The text of a calendar in its declared charset, unfolded before decoding where that is possible."""
    if _is_ascii_compatible(charset):
        data = unfold_calendar_bytes(data)
    return decode_labelled(data, charset)


def extract_calendar_parts(raw_attachments: list[dict[str, Any]]) -> list[str]:
    """Decode calendar attachment payloads with each part's declared charset.

    RFC 5545 makes UTF-8 the default and requires the MIME ``charset``
    parameter for any other charset. A missing, unknown or non-text charset
    decodes as UTF-8 with replacement characters. Folded lines are joined
    first, because a fold can split the bytes of one character; in UTF-16 and
    other charsets whose line breaks are not ASCII bytes the calendar parser
    joins them after decoding.

    Calendars of attached messages are not read. A part with more than
    ``MAX_CALENDAR_PARSE_BYTES`` MIME-decoded bytes is left out, and counted by
    ``count_oversized_calendar_parts``: unfolding and decoding can both make the
    text smaller than the part is.
    """
    parts: list[str] = []
    for part in raw_attachments:
        if not _is_own_calendar(part):
            continue
        data = _calendar_bytes(part)
        if data is None or len(data) > MAX_CALENDAR_PARSE_BYTES:
            continue
        if str(part.get("content_transfer_encoding") or "").lower() == "base64":
            parts.append(decode_calendar_bytes(data, _part_charset_label(part)))
        elif data:
            parts.append(str(part["payload"]))
    return parts


def count_oversized_calendar_parts(raw_attachments: list[dict[str, Any]]) -> int:
    """How many calendar parts ``extract_calendar_parts`` leaves out for their decoded size."""
    count = 0
    for part in raw_attachments:
        if not _is_own_calendar(part):
            continue
        payload = str(part.get("payload") or "")
        # Base64 text is longer than its decoded bytes, so a short base64 payload
        # never exceeds the cap. Text codecs such as unicode_escape can expand
        # past 8 bytes per character, so measure non-base64 payloads directly.
        if (
            str(part.get("content_transfer_encoding") or "").lower() == "base64"
            and len(payload) <= MAX_CALENDAR_PARSE_BYTES
        ):
            continue
        data = _calendar_bytes(part)
        count += data is not None and len(data) > MAX_CALENDAR_PARSE_BYTES
    return count
