"""MIME parsing stage for .eml inputs."""

from __future__ import annotations

import base64
import binascii
import codecs
import errno
import hashlib
import html
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import collapse_rfc2231_value
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import quote

import mailparser
from mailparser.exceptions import MailParserRecursionError
from mailparser.utils import decode_header_part

try:
    # mail-parser's own reading of MIME continuations in a root epilogue.
    from mailparser.epilogue import epilogue_spans as _epilogue_spans
except ImportError:  # pragma: no cover - mail-parser releases without epilogue recovery
    _epilogue_spans = None

from dead_letter.core._html_parser import parse_html
from dead_letter.core.attachments import (
    CALENDAR_TYPES,
    FORWARDED_TYPES,
    REPORT_TYPES,
    _sanitize_attachment_filename,
    collect_attachment_parts,
    collect_attachment_names,
    collect_inline_cid_data_uris,
    collect_inline_cid_map,
    decode_mime_base64,
    extract_calendar_parts,
    generated_attachment_name,
    is_isolated_type,
    is_opaque_type,
    isolated_part_name,
)
from dead_letter.core.header_parser import parse_date, parse_subject
from dead_letter.core.hidden_text import HiddenTextStats, strip_hidden_html
from dead_letter.core.mime_selection import build_mime_model, select_body_candidate
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.types import AttachmentRef, ParsedEmail, PartDefect, ReportPart

_FORWARDED_TYPES = FORWARDED_TYPES
# mail-parser defect categories recorded when it rebuilt parts from an epilogue.
# Those parts are in its body text and mime_tree but in no Message tree.
_EPILOGUE_RECOVERY_CATEGORIES = frozenset({"MimeEpilogueDefect", "StartBoundaryNotFoundDefect"})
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


def _wire_subject(message: Message) -> str:
    """Decode each original Subject once, including duplicate fields."""
    subjects = []
    for name, value in message.raw_items():
        if name.lower() != "subject":
            continue
        raw = value.replace("\r", "").replace("\n", "").encode("ascii", "surrogateescape")
        subject = parse_subject(raw)
        if subject:
            subjects.append(subject)
    return ", ".join(subjects)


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
            f"(mailparser={mailparser_count}, stdlib={stdlib_count}); including stdlib attachments"
        ),
        severity="warning",
    )


@dataclass(slots=True)
class _StdlibAttachmentCandidate:
    index: int
    part: Message
    filename: str
    content_id: str
    disposition: str
    attached: bool = False  # inside an attached message


def _shadowed_indexes(nodes: list[tuple[object, str]]) -> set[int]:
    """Walk positions that the decoded bytes of an enclosing isolated part stand for.

    ``nodes`` holds ``(parent index, content type)`` in walk order. The stdlib
    parser reads the body of every ``message/*`` part as a message, so the
    header blocks of a report, the text of a fragment or the phantom headers of
    an external body come out as nested parts. Those, and an isolated part
    nested in another one, are never listed or summarized on their own.
    """
    in_opaque: list[bool] = []
    in_isolated: list[bool] = []
    shadowed: set[int] = set()
    for index, (parent, kind) in enumerate(nodes):
        opaque = isolated = False
        if type(parent) is int and 0 <= parent < index:
            parent_kind = nodes[parent][1]
            opaque = in_opaque[parent] or is_opaque_type(parent_kind)
            isolated = in_isolated[parent] or is_isolated_type(parent_kind)
        in_opaque.append(opaque)
        in_isolated.append(isolated)
        if opaque or (isolated and is_isolated_type(kind)):
            shadowed.add(index)
    return shadowed


def _message_nodes(message: Message) -> tuple[list[Message], set[int]]:
    """The walk of ``message`` and the positions in it that are shadowed."""
    nodes = list(message.walk())
    parents = {child: i for i, node in enumerate(nodes) if node.is_multipart() for child in node.get_payload()}
    shadowed = _shadowed_indexes([(parents.get(node), node.get_content_type()) for node in nodes])
    return nodes, shadowed


def _tree_shadowed_indexes(tree: object) -> set[int]:
    """Shadowed positions of mail-parser's ``mime_tree``, which also lists recovered parts."""
    if not isinstance(tree, list):
        return set()
    nodes: list[tuple[object, str]] = [
        (entry.get("parent"), str(entry.get("content_type") or "")) if isinstance(entry, dict) else (None, "")
        for entry in tree
    ]
    return _shadowed_indexes(nodes)


def _is_unlisted_leaf(candidate: _StdlibAttachmentCandidate) -> bool:
    """An unnamed part with no Content-ID that mail-parser does not list.

    Such a part (an image, PDF or CSV marked inline or with no disposition) is
    never read as body, so only the stdlib walk keeps it as an attachment.
    """
    return not (candidate.filename or candidate.content_id or candidate.disposition == "attachment")


def _is_other_text(part: Message) -> bool:
    """A ``text/*`` part that the body walk never reads as body."""
    kind = part.get_content_type()
    return (
        kind.startswith("text/") and kind not in {"text/plain", "text/html"}
        and kind not in CALENDAR_TYPES and not is_isolated_type(kind)
    )


def _has_visible_content(part: Message) -> bool:
    """Whether a plain or HTML body part has any text, or an image, to show.

    Hidden HTML text does not count, whether or not the caller strips it.
    """
    text = _decode_text_part(part)
    if part.get_content_subtype() != "html":
        return bool(text.strip())
    try:
        body = parse_html(strip_hidden_html(text, HiddenTextStats())).body
        return body is not None and any(
            node.tag == "img"
            or (
                node.tag == "-text"
                and (node.parent is None or node.parent.tag not in {"script", "style"})
                and bool((node.text_content or "").strip())
            )
            for node in body.traverse(include_text=True)
        )
    except Exception:
        # Unreadable HTML counts as blank: an extra attachment is harmless, a
        # lost part is not.
        return False


