"""MIME parsing stage for .eml inputs."""

from __future__ import annotations

import base64
import binascii
import errno
import html
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import quopri
from email import policy
from email.message import Message
from email.parser import BytesParser
from pathlib import Path
from typing import Any, BinaryIO

import mailparser
from mailparser.exceptions import MailParserRecursionError

from dead_letter.core._html_parser import parse_html
from dead_letter.core.attachments import (
    collect_attachment_parts,
    collect_attachment_names,
    collect_inline_cid_data_uris,
    collect_inline_cid_map,
    extract_calendar_parts,
)
from dead_letter.core.header_parser import parse_date, parse_subject
from dead_letter.core.mime_selection import build_mime_model, select_body_candidate
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.types import ParsedEmail, PartDefect

_MAX_EMBEDDED_MESSAGE_SLUG_LENGTH = 100
# Attached messages parsed for rendering: at most this many per message, and
# this many levels of an attached message inside an attached message. Each
# level reparses the bytes below it, so the depth bounds the total parse work.
MAX_EMBEDDED_MESSAGES = 16
MAX_EMBEDDED_MESSAGE_DEPTH = 3
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SYMLINK_NOFOLLOW_ERRNOS = frozenset(
    code
    for name in ("ELOOP", "EMLINK", "EFTYPE")
    if (code := getattr(errno, name, None)) is not None
)
_SOURCE_OPEN_FLAGS = (
    os.O_RDONLY
    | _O_NONBLOCK
    | getattr(os, "O_NOCTTY", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)


class NotRegularFileError(OSError):
    """The opened source is a FIFO, device, directory or other non-regular file."""


class CandidateChangedError(OSError):
    """The candidate path changed, escaped, or lost verifiable identity before probing."""


APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"


@contextmanager
def _open_regular_file(
    path: str | Path,
    *,
    nofollow: bool = False,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """Open ``path`` once; yield a binary reader and its ``fstat`` for a regular file.

    The open is nonblocking, so a FIFO or device named like a source returns at
    once and is rejected from the descriptor's own type before any read. A
    regular file is yielded in blocking mode. Callers check identity and read
    through this same descriptor, never through the path again.
    """
    flags = _SOURCE_OPEN_FLAGS | (_O_NOFOLLOW if nofollow else 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise NotRegularFileError(f"Expected a regular file: {path}")
        if _O_NONBLOCK:
            os.set_blocking(descriptor, True)
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with handle:
        yield handle, opened


def is_appledouble_sidecar(path: Path) -> bool:
    """Return True when a resolved regular file starts with the AppleDouble magic.

    Callers should check for a ``._`` filename first to avoid opening ordinary
    mail unnecessarily. Opens nonblocking (with ``O_NOFOLLOW`` where available)
    to reject FIFOs/devices and symlinks, raises ``CandidateChangedError`` if
    the path changes or loses verifiable identity, and lets
    ``FileNotFoundError`` propagate if the entry disappears.
    """
    listed = path.lstat()
    if stat.S_ISLNK(listed.st_mode):
        raise CandidateChangedError(f"Candidate changed before reading its header: {path}")
    if not stat.S_ISREG(listed.st_mode):
        raise NotRegularFileError(f"Expected a regular file: {path}")
    try:
        with _open_regular_file(path, nofollow=True) as (handle, opened):
            try:
                resolved = path.resolve(strict=True)
            except RuntimeError as exc:
                raise CandidateChangedError(
                    f"Candidate changed before reading its header: {path}"
                ) from exc
            if not (
                opened.st_ino != 0
                and os.path.samestat(listed, opened)
                and resolved == path
            ):
                raise CandidateChangedError(
                    f"Candidate changed before reading its header: {path}"
                )
            return handle.read(4) == APPLEDOUBLE_MAGIC
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
            raise CandidateChangedError(
                f"Candidate changed before reading its header: {path}"
            ) from exc
        raise


def _normalize_header_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, tuple):
                parts.append(" ".join(str(v) for v in item if v))
            else:
                parts.append(str(item))
        return ", ".join(part for part in parts if part)
    return str(value)


def _normalize_headers(raw_headers: dict[str, Any]) -> dict[str, str]:
    return {str(k): _normalize_header_value(v) for k, v in raw_headers.items()}


def _resolve_sender(parsed: mailparser.MailParser) -> str:
    if parsed.from_:
        display, address = parsed.from_[0]
        if address:
            return address
        if display:
            return display
    return "unknown"


def _extract_part_defects(parsed: mailparser.MailParser) -> list[PartDefect]:
    defects: list[PartDefect] = []
    for defect in getattr(parsed, "defects", []) or []:
        defects.append(
            PartDefect(
                part_id="root",
                code="mime_defect",
                message=str(defect),
                severity="warning",
            )
        )
    return defects


def _attachment_parser_disagreement_defect(
    *,
    mailparser_count: int,
    stdlib_count: int,
) -> PartDefect:
    return PartDefect(
        part_id="root",
        code="attachment_parser_disagreement",
        message=(
            "mailparser extracted fewer named attachments than stdlib parser "
            f"(mailparser={mailparser_count}, stdlib={stdlib_count}); using stdlib attachments"
        ),
        severity="warning",
    )


@dataclass(slots=True)
class _StdlibAttachmentCandidate:
    part: Message
    filename: str
    content_id: str
    disposition: str


def _collect_stdlib_attachment_candidates(message: Message) -> list[_StdlibAttachmentCandidate]:
    candidates: list[_StdlibAttachmentCandidate] = []
    for part in message.walk():
        if part.is_multipart():
            continue

        filename = str(part.get_filename() or "").strip()
        content_id = str(part.get("Content-ID") or "").strip().strip("<>")
        disposition = str(part.get_content_disposition() or "").strip().lower()

        if disposition != "attachment" and not filename and not content_id:
            continue

        candidates.append(
            _StdlibAttachmentCandidate(
                part=part,
                filename=filename,
                content_id=content_id,
                disposition=disposition,
            )
        )
    return candidates


def _encode_stdlib_part_payload(part: Message, *, charset: str) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw_payload = part.get_payload()
        if isinstance(raw_payload, bytes):
            payload = raw_payload
        elif isinstance(raw_payload, str):
            try:
                payload = raw_payload.encode(charset, errors="replace")
            except (LookupError, UnicodeError):
                payload = raw_payload.encode("utf-8", errors="replace")
        else:
            payload = b""

    if not isinstance(payload, bytes):
        payload = b""

    # Keep empty attachments: zero bytes is a valid payload, not absence.
    return base64.b64encode(payload).decode("ascii")


def _materialize_stdlib_attachments(
    candidates: list[_StdlibAttachmentCandidate],
    *,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
    include_calendar_parts: bool = True,
) -> list[dict[str, Any]]:
    extracted: list[dict[str, Any]] = []
    for candidate in candidates:
        part = candidate.part
        mail_content_type = str(part.get_content_type() or "").strip().lower()
        charset = str(part.get_content_charset() or "utf-8").strip() or "utf-8"
        needs_payload = (
            include_attachment_payloads
            or (include_inline_data_uris and bool(candidate.content_id))
            or (include_calendar_parts and "text/calendar" in mail_content_type)
        )
        encoded_payload = (
            _encode_stdlib_part_payload(part, charset=charset)
            if needs_payload
            else None
        )
        extracted.append(
            {
                "filename": candidate.filename,
                "content-id": candidate.content_id,
                "mail_content_type": mail_content_type,
                "content_transfer_encoding": "base64",
                "payload": encoded_payload,
                "content-disposition": str(
                    part.get("Content-Disposition") or candidate.disposition
                ).strip(),
                "charset": charset,
            }
        )
    return extracted


def _extract_raw_attachments_from_stdlib(
    raw: bytes | None = None,
    *,
    message: Message | None = None,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
) -> list[dict[str, Any]]:
    if message is None:
        if raw is None:
            raise TypeError("expected raw bytes or parsed Message")
        message = BytesParser(policy=policy.default).parsebytes(raw)
    candidates = _collect_stdlib_attachment_candidates(message)
    return _materialize_stdlib_attachments(
        candidates,
        include_attachment_payloads=include_attachment_payloads,
        include_inline_data_uris=include_inline_data_uris,
    )


def _decode_text_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""

    charset = str(part.get_content_charset() or "utf-8").strip() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _is_body_text_part(
    part: Message,
    *,
    maintype: str | None = None,
    subtype: str | None = None,
) -> bool:
    if maintype is None or subtype is None:
        maintype, _, subtype = part.get_content_type().partition("/")
    if maintype != "text" or subtype not in {"plain", "html"}:
        return False
    if str(part.get_content_disposition() or "").strip().lower() == "attachment":
        return False
    if str(part.get_filename() or "").strip():
        return False
    return True


def _embedded_message_content(part: Message) -> tuple[bytes, Message | None]:
    """Recover an embedded message's original bytes and its parsed form.

    The stdlib parser nests message/rfc822 payloads without honoring the
    part's Content-Transfer-Encoding, so an encoded part surfaces a bogus
    inner message whose body is the still-encoded text. Decode that text to
    recover the original bytes instead of reserializing the bogus message.
    """
    payload = part.get_payload()
    inner = payload[0] if isinstance(payload, list) and payload else None
    if not isinstance(inner, Message):
        return b"", None

    cte = str(part.get("Content-Transfer-Encoding") or "").strip().lower()
    if cte in {"base64", "quoted-printable"}:
        # Decode the whole re-serialized entity, not just its payload: for
        # quoted-printable the mostly-printable wire text parses into real
        # headers plus an encoded body, and those wire headers are themselves
        # still encoded (e.g. "=" as "=3D"), so only a whole-entity decode
        # recovers the original message.
        try:
            wire = inner.as_bytes()
        except Exception:
            wire = b""
        raw_inner = b""
        if wire:
            try:
                if cte == "base64":
                    raw_inner = base64.b64decode(wire, validate=False)
                else:
                    raw_inner = quopri.decodestring(wire)
            except (ValueError, binascii.Error):
                raw_inner = b""
        if raw_inner:
            decoded_inner = BytesParser(policy=policy.default).parsebytes(raw_inner)
            return raw_inner, decoded_inner

    try:
        return inner.as_bytes(), inner
    except Exception:
        return b"", None


def _embedded_message_attachment(part: Message) -> dict[str, Any] | None:
    """Represent a message/rfc822 part as a raw attachment mapping."""
    raw_inner, inner = _embedded_message_content(part)
    if not raw_inner or inner is None:
        return None

    filename = str(part.get_filename() or "").strip()
    if not filename:
        subject = parse_subject(_normalize_header_value(inner.get("Subject", "")))
        slug = slugify_subject(subject, fallback="forwarded-message")
        slug = slug[:_MAX_EMBEDDED_MESSAGE_SLUG_LENGTH].rstrip("-") or "forwarded-message"
        filename = f"{slug}.eml"

    return {
        "filename": filename,
        "content-id": "",
        "mail_content_type": "message/rfc822",
        "content_transfer_encoding": "base64",
        "payload": base64.b64encode(raw_inner).decode("ascii"),
        "content-disposition": "attachment",
        "charset": "utf-8",
    }


def _walk_top_level_entity(
    part: Message,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    embedded_messages: list[Message],
) -> list[Message]:
    """Collect body parts; return the ones a reader is shown, in order.

    The flat ``plain_parts``/``html_parts`` lists hold every body part. The
    returned display sequence follows RFC 2046: the children of
    ``multipart/alternative`` are representations of one content, so only one
    branch is kept (the last holding HTML, else the last with any body part);
    the children of every other multipart are consecutive content.
    """
    content_type = part.get_content_type()
    if content_type == "message/rfc822":
        embedded_messages.append(part)
        return []

    if part.is_multipart():
        nested = embedded or content_type == "multipart/digest"
        branches = [
            _walk_top_level_entity(
                child,
                embedded=nested,
                plain_parts=plain_parts,
                html_parts=html_parts,
                embedded_messages=embedded_messages,
            )
            for child in part.get_payload()
            if isinstance(child, Message)
        ]
        if content_type != "multipart/alternative":
            return [shown for branch in branches for shown in branch]
        chosen: list[Message] = []
        for branch in reversed(branches):
            if any(shown.get_content_subtype() == "html" for shown in branch):
                return branch
            if branch and not chosen:
                chosen = branch
        return chosen

    if embedded:
        return []

    maintype, _, subtype = content_type.partition("/")
    if not _is_body_text_part(part, maintype=maintype, subtype=subtype):
        return []

    if subtype == "html":
        html_parts.append(part)
    else:
        plain_parts.append(part)
    return [part]


_PLAIN_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n\s*")


def _plain_text_as_html(text: str) -> str:
    """Escaped paragraphs for a text/plain part shown next to HTML parts."""
    paragraphs = _PLAIN_PARAGRAPH_BREAK_RE.split(text.replace("\r\n", "\n").replace("\r", "\n").strip())
    return "\n".join(
        "<p>" + "<br>\n".join(html.escape(line, quote=False) for line in paragraph.split("\n")) + "</p>"
        for paragraph in paragraphs
        if paragraph
    )


def _comparable_text(text: str) -> str:
    return " ".join(text.split()).casefold()


def _compose_sequential_body(sequence: list[Message]) -> str | None:
    """One HTML body for consecutive body parts that include HTML.

    Returns ``None`` when a single part (or only text/plain) is shown, which
    the ordinary selection already handles. A text/plain part repeating the
    text of an HTML part is a mislabelled alternative and is left out.
    """
    if len(sequence) < 2 or not any(part.get_content_subtype() == "html" for part in sequence):
        return None
    segments = [(part.get_content_subtype(), _decode_text_part(part)) for part in sequence]
    segments = [(subtype, text) for subtype, text in segments if text.strip()]
    if any(subtype != "html" for subtype, _ in segments):
        html_texts = set()
        for subtype, text in segments:
            if subtype == "html":
                body = parse_html(text).body
                html_texts.add(_comparable_text(body.text(separator=" ") if body is not None else ""))
        segments = [
            (subtype, text)
            for subtype, text in segments
            if subtype == "html" or _comparable_text(text) not in html_texts
        ]
    if len(segments) < 2 or not any(subtype == "html" for subtype, _ in segments):
        return None
    return "\n".join(
        text if subtype == "html" else _plain_text_as_html(text) for subtype, text in segments
    )


def _collect_top_level_entity(
    raw: bytes | None = None,
    *,
    message: Message | None = None,
    decode_if_no_embedded: bool = True,
) -> tuple[bool, list[str], list[str], list[dict[str, Any]], list[Message]]:
    """Collect body text scoped to the outer message plus its embedded messages.

    The last item is the display sequence from ``_walk_top_level_entity``.
    """
    if message is None:
        if raw is None:
            raise TypeError("expected raw bytes or parsed Message")
        message = BytesParser(policy=policy.default).parsebytes(raw)

    plain_parts: list[Message] = []
    html_parts: list[Message] = []
    embedded_messages: list[Message] = []
    sequence = _walk_top_level_entity(
        message,
        embedded=False,
        plain_parts=plain_parts,
        html_parts=html_parts,
        embedded_messages=embedded_messages,
    )

    if not embedded_messages and not decode_if_no_embedded:
        return False, [], [], [], sequence

    plain_bodies = [_decode_text_part(part) for part in plain_parts]
    html_bodies = [_decode_text_part(part) for part in html_parts]
    embedded_attachments = [
        attachment
        for attachment in (_embedded_message_attachment(part) for part in embedded_messages)
        if attachment is not None
    ]
    return bool(embedded_messages), plain_bodies, html_bodies, embedded_attachments, sequence


def _merge_embedded_message_attachments(
    raw_attachments: list[dict[str, Any]],
    embedded_attachments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Substitute derived embedded-message entries in place, keeping MIME order.

    Parsers do surface message/rfc822 parts, but mailparser invents a random
    filename for them, so each is replaced by the derived entry at its original
    position; entries the parser missed are appended.
    """
    pending = list(embedded_attachments)
    merged: list[dict[str, Any]] = []

    for attachment in raw_attachments:
        content_type = str(attachment.get("mail_content_type") or "").strip().lower()
        if content_type != "message/rfc822":
            merged.append(attachment)
            continue
        if pending:
            merged.append(pending.pop(0))

    merged.extend(pending)
    return merged


def parse_eml(
    path: str | Path,
    *,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
    include_calendar_parts: bool = True,
) -> ParsedEmail:
    """Parse a single .eml file into the pipeline ParsedEmail contract.

    The bytes come from one descriptor that was checked to be a regular file.
    """
    source = Path(path).resolve()
    with _open_regular_file(source) as (handle, _opened):
        raw = handle.read()
    return parse_eml_bytes(
        raw,
        source=source,
        include_attachment_payloads=include_attachment_payloads,
        include_inline_data_uris=include_inline_data_uris,
        include_calendar_parts=include_calendar_parts,
    )


def parse_eml_bytes(
    raw: bytes,
    *,
    source: str | Path,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
    include_calendar_parts: bool = True,
    _embedded_depth: int = 0,
) -> ParsedEmail:
    """Parse already-read bytes using the same MIME path as ``parse_eml``.

    ``source`` is provenance only: its contents are never read here. This lets
    bounded readers hash exactly the bytes that were parsed, without a second
    read of a potentially changing file or a second MIME implementation.
    ``include_calendar_parts=False`` skips decoding ``text/calendar`` payloads
    for callers that will not summarize them; the parts stay listed as
    attachments.
    """
    if type(raw) is not bytes:
        raise TypeError("expected_eml_bytes")
    source = Path(source).resolve()
    try:
        parsed = mailparser.parse_from_bytes(raw)
    except MailParserRecursionError as exc:
        # mail-parser wraps the email package's RecursionError in an Exception
        # subclass. Restore the RecursionError (a RuntimeError) that conversion
        # and MBOX callers already report as a per-message failure.
        raise RecursionError("message nesting too deep to parse") from exc

    subject = parse_subject(_normalize_header_value(parsed.subject))
    sender = _resolve_sender(parsed)

    date_value: str | None
    if parsed.date is not None:
        date_value = parsed.date.isoformat()
    else:
        headers = parsed.headers or {}
        date_value = parse_date(_normalize_header_value(headers.get("Date", "")))

    stdlib_message = BytesParser(policy=policy.default).parsebytes(raw)
    (
        has_embedded_messages,
        top_level_plain,
        top_level_html,
        embedded_attachments,
        body_sequence,
    ) = _collect_top_level_entity(
        message=stdlib_message,
        decode_if_no_embedded=False,
    )

    if has_embedded_messages:
        # mailparser flattens text parts across the whole tree, so an embedded
        # message/rfc822 would otherwise leak into (or replace) the outer body.
        text_body = "\n".join(top_level_plain)
        html_bodies = [body for body in top_level_html if body]
    else:
        html_bodies = [body for body in (parsed.text_html or []) if body]
        # mailparser.body falls back to raw HTML when text/plain is absent; keep
        # text_body empty for HTML-only mail so stripped HTML is never resurrected.
        text_body = "\n".join(parsed.text_plain or []) or ("" if html_bodies else (parsed.body or ""))
    # Consecutive body parts (multipart/mixed siblings) are all content; a
    # single shown part keeps the selection below.
    sequential_html = _compose_sequential_body(body_sequence)
    if sequential_html is not None:
        html_bodies = [sequential_html]
    defects = _extract_part_defects(parsed)
    mime_model = build_mime_model(text_body=text_body, html_bodies=html_bodies, defects=defects)
    selected_candidate = select_body_candidate(mime_model) if mime_model.body_candidates else None
    html_body = selected_candidate.content if selected_candidate is not None and selected_candidate.kind == "html" else None
    selected_body_kind = selected_candidate.kind if selected_candidate is not None else None

    mailparser_attachments = list(parsed.attachments or [])
    stdlib_candidates = _collect_stdlib_attachment_candidates(stdlib_message)

    mailparser_attachment_names = collect_attachment_names(mailparser_attachments)
    stdlib_attachment_names = collect_attachment_names(
        [{"filename": candidate.filename} for candidate in stdlib_candidates]
    )
    mailparser_attachment_count = len(mailparser_attachment_names)
    stdlib_attachment_count = len(stdlib_attachment_names)

    if stdlib_attachment_count > mailparser_attachment_count:
        raw_attachments = _materialize_stdlib_attachments(
            stdlib_candidates,
            include_attachment_payloads=include_attachment_payloads,
            include_inline_data_uris=include_inline_data_uris,
            include_calendar_parts=include_calendar_parts,
        )
        defects.append(
            _attachment_parser_disagreement_defect(
                mailparser_count=mailparser_attachment_count,
                stdlib_count=stdlib_attachment_count,
            )
        )
    else:
        raw_attachments = mailparser_attachments

    if has_embedded_messages:
        raw_attachments = _merge_embedded_message_attachments(
            raw_attachments, embedded_attachments
        )

    embedded_parsed: list[ParsedEmail] = []
    if _embedded_depth < MAX_EMBEDDED_MESSAGE_DEPTH:
        for attachment in embedded_attachments[:MAX_EMBEDDED_MESSAGES]:
            try:
                embedded_parsed.append(
                    parse_eml_bytes(
                        base64.b64decode(attachment["payload"]),
                        source=source,
                        include_attachment_payloads=False,
                        include_inline_data_uris=include_inline_data_uris,
                        include_calendar_parts=False,
                        _embedded_depth=_embedded_depth + 1,
                    )
                )
            except Exception:
                # Still recorded as an attachment; only its rendered section is lost.
                continue

    return ParsedEmail(
        source=source,
        subject=subject,
        sender=sender,
        date=date_value,
        text_body=text_body or "",
        html_body=html_body,
        headers=_normalize_headers(parsed.headers or {}),
        attachments=collect_attachment_names(raw_attachments),
        attachment_parts=collect_attachment_parts(raw_attachments)
        if include_attachment_payloads
        else [],
        inline_cid_to_filename=collect_inline_cid_map(raw_attachments),
        inline_cid_to_data_uri=collect_inline_cid_data_uris(raw_attachments)
        if include_inline_data_uris
        else {},
        calendar_parts=extract_calendar_parts(raw_attachments)
        if include_calendar_parts
        else [],
        body_candidates=mime_model.body_candidates,
        selected_body_kind=selected_body_kind,
        defects=defects,
        embedded_messages=embedded_parsed,
    )