def _alternative_renditions(nodes: list[Message]) -> tuple[set[int], set[int]]:
    """Walk positions of other text that renders a shown body, and of parts in attached messages.

    A rendition is a direct child of a ``multipart/alternative`` that also shows
    a body, directly or nested. The reader sees one HTML part of it, so each one
    must have something to show; without HTML, one plain part is enough.
    Position decides, not subtype.
    """
    index_of = {id(node): index for index, node in enumerate(nodes)}
    parents: dict[int, int] = {}
    attached: set[int] = set()
    embedded: set[int] = set()
    # Positions below an alternative that holds other text. Only the body parts
    # among them are decoded, so ordinary mail pays nothing.
    compared: set[int] = set()
    for index, node in enumerate(nodes):
        kind = node.get_content_type()
        isolated = is_isolated_type(kind)
        children = _child_parts(node)
        # As in the body walk, text of a digest is not body. An attached message
        # starts over: it has a body of its own.
        hides_text = kind == "multipart/digest" or (index in embedded and not isolated)
        compares = (index in compared and not isolated) or (
            kind == "multipart/alternative"
            and any(not child.is_multipart() and _is_other_text(child) for child in children)
        )
        for child in children:
            position = index_of[id(child)]
            parents[position] = index
            if isolated or index in attached:
                attached.add(position)
            if hides_text:
                embedded.add(position)
            if compares:
                compared.add(position)
    has_html: set[int] = set()
    blank_html: set[int] = set()
    visible_plain: set[int] = set()
    for index in compared - embedded:
        if nodes[index].is_multipart() or not _is_body_text_part(nodes[index]):
            continue
        visible = _has_visible_content(nodes[index])
        if nodes[index].get_content_subtype() == "html":
            has_html.add(index)
            if not visible:
                blank_html.add(index)
        elif visible:
            visible_plain.add(index)
    # Parents precede children in the walk, so one reverse pass reaches the root.
    # The body of an attached message is not a body of the message holding it.
    for index in range(len(nodes) - 1, 0, -1):
        if index in parents and not is_isolated_type(nodes[index].get_content_type()):
            for found in (has_html, blank_html, visible_plain):
                if index in found:
                    found.add(parents[index])
    shows_body = (has_html - blank_html) | (visible_plain - has_html)
    renditions = {
        index for index, parent in parents.items()
        if parent in shows_body
        and nodes[parent].get_content_type() == "multipart/alternative"
        and not nodes[index].is_multipart() and _is_other_text(nodes[index])
    }
    return renditions, attached


def _text_key(part: Message) -> tuple[str, bytes]:
    payload = part.get_payload(decode=True)
    return part.get_content_type(), payload if isinstance(payload, bytes) else b""


def _texts_shown_as_body(parsed: mailparser.MailParser, message: Message) -> Counter[tuple[str, bytes]]:
    """The unnamed other text in mail-parser's body text, by type and decoded bytes.

    It is shown when the message has no plain or HTML text.
    """
    tree = getattr(parsed, "mime_tree", None)
    shown: Counter[tuple[str, bytes]] = Counter()
    for index, part in enumerate(message.walk()):
        if part.is_multipart() or not _is_other_text(part):
            continue
        if isinstance(tree, list) and index < len(tree):
            is_body = "body" in (tree[index].get("roles") or ())
        else:
            is_body = not (
                part.get_filename() or part.get("Content-ID") or part.get_content_disposition() == "attachment"
            )
        key = _text_key(part)
        if is_body and key[1]:
            shown[key] += 1
    return shown


def _without_shown_texts(
    candidates: list[_StdlibAttachmentCandidate], shown: Counter[tuple[str, bytes]], *, attached: bool,
) -> list[_StdlibAttachmentCandidate]:
    """Drop the unnamed other text already shown as body, of this message or of its attached ones."""
    if not shown:
        return candidates
    left = Counter(shown)
    kept = []
    for candidate in candidates:
        if candidate.attached == attached and _is_other_text(candidate.part) and _is_unlisted_leaf(candidate):
            key = _text_key(candidate.part)
            if left[key]:
                left[key] -= 1
                continue
        kept.append(candidate)
    return kept


def _declared_filename(part: Message) -> str:
    """The filename a part declares, read once from the parameter as written.

    The message policies differ in what they decode, so the raw header is read
    here: an RFC 2231 value is final, encoded words of any other value are
    decoded once.
    """
    for header, param in (("content-disposition", "filename"), ("content-type", "name")):
        raw = next((str(value) for name, value in part.raw_items() if name.lower() == header), None)
        if raw is None:
            continue
        text = raw.replace("\r", "").replace("\n", "").encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        headers = Message()
        headers[header] = text
        value = headers.get_param(param, header=header)
        if isinstance(value, tuple) and not text.isascii():
            try:
                codecs.lookup(value[0] or "")
            except (LookupError, ValueError):
                return value[2].strip()
            # Raw octets beside percent-encoded ones are in the declared charset.
            headers.replace_header(header, re.sub(r"[^\x00-\x7f]+", lambda octets: quote(octets.group()), text))
            value = headers.get_param(param, header=header)
        if isinstance(value, tuple):
            return collapse_rfc2231_value(value).strip()
        if value is not None:
            return parse_subject(value)
    return ""


def _with_once_decoded_names(
    parser_parts: list[dict[str, Any]], tree: object, message: Message | None,
) -> tuple[list[dict[str, Any]], object]:
    """mail-parser's attachments and ``mime_tree`` with each declared filename read once.

    mail-parser decodes encoded words in every filename, also in an RFC 2231
    value whose decoded text only looks like one.
    """
    parts = list(parser_parts)
    entries: list[Any] = list(tree) if isinstance(tree, list) else []
    nodes = list(message.walk()) if message is not None else []
    listed = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        slot = entry.get("attachment")
        attachment = parts[slot] if type(slot) is int and 0 <= slot < len(parts) else None
        if attachment is not None:
            listed.add(slot)
        if index < len(nodes):
            name = _declared_filename(nodes[index])
        elif attachment is not None:
            # A part recovered from an epilogue is in no Message tree.
            name = _declared_filename(_header_part(
                str(attachment.get("content-disposition") or ""), str(entry.get("content_type_raw") or ""),
            ))
        else:
            continue
        if not name:
            continue
        entries[index] = dict(entry, filename=name)
        if attachment is not None:
            parts[cast(int, slot)] = dict(attachment, filename=name)
    for slot, attachment in enumerate(parts):
        disposition = str(attachment.get("content-disposition") or "")
        if slot not in listed and "*" in disposition:
            name = _declared_filename(_header_part(disposition, ""))
            if name:
                parts[slot] = dict(attachment, filename=name)
    return parts, entries if isinstance(tree, list) else tree


def _header_part(disposition: str, content_type: str) -> Message:
    part = Message()
    part["Content-Disposition"] = disposition
    part["Content-Type"] = content_type
    return part


def _collect_stdlib_attachment_candidates(message: Message) -> list[_StdlibAttachmentCandidate]:
    candidates: list[_StdlibAttachmentCandidate] = []
    nodes, shadowed = _message_nodes(message)
    renditions, attached = _alternative_renditions(nodes)
    for index, part in enumerate(nodes):
        # Isolated parts are listed from their wire bytes, not from this tree.
        if part.is_multipart() or index in shadowed or is_isolated_type(part.get_content_type()):
            continue

        filename = _declared_filename(part)
        content_id = str(part.get("Content-ID") or "").strip().strip("<>")
        disposition = str(part.get_content_disposition() or "").strip().lower()

        if not (
            disposition == "attachment"
            or filename
            or content_id
            or part.get_content_type() in CALENDAR_TYPES
            or part.get_content_maintype() not in {"text", "multipart"}
            # Other text is an attachment unless the reader is shown another
            # rendition of it. The caller drops what is shown as body itself.
            or (_is_other_text(part) and index not in renditions)
        ):
            continue

        candidates.append(
            _StdlibAttachmentCandidate(
                index=index, part=part,
                filename=filename,
                content_id=content_id,
                disposition=disposition,
                attached=index in attached,
            )
        )
    return candidates


def _stdlib_part_payload(part: Message, *, charset: str) -> str | bytes | None:
    """The wire text of a base64 part, else the decoded bytes of the part."""
    if str(part.get("Content-Transfer-Encoding", "")).strip().lower() == "base64":
        # Keep the wire data until the shared decoder runs. get_payload(decode=True)
        # can return the *encoded* bytes unchanged on irrecoverable base64.
        wire = part.get_payload()
        return wire if isinstance(wire, str) else None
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
    return payload


def _encode_stdlib_part_payload(part: Message, *, charset: str) -> str | None:
    payload = _stdlib_part_payload(part, charset=charset)
    return base64.b64encode(payload).decode("ascii") if isinstance(payload, bytes) else payload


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
            or (include_calendar_parts and mail_content_type in CALENDAR_TYPES)
        )
        encoded_payload = (
            _encode_stdlib_part_payload(part, charset=charset)
            if needs_payload
            else None
        )
        extracted.append(
            {
                "filename": candidate.filename or generated_attachment_name(
                    candidate.index + 1, mail_content_type, candidate.disposition, candidate.content_id,
                ),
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
    except (LookupError, UnicodeError):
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


_WIRE_LEAF_TYPE = "application/octet-stream"


def _declared_type(part: Message) -> str:
    """The declared full MIME type, also of a part read by a wire parser."""
    return Message.get_content_type(part)


class _WirePart(EmailMessage):
    """Let BytesParser keep every ``message/*`` entity as an opaque, transfer-encoded leaf.

    FeedParser branches on the maintype to recurse into messages, and before
    that on the full type to split ``message/delivery-status`` into header
    blocks without decoding its transfer encoding. Its leaf path retains the
    source bytes and removes only the newline belonging to a MIME delimiter.
    ``_declared_type()`` still exposes the declared full MIME type.
    """

    def get_content_type(self) -> str:
        content_type = Message.get_content_type(self)
        return _WIRE_LEAF_TYPE if content_type == "message/delivery-status" else content_type

    def get_content_maintype(self) -> str:
        content_type = Message.get_content_type(self)
        if content_type.startswith("message/"):
            return "application"
        return content_type.partition("/")[0]


def _isolated_attachments(
    raw: bytes, *, template: Message | None = None,
) -> list[dict[str, Any]]:
    """Every top-level isolated part, in MIME order, with its decoded wire bytes.

    Attached messages are named from their Subject; other ``message/*`` parts
    and returned headers get a descriptive ``.txt`` name. A declared filename
    wins for both. ``message/external-body`` references are never resolved.
    """
    if template is None:
        parser = BytesParser(_class=_WirePart, policy=policy.default)
    else:
        # Use mail-parser's own boundary handling for its recovered subparts.
        # The only change to its Message class is making message/* opaque.
        class ParserWirePart(type(template)):
            get_content_type = _WirePart.get_content_type
            get_content_maintype = _WirePart.get_content_maintype

        parser = BytesParser(_class=ParserWirePart, policy=template.policy)
    message = parser.parsebytes(raw)
    attachments = []
    for part in message.walk():
        content_type = _declared_type(part)
        if not is_isolated_type(content_type):
            continue
        forwarded = content_type in _FORWARDED_TYPES
        wire_defects: list[PartDefect] = []
        declared_name = _declared_filename(part)
        default_name = "forwarded message" if forwarded else isolated_part_name(content_type)
        cte = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
        if cte == "base64":
            try:
                content = decode_mime_base64(
                    cast("bytes | str", part.get_payload()), defects=wire_defects, part_id=declared_name or default_name,
                )
            except binascii.Error:
                content = None
        else:
            content = cast("bytes | None", part.get_payload(decode=True))
        filename = declared_name
        if not filename and not forwarded:
            filename = default_name
        elif not filename:
            headers = BytesParser(policy=policy.default).parsebytes(content or b"", headersonly=True)
            # The default policy has already decoded the encoded words.
            subject = _normalize_header_value(headers.get("Subject", ""))
            slug = slugify_subject(subject, fallback="forwarded-message")
            slug = slug[:_MAX_EMBEDDED_MESSAGE_SLUG_LENGTH].rstrip("-") or "forwarded-message"
            filename = f"{slug}.eml"
        attachments.append({
            "declared_filename": declared_name,
            "wire_disposition": part.get_content_disposition(),
            "wire_content_id": str(part.get("Content-ID") or "").strip().strip("<>"),
            "wire_encoded": cte not in {"", "7bit", "8bit", "binary"},
            # The parser reading this part as a message finds no parts in it.
            "wire_opaque": cte in {"base64", "x-uuencode", "uuencode", "uue", "x-uue"},
            "wire_defects": wire_defects,
            "filename": filename,
            "content-id": "",
            "mail_content_type": content_type,
            "content_transfer_encoding": "base64",
            "payload": base64.b64encode(content).decode("ascii") if content is not None else None,
            "content-disposition": "attachment",
            "charset": "utf-8",
        })
    return attachments


def _walk_top_level_entity(
    part: Message,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    isolated_parts: list[Message],
) -> list[Message]:
    """Collect body parts; return the ones a reader is shown, in order.

    The flat ``plain_parts``/``html_parts`` lists hold every body part. The
    returned display sequence follows RFC 2046: the children of
    ``multipart/alternative`` are representations of one content, so only one
    branch is kept (the last holding HTML, else the last with any body part);
    the children of every other multipart are consecutive content.
    Every ``message/*`` part and ``text/rfc822-headers`` part is collected in
    ``isolated_parts`` instead, and nothing below it is read as body.
    """
    content_type = part.get_content_type()
    if is_isolated_type(content_type):
        isolated_parts.append(part)
        return []

    if part.is_multipart():
        nested = embedded or content_type == "multipart/digest"
        branches = [
            _walk_top_level_entity(
                child,
                embedded=nested,
                plain_parts=plain_parts,
                html_parts=html_parts,
                isolated_parts=isolated_parts,
            )
            for child in _child_parts(part)
        ]
        return _shown_branches(content_type, branches)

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


def _child_parts(part: Message) -> list[Message]:
    """The subparts of a multipart, or of a parsed ``message/*`` part, in order."""
    if not part.is_multipart():
        return []
    return [child for child in part.get_payload() if isinstance(child, Message)]


def _shown_branches(content_type: str, branches: list[list[Message]]) -> list[Message]:
    """The parts a reader is shown of a multipart, given what each child shows."""
    if content_type != "multipart/alternative":
        return [shown for branch in branches for shown in branch]
    chosen: list[Message] = []
    for branch in reversed(branches):
        if any(shown.get_content_subtype() == "html" for shown in branch):
            return branch
        if branch and not chosen:
            chosen = branch
    return chosen


def _top_isolated(message: Message) -> list[Message]:
    """Isolated parts of ``message`` that are not inside another one, in walk order."""
    found: list[Message] = []
    pending = [message]
    while pending:
        part = pending.pop()
        if is_isolated_type(part.get_content_type()):
            found.append(part)
        else:
            pending.extend(reversed(_child_parts(part)))
    return found


def _same_reading(part: Message, other: Message) -> bool:
    """Whether two parsers read one entity alike at this level of the tree."""
    kind = part.get_content_type()
    if kind != other.get_content_type():
        return False
    if is_isolated_type(kind):
        return True
    return part.is_multipart() == other.is_multipart() and len(_child_parts(part)) == len(_child_parts(other))


def _recovered_leaves(part: Message, *, embedded: bool) -> int:
    """Body and isolated parts a top-level walk of ``part`` finds."""
    plain: list[Message] = []
    html_parts: list[Message] = []
    isolated: list[Message] = []
    _walk_top_level_entity(part, embedded=embedded, plain_parts=plain, html_parts=html_parts, isolated_parts=isolated)
    return len(plain) + len(html_parts) + len(isolated)


def _walk_reconciled(
    part: Message,
    other: Message,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    isolated_parts: list[Message],
) -> list[Message]:
    """``_walk_top_level_entity`` over two readings of one message, branch by branch.

    ``part`` is the stdlib reading and ``other`` mail-parser's. Where they
    agree, their children are compared in turn. Where a malformed boundary
    makes them diverge, the reading of that branch with more body and
    isolated parts is walked (the stdlib one on a tie), so neither parser's
    recovery of one branch costs the parts the other recovered elsewhere.
    """
    sinks = {"plain_parts": plain_parts, "html_parts": html_parts, "isolated_parts": isolated_parts}
    if not _same_reading(part, other):
        if _recovered_leaves(other, embedded=embedded) > _recovered_leaves(part, embedded=embedded):
            part = other
        return _walk_top_level_entity(part, embedded=embedded, **sinks)
    content_type = part.get_content_type()
    if is_isolated_type(content_type) or not part.is_multipart():
        return _walk_top_level_entity(part, embedded=embedded, **sinks)
    nested = embedded or content_type == "multipart/digest"
    branches = [
        _walk_reconciled(child, match, embedded=nested, **sinks)
        for child, match in zip(_child_parts(part), _child_parts(other), strict=True)
    ]
    return _shown_branches(content_type, branches)


def _wire_entries(
    parts: list[Message], wire: list[dict[str, Any]], *, strict: bool = False,
) -> dict[int, dict[str, Any]]:
    """The wire attachment of each top-level isolated part, keyed by ``id()`` of the part."""
    if [part.get_content_type() for part in parts] != [entry["mail_content_type"] for entry in wire]:
        if strict:
            raise ValueError("isolated MIME parts do not match their wire entities")
        return {}
    return {id(part): entry for part, entry in zip(parts, wire, strict=True)}


def _epilogue_entities(
    parsed: mailparser.MailParser, parser_message: Message | None,
) -> list[tuple[Message, bytes]]:
    """The entities mail-parser rebuilt from the root epilogue, read again, with their bytes.

    mail-parser lists such entities in its body text and ``mime_tree`` only,
    never in a Message tree. Its candidate spans are parsed here with the
    stdlib parser and used only when every node matches mail-parser's own
    tree entries for them, in order; otherwise none is.
    """
    if (
        _epilogue_spans is None
        or parser_message is None
        or "MimeEpilogueDefect" not in (getattr(parsed, "defects_categories", None) or ())
        or not parser_message.is_multipart()
    ):
        return []
    tree = getattr(parsed, "mime_tree", None)
    epilogue = parser_message.epilogue
    boundary = parser_message.get_boundary()
    if not isinstance(tree, list) or not isinstance(epilogue, str) or not epilogue or not boundary:
        return []
    first = sum(1 for _ in parser_message.walk())
    recovered = tree[first:]
    if not recovered:
        return []
    # Group mail-parser's recovered mime_tree entries into root-level chunks
    # (each starting at parent == 0) so one mismatched nested subtree or a
    # recovery-limit truncation does not discard valid sibling spans.
    chunks: list[list[dict[str, Any]]] = []
    for entry in recovered:
        if not isinstance(entry, dict):
            return []
        if entry.get("parent") == 0 or not chunks:
            chunks.append([entry])
        else:
            chunks[-1].append(entry)

    is_digest = parser_message.get_content_type() == "multipart/digest"
    entities: list[tuple[Message, bytes]] = []
    try:
        raw_spans = [
            epilogue[start:end].encode("ascii", "surrogateescape")
            for start, end in _epilogue_spans(epilogue, boundary)
            if start is not None and end is not None
        ]
    except (UnicodeError, ValueError):
        return []

    chunk_index = 0
    for data in raw_spans:
        if chunk_index >= len(chunks):
            break
        expected_types = [entry.get("content_type") for entry in chunks[chunk_index]]
        chosen: Message | None = None
        fallback: Message | None = None
        for parse_policy in (policy.default, policy.compat32):
            try:
                candidate = BytesParser(policy=parse_policy).parsebytes(data)
            except (UnicodeError, ValueError):
                continue
            if is_digest and "Content-Type" not in candidate:
                candidate.set_default_type("message/rfc822")
            walk_types = [node.get_content_type() for node in candidate.walk()]
            if walk_types == expected_types:
                chosen = candidate
                break
            if fallback is None and candidate.get_content_type() == expected_types[0]:
                fallback = candidate
        entity = chosen if chosen is not None else fallback
        if entity is None:
            continue
        chunk_index += 1
        entities.append((entity, data))
    return entities


@dataclass(slots=True)
class _BodyReading:
    """What a reader is shown of a message, and its isolated parts with their wire bytes.

    ``isolated`` maps a sort key (the stdlib walk position, or a position past
    the walk for a part only mail-parser or the epilogue holds) to the wire
    attachment, in MIME order. ``scoped`` is true when either parser's tree or
    a recovered epilogue entity holds an isolated part, so the body must be
    decoded from ``plain_parts`` and ``html_parts`` rather than taken from
    mail-parser's flat text.
    """

    plain_parts: list[Message]
    html_parts: list[Message]
    sequence: list[Message]
    isolated: dict[int, dict[str, Any]]
    scoped: bool


def _read_body(
    raw: bytes, parsed: mailparser.MailParser, stdlib_message: Message, parser_message: Message | None,
) -> _BodyReading:
    """Body parts and isolated parts from both parsers' trees and any recovered epilogue."""
    plain_parts: list[Message] = []
    html_parts: list[Message] = []
    isolated: list[Message] = []
    sinks = {"plain_parts": plain_parts, "html_parts": html_parts, "isolated_parts": isolated}
    # Epilogue entities are read only when neither tree holds them: both
    # parsers must have ended the root at the same close delimiter.
    epilogue = (
        _epilogue_entities(parsed, parser_message)
        if parser_message is not None and stdlib_message.epilogue == parser_message.epilogue
        else []
    )
    stdlib_isolated = _top_isolated(stdlib_message)
    parser_isolated = _top_isolated(parser_message) if parser_message is not None else []
    scoped = bool(stdlib_isolated or parser_isolated) or any(_top_isolated(entity) for entity, _ in epilogue)
    if parser_message is None or not scoped:
        sequence = _walk_top_level_entity(stdlib_message, embedded=False, **sinks)
    else:
        sequence = _walk_reconciled(stdlib_message, parser_message, embedded=False, **sinks)
    # Recovered epilogue entities follow the root's own children, respecting
    # the root container's semantics (alternative selection vs sequential vs digest).
    root_type = stdlib_message.get_content_type()
    wires: dict[int, dict[str, Any]] = {}
    epilogue_branches: list[list[Message]] = []
    for entity, data in epilogue:
        found: list[Message] = []
        epilogue_branches.append(_walk_top_level_entity(
            entity,
            embedded=root_type == "multipart/digest",
            plain_parts=plain_parts,
            html_parts=html_parts,
            isolated_parts=found,
        ))
        isolated.extend(found)
        if found:
            wires.update(_wire_entries(_top_isolated(entity), _isolated_attachments(data, template=entity)))
    if epilogue_branches:
        sequence = _shown_branches(root_type, [sequence, *epilogue_branches])
    if not scoped:
        return _BodyReading(plain_parts, html_parts, sequence, {}, scoped=False)

    shown = {id(part) for part in isolated}
    if any(id(part) in shown for part in stdlib_isolated):
        wires.update(_wire_entries(stdlib_isolated, _isolated_attachments(raw), strict=True))
    if any(id(part) in shown for part in parser_isolated):
        # mail-parser's recovery, rerun with message/* parts kept opaque. Without a
        # part-for-part match the fallback attachment merge still lists them.
        wires.update(_wire_entries(parser_isolated, _isolated_attachments(raw, template=parser_message)))

    positions = {id(part): index for index, part in enumerate(stdlib_message.walk())}
    beyond = len(positions)
    indexed: dict[int, dict[str, Any]] = {}
    for part in isolated:
        entry = wires.get(id(part))
        if entry is None:
            continue
        position = positions.get(id(part))
        if position is None:
            # Only mail-parser's tree or the epilogue holds it, so the trees
            # disagree and the merge keeps this insertion (MIME) order.
            position, beyond = beyond, beyond + 1
        indexed[position] = entry
    return _BodyReading(plain_parts, html_parts, sequence, indexed, scoped=True)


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


def _join_other_texts(texts: list[str]) -> str:
    """Other texts shown together as body, one blank line apart.

    ``parsed.body`` puts a literal delimiter line between them, which a reader
    cannot tell from the sender's own text.
    """
    if len(texts) < 2:
        return "".join(texts)
    trimmed = []
    for text in texts:
        # Blank lines at both ends and the last line ending go. The first and
        # last content lines keep their own white space: it can be a TSV field.
        end = len(text.rstrip())
        if not end:
            continue
        start = text.rfind("\n", 0, len(text) - len(text.lstrip())) + 1
        newline = text.find("\n", end)
        if newline >= 0:
            end = newline - 1 if text[newline - 1] == "\r" else newline
        else:
            end = len(text)
        trimmed.append(text[start:end])
    return "\n\n".join(trimmed)


# Control characters no readable text holds (tab, LF, FF and CR are allowed),
# and the lone surrogates some codecs produce.
_UNREADABLE_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
# Domain-name encodings. Python decodes them like a charset, but no mail text is in one.
_DOMAIN_NAME_CODECS = frozenset({"idna", "punycode"})


def _attachment_bytes(part: Message) -> bytes | None:
    """The bytes written for a part listed as an attachment, or None when it has no decodable payload."""
    payload = _stdlib_part_payload(part, charset="utf-8")
    try:
        return decode_mime_base64(payload) if isinstance(payload, str) else payload
    except (binascii.Error, UnicodeError):
        return None


def _readable_text(data: bytes, charset: str | None) -> str | None:
    """``data`` as text in its declared charset, or None when it is not readable text."""
    try:
        try:
            if charset and codecs.lookup(charset).name in _DOMAIN_NAME_CODECS:
                charset = None
            text = data.decode(charset or "utf-8")
        except UnicodeError:
            return None
        except (LookupError, ValueError):
            # Not a text codec, or not a codec name at all.
            text = data.decode("utf-8")
    except UnicodeError:
        return None
    return None if _UNREADABLE_CHARS_RE.search(text) else text


def _positions_below_isolated(tree: list[dict[str, Any]]) -> set[int]:
    """Positions in ``mime_tree`` of isolated parts and of everything below them."""
    below: set[int] = set()
    for index, entry in enumerate(tree):
        parent = entry.get("parent")
        if is_isolated_type(str(entry.get("content_type") or "")) or (
            type(parent) is int and 0 <= parent < index and parent in below
        ):
            below.add(index)
    return below


class _ListedParts:
    """The unnamed parts of attached messages that the outermost message lists, other than text.

    An attached message is parsed on its own, so its parts are matched to these
    by type and bytes, each one once. Nothing is decoded before the first match
    is asked for. Calendar parts are left out: a message with one shows no
    other text as body.
    """

    def __init__(self, candidates: list[_StdlibAttachmentCandidate]) -> None:
        self._parts = [
            c.part for c in candidates
            if c.attached and _is_unlisted_leaf(c)
            and c.part.get_content_maintype() != "text" and c.part.get_content_type() not in CALENDAR_TYPES
        ]
        self._left: Counter[tuple[str, bytes]] | None = None

    def take(self, part: Message) -> bool:
        """Whether an equal part is listed and not taken yet; takes it."""
        if not self._parts:
            return False
        if self._left is None:
            self._left = Counter(map(_text_key, self._parts))
        key = _text_key(part)
        if not self._left[key]:
            return False
        self._left[key] -= 1
        return True


def _other_body_text(
    parsed: mailparser.MailParser,
    message: Message,
    candidates: list[_StdlibAttachmentCandidate],
    listed: _ListedParts | None,
) -> str:
    """The body of a message without plain or HTML text: its other texts that can be read.

    A part that is not ``text/*`` and does not decode to readable text is left
    out when it is listed as an attachment. ``listed`` holds, for an attached
    message, the parts of attached messages the outermost message lists; each
    one left out here is taken from it. mail-parser's texts carry no type, so
    they are matched in order to the body entries of its tree, and those to the
    parts of ``message`` by position. A text without such a match is shown.
    """
    texts = list(getattr(parsed, "text_not_managed", None) or [])
    tree = getattr(parsed, "mime_tree", None)
    if not isinstance(tree, list) or not all(isinstance(entry, dict) for entry in tree):
        return _join_other_texts(texts)
    positions = [
        index for index, entry in enumerate(tree)
        if "body" in (entry.get("roles") or ())
        and str(entry.get("content_type") or "").partition("/")[2] not in {"plain", "html"}
    ]
    if len(positions) != len(texts):
        return _join_other_texts(texts)
    nodes = list(message.walk())
    parents = {child: i for i, node in enumerate(nodes) if node.is_multipart() for child in node.get_payload()}
    # Parts rebuilt from an epilogue are in no Message tree, and not listed.
    same_tree = [
        (entry.get("parent"), entry.get("content_type")) for entry in tree if not entry.get("recovered")
    ] == [(parents.get(node), node.get_content_type()) for node in nodes]
    # The parts that _ordered_attachments always lists.
    listed_parts = {
        c.index: c.part for c in candidates
        if _is_unlisted_leaf(c) and c.part.get_content_maintype() != "text"
    } if same_tree else {}
    below = _positions_below_isolated(tree)
    shown = []
    for index, text in zip(positions, texts, strict=True):
        if index in below:
            continue
        part = listed_parts.get(index)
        data = _attachment_bytes(part) if part is not None else None
        if part is not None and data is not None:
            readable = _readable_text(data, part.get_content_charset())
            if readable is not None:
                text = readable
            elif listed is None or listed.take(part):
                continue
        shown.append(text)
    return _join_other_texts(shown)


def _recovered_body_texts(parsed: mailparser.MailParser) -> tuple[list[str], list[str], list[str]] | None:
    """mail-parser's plain, HTML and other body texts, none read below an isolated part.

    For a message where mail-parser rebuilt parts from an epilogue. Those parts
    are in its body text and ``mime_tree`` only, not in any Message tree the
    top-level walk checked, so their texts are matched to the tree's body
    entries in order. Returns ``None`` when they cannot be, and the caller
    decodes the scoped walk instead.
    """
    texts = (
        list(getattr(parsed, "text_plain", None) or []),
        list(getattr(parsed, "text_html", None) or []),
        list(getattr(parsed, "text_not_managed", None) or []),
    )
    tree = getattr(parsed, "mime_tree", None)
    if not isinstance(tree, list) or not all(isinstance(entry, dict) for entry in tree):
        return None
    below = _positions_below_isolated(tree)
    if not below:
        return texts
    kept: tuple[list[str], list[str], list[str]] = ([], [], [])
    used = [0, 0, 0]
    for index, entry in enumerate(tree):
        if "body" not in (entry.get("roles") or ()):
            continue
        subtype = str(entry.get("content_type") or "").partition("/")[2]
        which = 0 if subtype == "plain" else 1 if subtype == "html" else 2
        if used[which] >= len(texts[which]):
            return None
        if index not in below:
            kept[which].append(texts[which][used[which]])
        used[which] += 1
    if used != [len(found) for found in texts]:
        return None
    return kept


def _trees_agree(tree: object, message: Message, attachments: list[dict[str, Any]]) -> bool:
    """Verify the slot and its identity in both inventories before using a shared index."""
    if not isinstance(tree, list):
        return False
    nodes = list(message.walk())
    if len(tree) != len(nodes):
        return False
    parents = {child: i for i, node in enumerate(nodes) if node.is_multipart() for child in node.get_payload()}
    seen = set()
    for index, (entry, part) in enumerate(zip(tree, nodes)):
        if (
            not isinstance(entry, dict)
            or entry.get("index") != index
            or entry.get("parent") != parents.get(part)
            or entry.get("content_type") != part.get_content_type()
            or (entry.get("filename") or "") != _declared_filename(part)
            or entry.get("content_disposition") != part.get_content_disposition()
            or (entry.get("content_id") or "") != str(part.get("Content-ID") or "")
            or (part.get_content_maintype() == "multipart" and entry.get("boundary") != part.get_boundary())
        ):
            return False
        slot = entry.get("attachment")
        if slot is not None:
            if type(slot) is not int or slot in seen or not 0 <= slot < len(attachments):
                return False
            attachment = attachments[slot]
            if (attachment["mail_content_type"] != part.get_content_type()
                    or (entry["filename"] and entry["filename"] != attachment["filename"])):
                return False
            seen.add(slot)
    return len(seen) == len(attachments)


def _append_missing_parts(
    retained: list[dict[str, Any]], additions: list[dict[str, Any]], options: dict[str, bool],
) -> None:
    """Union two attachment inventories, preserving order and multiplicity within each."""
    if not additions:
        return
    types = {p["mail_content_type"] for p in additions}

    def key(part: dict[str, Any]) -> tuple:
        kind = part["mail_content_type"]
        cid = str(part.get("content-id") or "").strip("<>")
        payload = None
        if (
            options["include_attachment_payloads"]
            or (cid and options["include_inline_data_uris"])
            or (kind in CALENDAR_TYPES and options["include_calendar_parts"])
            or is_isolated_type(kind)
        ):
            payload = part.get("payload")
            if payload is not None and part.get("content_transfer_encoding") == "base64":
                # Both extractors represent file bytes as base64, possibly folded.
                payload = "".join(payload.split())
        return kind, part["filename"], cid, payload

    available = Counter(key(p) for p in retained if p["mail_content_type"] in types)
    for part in additions:
        identity = key(part)
        if available[identity]:
            available[identity] -= 1
        else:
            retained.append(part)


def _slot_bytes(attachment: dict[str, Any]) -> bytes | None:
    """The decoded bytes of one of mail-parser's attachment entries."""
    payload = attachment.get("payload")
    if payload is None:
        return None
    if str(attachment.get("content_transfer_encoding") or "").strip().lower() == "base64":
        try:
            return decode_mime_base64(str(payload))
        except ValueError:
            return None
    charset = str(attachment.get("charset") or "utf-8").strip() or "utf-8"
    try:
        return str(payload).encode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return str(payload).encode("utf-8", errors="replace")


def _pair_isolated(
    pool: list[dict[str, Any]], paired: set[int], attachment: dict[str, Any], name: str,
) -> dict[str, Any] | None:
    """The wire entry for an isolated part that mail-parser lists as an attachment.

    Matched by type and, in turn: an explicit attachment declaring the same
    name, then the same Content-ID, then the same decoded bytes, the last two
    only for an entry that declares no other name. Each entry pairs once, so
    two distinct parts stay two attachments; one unnamed part read by both
    parsers becomes one. ``None`` when nothing matches.
    """
    kind = attachment["mail_content_type"]
    candidates = [entry for entry in pool if id(entry) not in paired and entry["mail_content_type"] == kind]
    if not candidates:
        return None
    cid = str(attachment.get("content-id") or "").strip().strip("<>")
    content: list[bytes | None] = []

    def same_bytes(entry: dict[str, Any]) -> bool:
        if not content:
            content.append(_slot_bytes(attachment))
        wire = entry.get("payload")
        return content[0] is not None and wire is not None and base64.b64decode(wire) == content[0]

    rules = (
        lambda entry: entry["wire_disposition"] == "attachment" and entry["declared_filename"] == name,
        lambda entry: bool(cid) and entry.get("wire_content_id") == cid and entry["declared_filename"] in ("", name),
        lambda entry: entry["declared_filename"] in ("", name) and same_bytes(entry),
    )
    for rule in rules:
        for entry in candidates:
            if rule(entry):
                paired.add(id(entry))
                return entry
    return None


def _fallback_attachments(
    raw: bytes, parser_parts: list[dict[str, Any]], message: Message, tree: object,
    candidates: list[_StdlibAttachmentCandidate], forwarded: dict[int, dict[str, Any]], prefer_stdlib: bool, options: dict[str, bool],
) -> list[dict[str, Any]]:
    """Keep mail-parser's attachment order and append independently recovered parts."""
    # The local tree can identify names within mail-parser even when its slots
    # differ from stdlib's. Older versions expose only the declared MIME headers.
    entries = {
        e["attachment"]: e for e in tree if isinstance(e, dict) and e.get("attachment") is not None
    } if isinstance(tree, list) else {}
    tree_shadowed = _tree_shadowed_indexes(tree)
    declared_names = set()
    listed_names: dict[str, str] = {}
    parser_calendars = []
    has_isolated = False
    nodes, shadowed = _message_nodes(message)
    for index, part in enumerate(nodes):
        kind = part.get_content_type()
        name = _declared_filename(part)
        if name:
            # Without tree metadata an entry carries mail-parser's own reading.
            listed_names[decode_header_part(part.get_filename())] = name
            declared_names.add(name)
        if kind in CALENDAR_TYPES and index not in shadowed:
            parser_calendars.append(_StdlibAttachmentCandidate(
                index, part, name, str(part.get("Content-ID") or "").strip("<>"),
                part.get_content_disposition() or "",
            ))
        has_isolated |= is_isolated_type(kind)
    listed_names.update((name, name) for name in declared_names)

    # Isolated parts with their wire bytes: the reconciled reading first, in
    # MIME order, then any that only mail-parser's own tree holds. Each one
    # replaces the slot mail-parser lists for it, if any; the rest are appended.
    wire_isolated = _isolated_attachments(raw, template=message) if has_isolated else []
    pool = list(forwarded.values())
    _append_missing_parts(pool, wire_isolated, options)
    paired: set[int] = set()

    retained = []
    for slot, attachment in enumerate(parser_parts):
        name = attachment["filename"]
        kind = attachment["mail_content_type"]
        entry = entries.get(slot)
        if entry is not None and entry.get("index") in tree_shadowed:
            continue
        if entry and entry.get("content_type") == kind and entry.get("filename") in (None, "", name):
            name = entry.get("filename") or ""
        else:
            name = listed_names.get(name, "")
        match = _pair_isolated(pool, paired, attachment, name) if is_isolated_type(kind) else None
        retained.append(match if match is not None else dict(attachment, filename=name))

    retained.extend(part for part in pool if id(part) not in paired)
    # The parser that exposes the extra calendar or named file can differ in
    # either direction. Match retained content, never a slot in the other tree.
    stdlib_extras = [
        c for c in candidates
        if prefer_stdlib or c.part.get_content_type() in CALENDAR_TYPES or _is_unlisted_leaf(c)
    ]
    for supplement in (parser_calendars, stdlib_extras):
        parts = _materialize_stdlib_attachments(supplement, **options)
        for candidate, part in zip(supplement, parts, strict=True):
            part["filename"] = candidate.filename
        _append_missing_parts(retained, parts, options)

    for index, part in enumerate(retained, 1):
        if not part["filename"] and is_opaque_type(part["mail_content_type"]):
            part["filename"] = isolated_part_name(part["mail_content_type"])
        elif not part["filename"]:
            disposition = str(part.get("content-disposition") or "").partition(";")[0].strip().lower()
            part["filename"] = generated_attachment_name(
                index, part["mail_content_type"], disposition, part.get("content-id") or "",
            )
    return retained


def _ordered_attachments(
    raw: bytes,
    parsed: mailparser.MailParser,
    message: Message,
    candidates: list[_StdlibAttachmentCandidate],
    forwarded: dict[int, dict[str, Any]],
    defects: list[PartDefect],
    **options: bool,
) -> list[dict[str, Any]]:
    parser_parts = list(parsed.attachments or [])
    named_count = sum(bool(candidate.filename) for candidate in candidates)
    prefer_stdlib = named_count > len(parser_parts)
    if prefer_stdlib:
        defects.append(_attachment_parser_disagreement_defect(
            mailparser_count=len(parser_parts), stdlib_count=named_count,
        ))
    parser_message = getattr(parsed, "message", None)
    if (
        not forwarded
        and len(parser_parts) == named_count == len(candidates)
        and all(p.get("filename") == c.filename for p, c in zip(parser_parts, candidates))
    ):
        # No positions are merged on this path. Check for calendar/message
        # nodes that mail-parser saw only inside a recovered container.
        special = Counter(
            kind for part in parser_message.walk()
            if (kind := part.get_content_type()) in CALENDAR_TYPES or is_isolated_type(kind)
        ) if isinstance(parser_message, Message) else Counter()
        if special == Counter(p["mail_content_type"] for p in parser_parts if p["mail_content_type"] in CALENDAR_TYPES):
            return parser_parts

    by_index = dict(forwarded)
    if parser_parts or isinstance(parser_message, Message):
        parser_parts, tree = _with_once_decoded_names(
            parser_parts, getattr(parsed, "mime_tree", None),
            parser_message if isinstance(parser_message, Message) else None,
        )
        if not _trees_agree(tree, message, parser_parts):
            local_message = parser_message if isinstance(parser_message, Message) else message
            return _fallback_attachments(
                raw, parser_parts, local_message, tree, candidates, forwarded, prefer_stdlib, options,
            )
        # Isolated parts come from their wire bytes (``forwarded``); nodes the
        # stdlib parser invented inside them are never listed on their own.
        shadowed = _tree_shadowed_indexes(tree)
        for entry in cast("list[dict[str, Any]]", tree):
            position = entry["attachment"]
            if position is None or is_isolated_type(entry["content_type"]) or entry["index"] in shadowed:
                continue
            attachment = parser_parts[position]
            index = entry["index"]
            if not entry["filename"]:
                attachment = dict(attachment, filename=generated_attachment_name(
                    index + 1, entry["content_type"], entry["content_disposition"], entry["content_id"],
                ))
            by_index[index] = attachment

    missing = [
        c for c in candidates
        if c.index not in by_index
        and (prefer_stdlib or c.part.get_content_type() in CALENDAR_TYPES or _is_unlisted_leaf(c))
    ]
    by_index.update(zip((c.index for c in missing), _materialize_stdlib_attachments(missing, **options), strict=True))
    return [by_index[index] for index in sorted(by_index)]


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
    _shown_texts: Counter[tuple[str, bytes]] | None = None,
    _listed_parts: _ListedParts | None = None,
) -> ParsedEmail:
    """Parse already-read bytes using the same MIME path as ``parse_eml``.

    ``source`` is provenance only: its contents are never read here. This lets
    bounded readers hash exactly the bytes that were parsed, without a second
    read of a potentially changing file or a second MIME implementation.
    ``include_calendar_parts=False`` skips decoding calendar payloads
    for callers that will not summarize them; the parts stay listed as
    attachments. ``_shown_texts`` collects the unnamed other text shown as body
    here or in an attached message, which the enclosing message must not list.
    ``_listed_parts`` holds the unnamed other parts of attached messages that the
    outermost message lists, so a section leaves out only what is kept there.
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

    sender = _resolve_sender(parsed)

    date_value: str | None
    if parsed.date is not None:
        date_value = parsed.date.isoformat()
    else:
        headers = parsed.headers or {}
        date_value = parse_date(_normalize_header_value(headers.get("Date", "")))

    stdlib_message = BytesParser(policy=policy.default).parsebytes(raw)
    subject = _wire_subject(stdlib_message)
    candidates = _collect_stdlib_attachment_candidates(stdlib_message)
    parser_message = getattr(parsed, "message", None)
    if not isinstance(parser_message, Message):
        parser_message = None
    reading = _read_body(raw, parsed, stdlib_message, parser_message)
    plain_parts, html_parts, body_sequence = reading.plain_parts, reading.html_parts, reading.sequence
    # mail-parser flattens forwarded messages, reads every message/* part as
    # body text and dual-lists named inline text. Its body fallback can also
    # contain raw calendar data. Only in these cases do we need to decode the
    # scoped body again. Also apply our charset fallback to explicitly declared
    # legacy or unsupported body codecs.
    scoped_body = reading.scoped or any(
        c.part.get_content_type() in CALENDAR_TYPES
        or (c.filename and c.disposition == "inline" and c.part.get_content_type() in {"text/plain", "text/html"})
        for c in candidates
    )
    scoped_body = scoped_body or any(
        part.get_content_charset() not in (None, "us-ascii", "utf-8")
        for part in (*plain_parts, *html_parts)
    )
    recovered_texts = None
    if not scoped_body and _EPILOGUE_RECOVERY_CATEGORIES.intersection(
        getattr(parsed, "defects_categories", None) or ()
    ):
        recovered_texts = _recovered_body_texts(parsed)
        scoped_body = recovered_texts is None
    if scoped_body:
        text_body = "\n".join(_decode_text_part(part) for part in plain_parts)
        html_bodies = [body for part in html_parts if (body := _decode_text_part(part))]
    elif recovered_texts is not None:
        plain_texts, html_texts, _ = recovered_texts
        html_bodies = [body for body in html_texts if body]
        text_body = "\n".join(plain_texts)
    else:
        html_bodies = [body for body in (parsed.text_html or []) if body]
        text_body = "\n".join(parsed.text_plain or [])
    other_text_shown = not scoped_body and not text_body and not html_bodies
    if other_text_shown:
        text_body = _other_body_text(parsed, stdlib_message, candidates, _listed_parts)
    shown_texts = (
        _texts_shown_as_body(parsed, stdlib_message if parser_message is None else parser_message)
        if other_text_shown else Counter()
    )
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

    indexed_isolated = reading.isolated

    # Attached messages and report parts in MIME order. Each report records how
    # many parsed attached messages precede it, so sections keep that order.
    embedded_parsed: list[ParsedEmail] = []
    report_parts: list[ReportPart] = []
    attached_shown: Counter[tuple[str, bytes]] = Counter()
    if _listed_parts is None:
        _listed_parts = _ListedParts(candidates)
    in_stdlib_tree = sum(1 for _ in stdlib_message.walk()) if indexed_isolated else 0
    forwards = 0
    for position, attachment in indexed_isolated.items():
        kind = attachment["mail_content_type"]
        payload = attachment["payload"]
        if kind in REPORT_TYPES:
            if payload is not None:
                report_parts.append(ReportPart(
                    content_type=kind,
                    filename=_sanitize_attachment_filename(attachment["filename"]),
                    payload=base64.b64decode(payload),
                    position=len(embedded_parsed),
                ))
            continue
        if kind not in _FORWARDED_TYPES:
            continue
        forwards += 1
        if forwards > MAX_EMBEDDED_MESSAGES or _embedded_depth >= MAX_EMBEDDED_MESSAGE_DEPTH or payload is None:
            continue
        content = base64.b64decode(payload)
        embedded_shown: Counter[tuple[str, bytes]] = Counter()
        try:
            embedded = parse_eml_bytes(
                content,
                source=source,
                include_attachment_payloads=False,
                include_inline_data_uris=include_inline_data_uris,
                include_calendar_parts=False,
                _embedded_depth=_embedded_depth + 1,
                _shown_texts=embedded_shown,
                # The parts of a forward that is base64-encoded or uuencoded, or not
                # in the stdlib tree, are not listed. An equal one belongs to another.
                _listed_parts=(
                    _ListedParts([]) if attachment.get("wire_opaque") or position >= in_stdlib_tree
                    else _listed_parts
                ),
            )
        except Exception:
            # Still recorded as an attachment; only its rendered section is lost.
            continue
        embedded.attachment_ref = AttachmentRef(
            kind, _sanitize_attachment_filename(attachment["filename"]), hashlib.sha256(content).digest(),
        )
        embedded_parsed.append(embedded)
        # This message's own tree does not hold the decoded parts of an encoded
        # forward. An equal text in it belongs to another forward.
        if not attachment.get("wire_encoded"):
            attached_shown.update(embedded_shown)

    # Each unnamed other text part ends in one place: shown as body, here or in
    # an attached message's section, or listed as an attachment.
    candidates = _without_shown_texts(candidates, shown_texts, attached=False)
    candidates = _without_shown_texts(candidates, attached_shown, attached=True)
    if _shown_texts is not None:
        _shown_texts.update(shown_texts + attached_shown)
    raw_attachments = _ordered_attachments(
        raw, parsed, stdlib_message, candidates, indexed_isolated, defects,
        include_attachment_payloads=include_attachment_payloads,
        include_inline_data_uris=include_inline_data_uris,
        include_calendar_parts=include_calendar_parts,
    )

    for part in raw_attachments:
        defects.extend(part.get("wire_defects", ()))

    return ParsedEmail(
        source=source,
        subject=subject,
        sender=sender,
        date=date_value,
        text_body=text_body or "",
        html_body=html_body,
        headers=_normalize_headers(parsed.headers or {}),
        attachments=collect_attachment_names(raw_attachments),
        attachment_parts=collect_attachment_parts(raw_attachments, defects=defects)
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
        report_parts=report_parts,
    )
