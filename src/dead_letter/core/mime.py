"""MIME parsing stage for .eml inputs."""

from __future__ import annotations

import base64
import binascii
import codecs
import functools
import hashlib
import html
import re
from bisect import bisect_left
from collections import Counter, deque
from collections.abc import Callable, Collection, Container, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.errors import InvalidHeaderDefect
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.policy import Policy
from email.policy import default as _DEFAULT_POLICY
from email.utils import collapse_rfc2231_value
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast
from unicodedata import normalize
from urllib.parse import quote

import mailparser
from mailparser.exceptions import MailParserRecursionError
from mailparser.utils import decode_header_part, get_addresses, receiveds_parsing

from dead_letter.core._flowed import decode_flowed_part, is_flowed, keep_literal_quotes
from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._html_parser import parse_html
from dead_letter.core._mime_epilogue import (
    _EpilogueEntity,
    _epilogue_chunk_texts as _epilogue_chunk_texts_impl,
    _epilogue_entities as _epilogue_entities_impl,
    _epilogue_readings as _epilogue_readings,
    _epilogue_spans as _epilogue_spans,
    _raw_headers,
    _raw_leaf,
    _recovered_chunks,
    _recovered_entity as _recovered_entity_impl,
    _restore_nested_boundaries,
    _text_part as _text_part,
    _with_boundary as _with_boundary,
)
from dead_letter.core._mime_security import (
    AMP_TYPE,
    AmpMark,
    SecurityView,
    content_id,
    content_positions,
    decoded_digest,
    holds_only_armor,
    inspect_security,
    is_inline_pgp_message,
    is_special_leaf_type,
    security_content_ids,
    special_leaves,
    unmanaged_ciphertext,
    unmanaged_notice,
)
from dead_letter.core._mime_source import (
    APPLEDOUBLE_MAGIC as APPLEDOUBLE_MAGIC,
    CandidateChangedError as CandidateChangedError,
    NotRegularFileError as NotRegularFileError,
    _O_NOFOLLOW as _O_NOFOLLOW,
    _O_NONBLOCK as _O_NONBLOCK,
    _SOURCE_OPEN_FLAGS as _SOURCE_OPEN_FLAGS,
    _SYMLINK_NOFOLLOW_ERRNOS as _SYMLINK_NOFOLLOW_ERRNOS,
    _open_regular_file,
    is_appledouble_sidecar as is_appledouble_sidecar,
)
from dead_letter.core._mime_stub import (
    LARGE_MESSAGE_THRESHOLD,
    _find_stub_spans,
    stub_large_binary_attachments,
    stub_large_binary_attachments_with_spans,
)
from dead_letter.core._unicode_hidden import (
    _ANSI_CONTROL_RE,
    _annotation_spans,
    clean_header_value,
)
from dead_letter.core.attachments import (
    CALENDAR_TYPES,
    FORWARDED_TYPES,
    REPORT_TYPES,
    TNEF_TYPES,
    _sanitize_attachment_filename,
    collect_ambiguous_inline_cids,
    collect_attachment_parts,
    collect_attachment_names,
    collect_inline_cid_data_uris_with_skips,
    collect_inline_cid_map,
    count_oversized_calendar_parts,
    decode_mime_base64,
    extract_calendar_parts,
    generated_attachment_name,
    is_isolated_type,
    is_opaque_type,
    is_tnef_entry,
    isolated_part_name,
    may_be_tnef,
)
from dead_letter.core.charset_labels import (
    MAIL_POLICY,
    _relabel_words,
    as_sent,
    bounded_header,
    decode_labelled,
    encode_labelled,
    is_not_charset,
    bounded_header_count,
    bounding,
    has_bounded_parameters,
)
from dead_letter.core.header_parser import (
    _ENCODED_WORD_RE,
    _HEADER_SPACE,
    _ascii_word,
    _decode_words,
    _is_malformed_word,
    parse_date,
    parse_subject,
)
from dead_letter.core.mime_selection import build_mime_model, select_body_candidate
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.types import (
    MAX_METADATA_ADDRESSES,
    MAX_METADATA_MESSAGE_IDS,
    AddressEntry,
    AmpInfo,
    AttachmentPart,
    AttachmentRef,
    OmissionNotice,
    OutlineAmp,
    OutlineCover,
    OutlineLeaf,
    ParsedEmail,
    PartDefect,
    ReportPart,
    SecurityOutline,
    SecurityPart,
    SequentialBodySegment,
    SequentialFallbackCandidate,
    SequentialFallbackPart,
)

if TYPE_CHECKING:
    from dead_letter.core._cfb import CompoundBudget
    from dead_letter.core._tnef import TnefOccurrence

_FORWARDED_TYPES = FORWARDED_TYPES
# Parts of a signed, encrypted or AMP message that are never text to read.
_ATTACHED_SECURITY_TYPES = frozenset({
    "application/pkcs7-mime", "application/x-pkcs7-mime", "application/pkcs7-signature",
    "application/x-pkcs7-signature", "application/pgp-signature", "application/pgp-encrypted", AMP_TYPE,
})
# mail-parser defect categories recorded when it rebuilt parts from an epilogue.
# Those parts are in its body text and mime_tree but in no Message tree.
_EPILOGUE_RECOVERY_CATEGORIES = frozenset({"MimeEpilogueDefect", "StartBoundaryNotFoundDefect"})
_MAX_EMBEDDED_MESSAGE_SLUG_LENGTH = 100
_MAX_CONTENT_ID_LENGTH = 2000
# Attached messages parsed for rendering: at most this many per message, and
# this many levels of an attached message inside an attached message. Each
# level reparses the bytes below it, so the depth bounds the total parse work.
MAX_EMBEDDED_MESSAGES = 16
MAX_EMBEDDED_MESSAGE_DEPTH = 3


def _wire_octets(value: str) -> bytes:
    """The unfolded octets of a raw header value, before any bounding."""
    return as_sent(value).replace("\r", "").replace("\n", "").encode("ascii", "surrogateescape")


def _wire_subject(message: Message) -> str:
    """Decode each original Subject once, including duplicate fields."""
    subjects = []
    for name, value in message.raw_items():
        if name.lower() != "subject":
            continue
        subject = parse_subject(_wire_octets(value))
        if subject:
            subjects.append(subject)
    return ", ".join(subjects)


_MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")
_TOKEN_RE = re.compile(r"\S+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_UNADDRESSABLE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_ADDRESS_MARK_RE = re.compile(r'\\.|["()<>@\[\],;:]', re.DOTALL)
_GROUP_PREFIX_MARK_RE = re.compile(r'\\.|["()@<>]', re.DOTALL)
_QUOTE_COMMENT_MARK_RE = re.compile(r'\\.|["()]', re.DOTALL)
_METADATA_HEADERS = frozenset({
    "from", "to", "cc", "message-id", "in-reply-to", "references", "x-gmail-labels", "x-gm-thrid",
})
# The time the email package needs grows with the square of the length of an
# address: up to 13 ms for one of this many octets.
_MAX_ADDRESS_OCTETS = 2_000
# Bounds the time for one header field over all its copies. It leaves 256 octets
# for each address a list can hold; a short address counts as the minimum, so
# text that gives no entry, such as "(),(),", is bounded too.
_MAX_ADDRESS_FIELD_OCTETS = MAX_METADATA_ADDRESSES * 256
_MIN_ADDRESS_COST = 64


def _octets_read(text: str) -> str:
    """``text`` with the raw octets the email package escaped read as UTF-8."""
    if text.isascii():
        return text
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:
        # A surrogate that a sender's charset decoded to, not an escaped octet.
        return text


def _non_quoted_spans(text: str) -> list[tuple[bool, str]]:
    """Split ``text`` into quoted strings (outside comments) vs non-quoted spans."""
    spans: list[tuple[bool, str]] = []
    start = comments = 0
    quoted = False
    for mark in _QUOTE_COMMENT_MARK_RE.finditer(text):
        token = mark[0]
        if token == '"':
            if not comments:
                if not quoted:
                    if mark.start() > start:
                        spans.append((False, text[start:mark.start()]))
                    start = mark.start()
                    quoted = True
                else:
                    spans.append((True, text[start:mark.end()]))
                    start = mark.end()
                    quoted = False
        elif quoted:
            continue
        elif token == "(":
            comments += 1
        elif token == ")":
            comments = max(0, comments - 1)
    if start < len(text):
        spans.append((quoted, text[start:]))
    return spans


def _segment_address_encoded_words(text: str) -> list[tuple[bool, str]]:
    """Decode RFC 2047 encoded words outside quoted strings, tagging which segments came from them."""
    segments: list[tuple[bool, str]] = []
    for is_quoted, chunk in _non_quoted_spans(text):
        if is_quoted or "=?" not in chunk:
            if chunk:
                segments.append((False, chunk))
            continue
        words: list[str] = []
        end = 0
        for word in _ENCODED_WORD_RE.finditer(chunk):
            if _is_malformed_word(word):
                continue
            between = chunk[end:word.start()]
            if not words or between.strip(_HEADER_SPACE):
                if words:
                    segments.append((True, _decode_words(words)))
                    words = []
                if between:
                    segments.append((False, between))
            words.append(_ascii_word(word))
            end = word.end()
        if words:
            segments.append((True, _decode_words(words)))
        if end < len(chunk):
            segments.append((False, chunk[end:]))
    return segments


def _clean_address_header_text(field_name: str, text: str) -> str:
    """Clean hidden sequences across raw text and decoded RFC 2047 words before splitting.

    Preserves decoded display-name punctuation (commas, colons, angle brackets)
    by re-encoding surviving encoded-word runs as base64 RFC 2047 words.
    """
    if "=?" not in text:
        return clean_header_value(field_name, text)
    segments = _segment_address_encoded_words(text)
    if not any(is_ew for is_ew, _ in segments):
        return clean_header_value(field_name, text)
    joined = "".join(content for _, content in segments)
    if clean_header_value(field_name, joined) == joined:
        return text
    removed = bytearray(len(joined))
    for match in _ANSI_CONTROL_RE.finditer(joined):
        removed[match.start():match.end()] = b"\x01" * (match.end() - match.start())
    for sep, end in _annotation_spans(joined).items():
        removed[sep:end] = b"\x01" * (end - sep)
    surviving: list[tuple[bool, str]] = []
    pos = 0
    for is_ew, content in segments:
        length = len(content)
        mask = removed[pos:pos + length]
        pos += length
        if 1 not in mask:
            kept = content
        elif 0 not in mask:
            continue
        else:
            kept = "".join(char for char, flag in zip(content, mask, strict=True) if not flag)
        cleaned = clean_header_value(field_name, kept)
        if not cleaned:
            continue
        if is_ew and surviving and surviving[-1][0]:
            # Merge adjacent encoded words when intervening text was removed.
            surviving[-1] = (True, surviving[-1][1] + cleaned)
        else:
            surviving.append((is_ew, cleaned))
    rebuilt: list[str] = []
    for index, (is_ew, content) in enumerate(surviving):
        if is_ew:
            if rebuilt and not rebuilt[-1][-1:].isspace() and rebuilt[-1][-1:] not in "([":
                rebuilt.append(" ")
            encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
            rebuilt.append(f"=?utf-8?b?{encoded}?=")
            if index + 1 < len(surviving) and not surviving[index + 1][1][:1].isspace() and surviving[index + 1][1][:1] not in ")],;":
                rebuilt.append(" ")
        else:
            rebuilt.append(content)
    return "".join(rebuilt)


def _is_group_prefix(prefix: str) -> bool:
    """Whether ``prefix`` before ``:`` can name an address group (no unquoted @, <, or >)."""
    if not prefix.strip():
        return False
    comments = 0
    quoted = False
    for mark in _GROUP_PREFIX_MARK_RE.finditer(prefix):
        token = mark[0]
        if token == '"':
            quoted ^= not comments
        elif quoted:
            continue
        elif token == "(":
            comments += 1
        elif token == ")":
            comments = max(0, comments - 1)
        elif comments:
            continue
        elif token in "@<>":
            return False
    return True


def _address_texts(text: str) -> Iterator[str]:
    """Split an address header at its list separators, without the names of its groups.

    One pass, so a caller can stop at a limit and one malformed address does
    not make the email package refuse the ones next to it.
    """
    start = comments = 0
    quoted = False
    in_group = False
    closer = ""  # Ends the open "<...>" or "[...]".
    after_at: int | None = None  # Position after "@" (or a comment following "@").
    last_semicolon = text.rfind(";")
    for mark in _ADDRESS_MARK_RE.finditer(text):
        token = mark[0]
        if token == '"':
            quoted ^= not comments
            if not comments:
                after_at = None
        elif quoted:
            continue
        elif token == "(":
            if not comments and after_at is not None and text[after_at:mark.start()].strip():
                after_at = None
            comments += 1
        elif token == ")":
            comments = max(0, comments - 1)
            if not comments and after_at is not None:
                after_at = mark.end()
        elif comments:
            continue
        elif closer:
            if token == closer:
                closer = ""
        elif token == "<":
            closer = ">"
            after_at = None
        elif token == "@":
            after_at = mark.end()
        elif token == "[":
            if after_at is not None and not text[after_at:mark.start()].strip():
                closer = "]"
            after_at = None
        elif token == ",":
            yield text[start:mark.start()].strip()
            start = mark.end()
            after_at = None
        elif token == ";":
            if in_group:
                yield text[start:mark.start()].strip()
                start = mark.end()
                in_group = False
            after_at = None
        elif token == ":":
            if not in_group and mark.end() <= last_semicolon and _is_group_prefix(text[start:mark.start()]):
                in_group = True
                start = mark.end()
            after_at = None
    yield text[start:].strip()


def _usable_address(item: Any) -> str:
    """The address of a mailbox the email package read, or "" when it is not usable."""
    user = _octets_read((item.username or "").strip())
    domain = _octets_read((item.domain or "").strip())
    if not (user and domain) or _CONTROL_RE.search(user + domain) or _UNADDRESSABLE_RE.search(domain):
        return ""
    addr_spec = _octets_read(item.addr_spec)
    if _CONTROL_RE.search(addr_spec):
        return ""
    if addr_spec.startswith('"'):
        return addr_spec
    if user.startswith(".") or user.endswith(".") or ".." in user:
        # Address.addr_spec drops quotes around dot-atom-invalid dot runs; restore them.
        escaped = user.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"@{domain}'
    if "@" not in user and not _UNADDRESSABLE_RE.search(user):
        return addr_spec
    return ""


def _member_entries(field_name: str, member: str) -> list[AddressEntry]:
    """The entries of one member of an address list, read as RFC 5322 defines it.

    Only a member without a syntax error gives an address. Any other keeps its
    display name or text: an address in it could be one the sender only shows.
    """
    octets = member.encode("utf-8")
    if len(octets) > _MAX_ADDRESS_OCTETS:
        name = parse_subject(member[:_MAX_ADDRESS_OCTETS].encode("utf-8"))
        return [{"name": name, "address": ""}] if name else []
    names: list[str] = []
    try:
        # As escaped octets, the form in which it reads them in encoded words too.
        header: Any = _DEFAULT_POLICY.header_fetch_parse(
            field_name, _relabel_words(octets.decode("ascii", "surrogateescape")),
        )
        mailboxes = header.addresses
        names = [name for item in mailboxes if (name := _octets_read((item.display_name or "").strip()))]
        if not any(isinstance(defect, InvalidHeaderDefect) for defect in header.defects):
            if not mailboxes:
                return []  # A comment alone.
            entries: list[AddressEntry] = []
            for item in mailboxes:
                name, address = _octets_read((item.display_name or "").strip()), _usable_address(item)
                if name or address:
                    entries.append({"name": name, "address": address})
            if entries:
                return entries
    except Exception:
        # It recurses on nested comments and has raised other errors on hostile
        # input. One unreadable address must not fail the conversion.
        pass
    name = " ".join(names)
    if not name and any(char.isalnum() for char in member):
        name = parse_subject(octets)
    return [{"name": name, "address": ""}] if name else []


def _address_metadata(
    field_name: str, values: list[str], *, strip_hidden_text: bool,
) -> tuple[list[AddressEntry], bool]:
    """Every mailbox of every copy of a header up to the limits, and whether any text was left out."""
    entries: list[AddressEntry] = []
    truncated = False
    budget = _MAX_ADDRESS_FIELD_OCTETS
    for value in values:
        text = _wire_octets(value).decode("utf-8", "replace")
        if strip_hidden_text:
            # Before the split, or an address inside a hidden sequence would become an entry.
            text = _clean_address_header_text(field_name, text)
        for member in _address_texts(text):
            if not member:
                continue
            length = len(member.encode("utf-8"))
            overlong = length > _MAX_ADDRESS_OCTETS  # Cut, and never given to the email package.
            cost = _MIN_ADDRESS_COST if overlong else max(_MIN_ADDRESS_COST, length)
            if cost > budget:
                return entries, True
            budget -= cost
            for entry in _member_entries(field_name, member):
                if len(entries) == MAX_METADATA_ADDRESSES:
                    return entries, True
                entries.append(entry)
                truncated |= overlong
    return entries, truncated


def _message_id_metadata(
    field_name: str, values: list[str], *, strip_hidden_text: bool,
) -> tuple[list[str], bool]:
    """Message identifiers of every copy of a header up to the limit, and whether more were left out."""
    identifiers: list[str] = []
    for value in values:
        text = parse_subject(_wire_octets(value))
        if strip_hidden_text:
            # Before the search, or text inside a hidden sequence would become an identifier.
            text = clean_header_value(field_name, text)
        pattern = _MESSAGE_ID_RE if _MESSAGE_ID_RE.search(text) else _TOKEN_RE
        for token in pattern.finditer(text):
            if len(identifiers) == MAX_METADATA_MESSAGE_IDS:
                return identifiers, True
            identifiers.append(token[0])
    return identifiers, False


def _first_header_text(values: list[str]) -> str | None:
    """The first copy of a header. A blank one is None and never falls through to a later copy."""
    return parse_subject(_wire_octets(values[0])) or None if values else None


def _header_metadata(message: Message, *, strip_hidden_text: bool) -> dict[str, Any]:
    """Structured address and threading headers of a message.

    With ``strip_hidden_text``, the headers that hold a list are cleaned before
    they are split; the caller cleans every value once more.
    """
    # Unparsed values: ``get_all`` would parse every copy before a limit applies.
    values: dict[str, list[str]] = {name: [] for name in _METADATA_HEADERS}
    for name, value in message.raw_items():
        if (name := name.lower()) in values:
            values[name].append(value)
    metadata: dict[str, Any] = {
        "message_id": _first_header_text(values["message-id"]),
        "gmail_labels": _first_header_text(values["x-gmail-labels"]),
        "gmail_thread_id": _first_header_text(values["x-gm-thrid"]),
    }
    truncated = False
    for field_name in ("from", "to", "cc"):
        metadata[field_name], more = _address_metadata(
            field_name, values[field_name], strip_hidden_text=strip_hidden_text,
        )
        truncated |= more
    for key, field_name in (("in_reply_to", "in-reply-to"), ("references", "references")):
        metadata[key], more = _message_id_metadata(
            field_name, values[field_name], strip_hidden_text=strip_hidden_text,
        )
        truncated |= more
    metadata["truncated"] = truncated
    return metadata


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
    depth: int = 0  # how many attached messages it is inside
    # Only recovered from an epilogue. ``index`` is then the position in
    # mail-parser's ``mime_tree``, or -1 for a part not matched to an entry of it.
    late: bool = False
    entity: _EpilogueEntity | None = None
    reading_id: int = 0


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


def _message_nodes(
    message: Message, late: Sequence[_EpilogueEntity] = (),
) -> tuple[list[Message], set[int]]:
    """The walk of ``message``, then of ``late``, and the positions in it that are shadowed."""
    nodes = [*message.walk(), *(node for entity in late for node in entity.nodes())]
    parents = {id(child): i for i, node in enumerate(nodes) if node.is_multipart() for child in node.get_payload()}
    shadowed = _shadowed_indexes([(parents.get(id(node)), node.get_content_type()) for node in nodes])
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
    # Only HTML bodies need this. Outside the try: a failed import is no blank part.
    from dead_letter.core.hidden_text import strip_hidden_html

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


def _alternative_renditions(
    nodes: list[Message], late: Sequence[_EpilogueEntity] = (),
) -> tuple[set[int], dict[int, int]]:
    """Walk positions of other text that renders a shown body, and of parts in attached messages with their depth.

    A rendition is a direct child of a ``multipart/alternative`` that also shows
    a body, directly or nested. The reader sees one HTML part of it, so each one
    must have something to show; without HTML, one plain part is enough.
    Position decides, not subtype. The ``late`` entities of the root are its
    last children. The text of any other one may not be shown, so it counts as
    no body.
    """
    index_of = {id(node): index for index, node in enumerate(nodes)}
    root_entities = [reading for entity in late if entity.at_root for reading in entity.readings()]
    parents: dict[int, int] = {}
    attached: dict[int, int] = {}
    embedded = {index_of[id(reading)] for entity in late if not entity.at_root for reading in entity.readings()}
    # Positions below an alternative that holds other text. Only the body parts
    # among them are decoded, so ordinary mail pays nothing.
    compared: set[int] = set()
    for index, node in enumerate(nodes):
        kind = node.get_content_type()
        isolated = is_isolated_type(kind)
        children = _child_parts(node) if index else [*_child_parts(node), *root_entities]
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
                attached[position] = attached.get(index, 0) + isolated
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
        # Never another rendition: it is always an attachment.
        and nodes[index].get_content_type() != AMP_TYPE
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
            is_body = "body" in (tree[index].get("roles") or ()) and not _name_was_dropped(part)
        else:
            is_body = not (
                _part_filename(part) or part.get("Content-ID") or part.get_content_disposition() == "attachment"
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


def _part_charset(part: Message) -> str | None:
    """The charset a part declares; "" for a label mail-parser's message class refuses."""
    try:
        return part.get_content_charset()
    except (LookupError, ValueError):
        return ""


def _part_filename(part: Message) -> str:
    """The email package's reading of a part's filename, also when its charset label is refused."""
    try:
        return str(part.get_filename() or "")
    except (LookupError, ValueError):
        return _declared_filename(part)


def _tree_entry(tree: object, index: int) -> dict[str, Any]:
    """The entry of a ``mime_tree`` at ``index``, or an empty one when it holds none."""
    entry = tree[index] if isinstance(tree, list) and 0 <= index < len(tree) else None
    return entry if isinstance(entry, dict) else {}


def _without_known_late_parts(
    candidates: list[_StdlibAttachmentCandidate],
    parsed: mailparser.MailParser,
    texts: mailparser.MailParser | _BodyTexts,
    *,
    other_text_shown: bool,
) -> list[_StdlibAttachmentCandidate]:
    """Drop the late parts that mail-parser lists, and the late text already shown as body.

    ``texts`` can hold another tree than ``parsed``, so only the body roles are
    read from it. A part without an entry in the tree is kept.
    """
    if not any(candidate.late for candidate in candidates):
        return candidates  # Building mime_tree decodes the attachments.
    slots, roles = getattr(parsed, "mime_tree", None), getattr(texts, "mime_tree", None)
    kept = []
    for candidate in candidates:
        if candidate.late:
            if _tree_entry(slots, candidate.index).get("attachment") is not None:
                continue
            is_body = "body" in (_tree_entry(roles, candidate.index).get("roles") or ())
            if is_body and (
                other_text_shown and _is_other_text(candidate.part)
                # Plain or HTML text with only a Content-ID is body, not a file.
                or candidate.part.get_content_type() in {"text/plain", "text/html"}
            ):
                continue
        kept.append(candidate)
    return kept


def _name_was_dropped(part: Message) -> bool:
    """Whether a part declares a filename that is missing from its shortened header fields."""
    return has_bounded_parameters(part) and not _part_filename(part).strip() and bool(_declared_filename(part))


# The declared filenames read during one parse, by the two header fields they come
# from. Both parsers' trees hold each part, and several steps ask for its name.
_DECLARED_NAMES: ContextVar[dict[tuple[str | None, str | None], str] | None] = ContextVar(
    "declared_names", default=None
)


@contextmanager
def _names_read_once() -> Iterator[None]:
    """Keep the declared filenames of a message, and of its attached ones, until it is parsed."""
    if _DECLARED_NAMES.get() is not None:
        yield
        return
    token = _DECLARED_NAMES.set({})
    try:
        yield
    finally:
        _DECLARED_NAMES.reset(token)


def _declared_filename(part: Message) -> str:
    """The filename a part declares, read once from the parameter as written.

    The message policies differ in what they decode, so the raw header is read
    here: an RFC 2231 value is final, encoded words of any other value are
    decoded once.
    """
    fields: dict[str, str] = {}
    for name, value in part.raw_items():
        if name.lower() in {"content-disposition", "content-type"}:
            fields.setdefault(name.lower(), str(as_sent(value)))
    key = fields.get("content-disposition"), fields.get("content-type")
    known = _DECLARED_NAMES.get()
    if known is None:
        return _read_filename(*key)
    if key not in known:
        known[key] = _read_filename(*key)
    return known[key]


def _read_filename(disposition: str | None, content_type: str | None) -> str:
    for header, param, raw in (
        ("content-disposition", "filename", disposition), ("content-type", "name", content_type),
    ):
        if raw is None or param not in raw.lower():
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
            if is_not_charset(value[0] or ""):
                value = ("utf-8", *value[1:])
            try:
                return collapse_rfc2231_value(value).strip()
            except ValueError:
                # A NUL in the label. Read like any other unknown one.
                return value[2].strip()
        if value is not None:
            return parse_subject(value)
    return ""


def _with_once_decoded_names(
    parser_parts: list[dict[str, Any]],
    tree: object,
    message: Message | None,
    recovered: dict[int, Message],
    *,
    loaded: bool = False,
) -> tuple[list[dict[str, Any]], object]:
    """mail-parser's attachments and ``mime_tree`` with each declared filename read once.

    mail-parser decodes encoded words in every filename, also in an RFC 2231
    value whose decoded text only looks like one. ``recovered`` holds the parts
    of a reading by index, also those in no Message tree.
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
            # A part recovered from an epilogue is in no Message tree. mail-parser
            # normalizes its disposition, which can end the name early: U+037E
            # becomes ";". Consult any retained part first, then a second reading.
            part = recovered.get(index)
            if part is None and not loaded and message is not None:
                again = _read_again(message)
                if again is not None:
                    recovered = {**recovered, **again.parts}
                loaded = True
                part = recovered.get(index)
            name = _declared_filename(part) if part is not None else ""
            if not name:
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


def _collect_stdlib_attachment_candidates(
    message: Message, late: Sequence[_EpilogueEntity] = (),
) -> list[_StdlibAttachmentCandidate]:
    """The parts of ``message`` that can be attachments, then those of its ``late`` entities.

    The parts of a late attached message are left out: they are kept in its own file only.
    """
    candidates: list[_StdlibAttachmentCandidate] = []
    nodes, shadowed = _message_nodes(message, late)
    renditions, attached = _alternative_renditions(nodes, late)
    first_late = len(nodes) - sum(1 for entity in late for _ in entity.nodes())
    positions = {part: position for entity in late for part, position in entity.positions.items()}
    known = {part for entity in late for part in entity.known}
    entity_of = {
        id(part): (entity, id(reading))
        for entity in late
        for reading in entity.readings()
        for part in reading.walk()
    }
    for index, part in enumerate(nodes):
        # Isolated parts are listed from their wire bytes, not from this tree.
        if part.is_multipart() or index in shadowed or is_isolated_type(part.get_content_type()):
            continue
        is_late = index >= first_late
        if is_late and (index in attached or id(part) in known):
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

        late_owner = entity_of.get(id(part)) if is_late else None
        candidates.append(
            _StdlibAttachmentCandidate(
                index=positions.get(id(part), -1) if is_late else index, part=part,
                filename=filename,
                content_id=content_id,
                disposition=disposition,
                attached=index in attached,
                depth=attached.get(index, 0),
                late=is_late,
                entity=late_owner[0] if late_owner is not None else None,
                reading_id=late_owner[1] if late_owner is not None else 0,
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
            payload = encode_labelled(raw_payload, charset)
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
        charset = str(_part_charset(part) or "utf-8").strip() or "utf-8"
        needs_payload = (
            include_attachment_payloads
            or (include_inline_data_uris and bool(candidate.content_id))
            or (include_calendar_parts and mail_content_type in CALENDAR_TYPES)
            # Its contents are part of the message whether or not files are written.
            or may_be_tnef(mail_content_type, candidate.filename)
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
                **({"_from_attached_message": True, "_embedded_depth": candidate.depth} if candidate.attached else {}),
                **({} if needs_payload else {"_unread_part": part}),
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
        message = BytesParser(policy=MAIL_POLICY).parsebytes(raw)
    candidates = _collect_stdlib_attachment_candidates(message)
    return _materialize_stdlib_attachments(
        candidates,
        include_attachment_payloads=include_attachment_payloads,
        include_inline_data_uris=include_inline_data_uris,
    )


def _declared_text(part: Message) -> str:
    """The text of a part in its declared charset, with its line breaks as sent."""
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""

    charset = str(_part_charset(part) or "utf-8").strip() or "utf-8"
    return decode_labelled(payload, charset)


def _decode_text_part(part: Message) -> str:
    return decode_flowed_part(part, _declared_text(part))


_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]+")


def _unwrap_flowed_texts(
    texts: list[str], plain_parts: list[Message], messages: Sequence[Message | None],
) -> tuple[list[str], bool]:
    """mail-parser's plain texts with the ``format=flowed`` ones unwrapped, and whether one may be left.

    Only the text of a part that declares the format changes, so every other
    one keeps mail-parser's reading of it. Texts are matched to parts in MIME
    order by their ASCII characters: the two readings can differ in how they
    decode others under a wrong label. A flowed body part without its text is
    reported only when a text without its part has a line that could be flowed.
    """
    expected = max(
        sum(1 for _ in _flowed_body_parts(message)) if message is not None else 0 for message in messages
    )
    if not expected and not any(map(is_flowed, plain_parts)):
        return texts, False
    unmatched: dict[str, deque[int]] = {}
    for index, text in enumerate(texts):
        unmatched.setdefault(_NON_ASCII_RE.sub("", text), deque()).append(index)
    texts = list(texts)
    read: set[int] = set()
    unwrapped = 0
    for part in plain_parts:
        if indexes := unmatched.get(_NON_ASCII_RE.sub("", _declared_text(part))):
            index = indexes.popleft()
            read.add(index)
            unwrapped += is_flowed(part)
            texts[index] = decode_flowed_part(part, texts[index])
    return texts, unwrapped < expected and any(
        " \n" in text or " \r" in text for index, text in enumerate(texts) if index not in read
    )


def _flowed_body_parts(message: Message) -> Iterator[Message]:
    """The ``format=flowed`` parts of a message that can be body, not files or parts of attached messages."""
    stack = [message]
    while stack:
        part = stack.pop()
        if part is not message and is_isolated_type(part.get_content_type()):
            continue
        if part.is_multipart():
            stack.extend(reversed(_child_parts(part)))
        elif is_flowed(part) and _is_body_text_part(part):
            yield part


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
    # A name that did not fit the limits still makes the part an attachment.
    return not _part_filename(part).strip() and not _name_was_dropped(part)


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


def _bounded_copy(part: Message) -> Message:
    """The headers of ``part`` within the limits, and the payload of a leaf, which is shared."""
    copy = EmailMessage(policy=MAIL_POLICY)
    for name, value in part.raw_items():
        copy.set_raw(name, bounded_header(name, str(as_sent(value))))
    copy.set_default_type(part.get_default_type())
    if not part.is_multipart():
        # get_payload() would decode raw octets.
        copy.set_payload(cast(str, getattr(part, "_payload", None)))
    return copy


def _isolated_attachments(
    raw: bytes, *, template: Message | tuple[type[Message], Policy] | None = None, whole_headers: bool = False,
) -> list[dict[str, Any]]:
    """Every top-level isolated part, in MIME order, with its decoded wire bytes.

    With ``whole_headers``, multiparts are split at boundaries over the header
    limits too, as mail-parser does in the parts it recovers from an epilogue.

    Attached messages are named from their Subject; other ``message/*`` parts
    and returned headers get a descriptive ``.txt`` name. A declared filename
    wins for both. ``message/external-body`` references are never resolved.
    """
    if template is None:
        parser = BytesParser(_class=_WirePart, policy=MAIL_POLICY)
    else:
        template_cls, template_policy = (
            template if isinstance(template, tuple) else (type(template), template.policy)
        )
        # Use mail-parser's own boundary handling for its recovered subparts.
        # The only change to its Message class is making message/* opaque.
        class ParserWirePart(template_cls):
            get_content_type = _WirePart.get_content_type
            get_content_maintype = _WirePart.get_content_maintype

        parser = BytesParser(
            _class=ParserWirePart, policy=template_policy if whole_headers else bounding(template_policy),
        )
    message = parser.parsebytes(raw)
    attachments = []
    for part in message.walk():
        if whole_headers:
            part = _bounded_copy(part)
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
            headers = BytesParser(policy=MAIL_POLICY).parsebytes(content or b"", headersonly=True)
            subject = headers.get("Subject", "")
            if subject and not hasattr(subject, "name"):
                # Not a header object, so the email package did not decode this long subject.
                subject = _wire_subject(headers)
            slug = slugify_subject(str(subject), fallback="forwarded-message")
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


class _HtmlAlternative(NamedTuple):
    """A ``multipart/alternative`` whose chosen branch holds HTML beside a plain one.

    ``shown`` is every part shown of the chosen branch. ``fallback_branches``
    holds, for each other branch in order, the plain parts that stand for it.
    """

    chosen_html: list[Message]
    sibling_plain: list[Message]
    shown: list[Message]
    fallback_branches: list[list[Message]]


def _walk_top_level_entity(
    part: Message,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    isolated_parts: list[Message],
    clashes: Mapping[int, _EpilogueEntity] = MappingProxyType({}),
    html_alternatives: list[_HtmlAlternative] | None = None,
    fallback_plain_parts: list[Message] | None = None,
    text_alternatives: Sequence[_HtmlAlternative] = (),
) -> list[Message]:
    """Collect body parts; return the ones a reader is shown, in order.

    The flat ``plain_parts``/``html_parts`` lists hold every body part. The
    returned display sequence follows RFC 2046: the children of
    ``multipart/alternative`` are representations of one content, so only one
    branch is kept (the last holding HTML, else the last with any body part);
    the children of every other multipart are consecutive content.
    Every ``message/*`` part and ``text/rfc822-headers`` part is collected in
    ``isolated_parts`` instead, and nothing below it is read as body.
    ``clashes`` holds, by ``id()`` of the multipart that lost them, the parts
    recovered from the epilogue of the one around it. They are read in its place.
    """
    if (clash := clashes.get(id(part))) is not None:
        return _walk_recovered_entity(
            clash,
            embedded=embedded,
            plain_parts=plain_parts,
            html_parts=html_parts,
            isolated_parts=isolated_parts,
            html_alternatives=html_alternatives,
            fallback_plain_parts=fallback_plain_parts,
            text_alternatives=text_alternatives,
        )
    content_type = part.get_content_type()
    if is_isolated_type(content_type):
        isolated_parts.append(part)
        return []

    if part.is_multipart():
        nested = embedded or content_type == "multipart/digest"
        branches: list[list[Message]] = []
        branch_plains: list[list[Message]] | None = (
            [] if content_type == "multipart/alternative" else None
        )
        branch_fallback_plains: list[list[Message]] | None = (
            [] if fallback_plain_parts is not None and content_type == "multipart/alternative" else None
        )
        for child in _child_parts(part):
            plain_start = len(plain_parts)
            child_fallback: list[Message] | None = (
                [] if branch_fallback_plains is not None else fallback_plain_parts
            )
            branches.append(
                _walk_top_level_entity(
                    child,
                    embedded=nested,
                    plain_parts=plain_parts,
                    html_parts=html_parts,
                    isolated_parts=isolated_parts,
                    clashes=clashes,
                    html_alternatives=html_alternatives,
                    fallback_plain_parts=child_fallback,
                    text_alternatives=text_alternatives,
                )
            )
            if branch_plains is not None:
                branch_plains.append(plain_parts[plain_start:])
            if branch_fallback_plains is not None and child_fallback is not None:
                branch_fallback_plains.append(child_fallback)
        return _shown_branches(
            content_type,
            branches,
            html_alternatives=html_alternatives,
            branch_plains=branch_plains,
            fallback_plain_parts=fallback_plain_parts,
            branch_fallback_plains=branch_fallback_plains,
        )

    if embedded:
        return []

    maintype, _, subtype = content_type.partition("/")
    if not _is_body_text_part(part, maintype=maintype, subtype=subtype):
        return []

    if subtype == "html":
        html_parts.append(part)
    else:
        plain_parts.append(part)
        if fallback_plain_parts is not None:
            fallback_plain_parts.append(part)
    return [part]


def _walk_recovered_entity(
    entity: _EpilogueEntity,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    isolated_parts: list[Message],
    html_alternatives: list[_HtmlAlternative] | None = None,
    fallback_plain_parts: list[Message] | None = None,
    text_alternatives: Sequence[_HtmlAlternative] = (),
) -> list[Message]:
    """``_walk_top_level_entity`` of an entity rebuilt from an epilogue.

    mail-parser's own reading, else its texts, is read when the local reading
    finds fewer body parts.
    """
    plain: list[Message] = []
    html_found: list[Message] = []
    alts_local: list[_HtmlAlternative] = []
    fallback_local: list[Message] = []
    branch = _walk_top_level_entity(
        entity.message,
        embedded=embedded,
        plain_parts=plain,
        html_parts=html_found,
        isolated_parts=[],
        html_alternatives=alts_local,
        fallback_plain_parts=fallback_local,
    )
    if entity.parser_reading is not None:
        parser_plain: list[Message] = []
        parser_html: list[Message] = []
        alts_parser: list[_HtmlAlternative] = []
        fallback_parser: list[Message] = []
        parser_branch = _walk_top_level_entity(
            entity.parser_reading,
            embedded=embedded,
            plain_parts=parser_plain,
            html_parts=parser_html,
            isolated_parts=[],
            html_alternatives=alts_parser,
            fallback_plain_parts=fallback_parser,
        )
        if len(parser_branch) > len(branch):
            branch, plain, html_found, alts_local, fallback_local = (
                parser_branch,
                parser_plain,
                parser_html,
                alts_parser,
                fallback_parser,
            )
    elif not embedded and len(entity.texts) > len(branch):
        branch = entity.texts
        plain = [part for part in branch if part.get_content_subtype() == "plain"]
        html_found = [part for part in branch if part.get_content_subtype() == "html"]
        alts_local = []
        fallback_local = list(plain)
        if text_alternatives:
            branch_ids = {id(part) for part in branch}
            known_plain = {id(part) for part in plain}
            known_fallback = {id(part) for part in fallback_local}
            covered_shown: set[int] = set()
            for found in text_alternatives:
                if not all(id(part) in branch_ids for part in found.shown):
                    continue
                for part in found.sibling_plain:
                    if id(part) not in known_plain:
                        plain.append(part)
                        known_plain.add(id(part))
                if any(id(part) in covered_shown for part in found.shown):
                    continue
                for plains in reversed(found.fallback_branches):
                    if any(_decode_text_part(part).strip() for part in plains):
                        for part in plains:
                            if id(part) not in known_fallback:
                                fallback_local.append(part)
                                known_fallback.add(id(part))
                        covered_shown.update(id(part) for part in found.shown)
                        break
    plain_parts.extend(plain)
    html_parts.extend(html_found)
    isolated_parts.extend(part for part, _ in entity.isolated)
    if html_alternatives is not None:
        html_alternatives.extend(alts_local)
    if fallback_plain_parts is not None:
        fallback_plain_parts.extend(fallback_local)
    return branch


def _child_parts(part: Message) -> list[Message]:
    """The subparts of a multipart, or of a parsed ``message/*`` part, in order."""
    if not part.is_multipart():
        return []
    return [child for child in part.get_payload() if isinstance(child, Message)]


def _shown_branches(
    content_type: str,
    branches: list[list[Message]],
    *,
    html_alternatives: list[_HtmlAlternative] | None = None,
    branch_plains: list[list[Message]] | None = None,
    fallback_plain_parts: list[Message] | None = None,
    branch_fallback_plains: list[list[Message]] | None = None,
) -> list[Message]:
    """The parts a reader is shown of a multipart, given what each child shows."""
    if content_type != "multipart/alternative":
        if fallback_plain_parts is not None and branch_fallback_plains is not None:
            for plains in branch_fallback_plains:
                fallback_plain_parts.extend(plains)
        return [shown for branch in branches for shown in branch]
    chosen_index: int | None = None
    chosen: list[Message] = []
    chosen_has_html = False
    for index in range(len(branches) - 1, -1, -1):
        branch = branches[index]
        if any(shown.get_content_subtype() == "html" for shown in branch):
            chosen_index = index
            chosen = branch
            chosen_has_html = True
            break
        if branch and not chosen:
            chosen_index = index
            chosen = branch
    if chosen_has_html and html_alternatives is not None and chosen_index is not None:
        chosen_html = [part for part in chosen if part.get_content_subtype() == "html"]
        if branch_plains is not None:
            sibling_plain = [
                part
                for index, plains in enumerate(branch_plains)
                if index != chosen_index
                for part in plains
            ]
        else:
            sibling_plain = [
                part
                for index, branch in enumerate(branches)
                if index != chosen_index
                for part in branch
                if part.get_content_subtype() == "plain"
            ]
        if chosen_html and sibling_plain:
            other_plains = (
                branch_fallback_plains
                if branch_fallback_plains is not None
                else [[part for part in branch if part.get_content_subtype() == "plain"] for branch in branches]
            )
            html_alternatives.append(_HtmlAlternative(
                chosen_html,
                sibling_plain,
                chosen,
                [plains for index, plains in enumerate(other_plains) if index != chosen_index and plains],
            ))
    if fallback_plain_parts is not None and branch_fallback_plains is not None and chosen_index is not None:
        if branch_fallback_plains[chosen_index]:
            fallback_plain_parts.extend(branch_fallback_plains[chosen_index])
        else:
            for index in range(len(branch_fallback_plains) - 1, -1, -1):
                if index != chosen_index and branch_fallback_plains[index]:
                    fallback_plain_parts.extend(branch_fallback_plains[index])
                    break
    return chosen


def _has_empty_html_alternative(
    html_alternatives: Sequence[_HtmlAlternative],
) -> bool:
    """Return True if any chosen multipart/alternative HTML branch has no non-empty shown part while a sibling plain branch is non-empty."""
    for _chosen_html, sibling_plain, shown, _fallbacks in html_alternatives:
        if not any(_decode_text_part(part).strip() for part in shown):
            if any(_decode_text_part(part).strip() for part in sibling_plain):
                return True
    return False


def _top_isolated(message: Message) -> list[Message]:
    """Isolated parts of ``message`` that are not inside another one, in walk order."""
    return _own_isolated(message, set())


def _own_isolated(message: Message, excluded_roots: set[int]) -> list[Message]:
    """Top-level isolated parts of ``message``, stopping before subtrees owned elsewhere."""
    found: list[Message] = []
    pending = [message]
    while pending:
        part = pending.pop()
        if part is not message and id(part) in excluded_roots:
            continue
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


def _recovered_leaves(part: Message, clashes: Mapping[int, _EpilogueEntity], *, embedded: bool) -> int:
    """Body and isolated parts a top-level walk of ``part`` finds."""
    plain: list[Message] = []
    html_parts: list[Message] = []
    isolated: list[Message] = []
    _walk_top_level_entity(
        part, embedded=embedded, plain_parts=plain, html_parts=html_parts, isolated_parts=isolated, clashes=clashes,
    )
    return len(plain) + len(html_parts) + len(isolated)


def _walk_reconciled(
    part: Message,
    other: Message,
    *,
    embedded: bool,
    plain_parts: list[Message],
    html_parts: list[Message],
    isolated_parts: list[Message],
    clashes: Mapping[int, _EpilogueEntity],
    html_alternatives: list[_HtmlAlternative] | None = None,
    fallback_plain_parts: list[Message] | None = None,
    text_alternatives: Sequence[_HtmlAlternative] = (),
) -> list[Message]:
    """``_walk_top_level_entity`` over two readings of one message, branch by branch.

    ``part`` is the stdlib reading and ``other`` mail-parser's. Where they
    agree, their children are compared in turn. Where a malformed boundary
    makes them diverge, the reading of that branch with more body and
    isolated parts is walked (the stdlib one on a tie), so neither parser's
    recovery of one branch costs the parts the other recovered elsewhere.
    """
    sinks: dict[str, Any] = {
        "plain_parts": plain_parts,
        "html_parts": html_parts,
        "isolated_parts": isolated_parts,
        "clashes": clashes,
        "html_alternatives": html_alternatives,
        "fallback_plain_parts": fallback_plain_parts,
        "text_alternatives": text_alternatives,
    }
    if id(other) in clashes:
        return _walk_top_level_entity(other, embedded=embedded, **sinks)
    if not _same_reading(part, other):
        if _recovered_leaves(other, clashes, embedded=embedded) > _recovered_leaves(part, clashes, embedded=embedded):
            part = other
        return _walk_top_level_entity(part, embedded=embedded, **sinks)
    content_type = part.get_content_type()
    if is_isolated_type(content_type) or not part.is_multipart():
        return _walk_top_level_entity(part, embedded=embedded, **sinks)
    nested = embedded or content_type == "multipart/digest"
    branches: list[list[Message]] = []
    branch_plains: list[list[Message]] | None = (
        [] if content_type == "multipart/alternative" else None
    )
    branch_fallback_plains: list[list[Message]] | None = (
        [] if fallback_plain_parts is not None and content_type == "multipart/alternative" else None
    )
    for child, match in zip(_child_parts(part), _child_parts(other), strict=True):
        plain_start = len(plain_parts)
        child_fallback: list[Message] | None = (
            [] if branch_fallback_plains is not None else fallback_plain_parts
        )
        child_sinks = dict(sinks, fallback_plain_parts=child_fallback)
        branches.append(
            _walk_reconciled(child, match, embedded=nested, **child_sinks)
        )
        if branch_plains is not None:
            branch_plains.append(plain_parts[plain_start:])
        if branch_fallback_plains is not None and child_fallback is not None:
            branch_fallback_plains.append(child_fallback)
    return _shown_branches(
        content_type,
        branches,
        html_alternatives=html_alternatives,
        branch_plains=branch_plains,
        fallback_plain_parts=fallback_plain_parts,
        branch_fallback_plains=branch_fallback_plains,
    )


def _wire_entries(
    parts: list[Message], wire: list[dict[str, Any]], *, strict: bool = False,
) -> dict[int, dict[str, Any]]:
    """The wire attachment of each top-level isolated part, keyed by ``id()`` of the part."""
    if [part.get_content_type() for part in parts] != [entry["mail_content_type"] for entry in wire]:
        if strict:
            raise ValueError("isolated MIME parts do not match their wire entities")
        return {}
    return {id(part): entry for part, entry in zip(parts, wire, strict=True)}


def _has_named_inline_text(entity: _EpilogueEntity, chunk: list[dict[str, Any]]) -> bool:
    """Whether a recovered text part is a named inline file, or lost its name to the header limits.

    ``chunk`` also tells for a part in a container that could not be read again.
    """
    return any(
        entry.get("content_type") in {"text/plain", "text/html"}
        and entry.get("content_disposition") == "inline"
        and (entry.get("attachment") is not None or "attachment" in (entry.get("roles") or ()))
        for entry in chunk
    ) or any(
        not part.is_multipart()
        and part.get_content_type() in {"text/plain", "text/html"}
        and (
            (_part_filename(part).strip() and str(part.get_content_disposition() or "").strip().lower() == "inline")
            or _name_was_dropped(part)
        )
        for part in entity.nodes()
    )


def _tree_positions(root: Message, chunk: list[dict[str, Any]]) -> dict[int, int]:
    """The ``mime_tree`` position of each part of ``root``, by ``id()``, by place and declared identity.

    Only for a mail-parser that does not retain its parts. An entry tells
    nothing of the bytes, so a part that differs in any other way is left out.
    """
    children: dict[object, list[dict[str, Any]]] = {}
    for entry in chunk[1:]:
        children.setdefault(entry.get("parent"), []).append(entry)
    positions: dict[int, int] = {}
    pending = [(root, chunk[0])]
    while pending:
        part, entry = pending.pop()
        index = entry.get("index")
        if (
            not isinstance(index, int)
            or entry.get("content_type") != part.get_content_type()
            or entry.get("content_disposition") != part.get_content_disposition()
            or normalize("NFC", _declared_filename(part)) != normalize("NFC", entry.get("filename") or "")
            or normalize("NFC", str(part.get("Content-ID") or ""))[:_MAX_CONTENT_ID_LENGTH]
            != (entry.get("content_id") or "")[:_MAX_CONTENT_ID_LENGTH]
        ):
            continue
        parts, entries = _child_parts(part), children.get(index, [])
        if len(parts) != len(entries):
            continue
        positions[id(part)] = index
        pending.extend(zip(parts, entries))
    return positions


def _match_parser_reading(
    entity: _EpilogueEntity, chunk: list[dict[str, Any]], retained: dict[int, Message],
) -> None:
    """Find the parts of ``entity`` in mail-parser's tree, and add the parts only mail-parser has.

    The two readings can differ where a boundary is not ASCII, ambiguous or over
    the header limits. Then neither one is right for all mail: mail-parser's is
    added beside the local ones, whose parts are known when their headers and
    bytes are in an earlier reading.
    """
    parts = [part for entry in chunk if (part := retained.get(cast(int, entry.get("index")))) is not None]
    if len(parts) == len(chunk):
        nodes = list(entity.message.walk())
        if len(nodes) == len(parts) and all(
            (
                len(_child_parts(node)) == len(_child_parts(part))
                and node.get_content_type() == entry.get("content_type")
                and (
                    not is_isolated_type(node.get_content_type())
                    or _raw_headers(node) == _raw_headers(_bounded_copy(part))
                )
            )
            if node.is_multipart() and part.is_multipart() else _raw_leaf(node) == _raw_leaf(part)
            for node, part, entry in zip(nodes, parts, chunk)
        ):
            entity.positions = {id(node): entry["index"] for node, entry in zip(nodes, chunk)}
        else:
            _add_parser_reading(entity, chunk, parts)
    elif entity.data:
        entity.positions = _tree_positions(entity.message, chunk)
    first, *others = entity.readings()
    first_items = (
        [(node, entity.positions.get(id(node))) for node in first.walk()]
        if entity.parser_reading is None
        else [(part, entry.get("index")) for part, entry in zip(parts, chunk, strict=True)]
    )
    found: dict[tuple[object, object], list[int | None]] = {}
    for node, pos in first_items:
        found.setdefault(_raw_leaf(node), []).append(pos if isinstance(pos, int) else None)
    for reading in others:
        leaves = [node for node in reading.walk() if not node.is_multipart()]
        left = {key: list(values) for key, values in found.items()}
        claimed: set[int] = set()
        for node in leaves:
            # A multipart that only an earlier reading split is a leaf here.
            for key in (_raw_leaf(node), (_raw_headers(node), None)):
                positions_for_key = left.get(key)
                if positions_for_key:
                    pos = positions_for_key.pop()
                    if pos is not None:
                        claimed.add(pos)
                    entity.known.add(id(node))
                    break
        if claimed:
            entity.claimed_positions[id(reading)] = claimed
        for key, count in Counter(map(_raw_leaf, leaves)).items():
            existing = found.setdefault(key, [])
            if count > len(existing):
                existing.extend([None] * (count - len(existing)))


def _add_parser_reading(entity: _EpilogueEntity, chunk: list[dict[str, Any]], parts: list[Message]) -> None:
    """Rebuild mail-parser's reading of ``entity`` from its parts, down to the first isolated ones."""
    containers: dict[object, Message] = {}
    for part, entry in zip(parts, chunk, strict=True):
        parent = containers.get(entry.get("parent"))
        if parent is None and entry is not chunk[0]:
            continue  # In an attached message or another isolated part.
        copy = _bounded_copy(part)
        if parent is None:
            entity.parser_reading = copy
        else:
            parent.attach(copy)
        if part.is_multipart() and not is_isolated_type(copy.get_content_type()):
            containers[entry["index"]] = copy
        entity.positions[id(copy)] = entry["index"]


def _find_isolated(entity: _EpilogueEntity) -> None:
    """Pair the top-level isolated parts of all readings of ``entity`` with their wire attachments."""
    wires: dict[int, dict[str, Any]] = {}
    top = _top_isolated(entity.message)
    if top:
        restored_roots = {id(root_node) for root_node, _ in entity.wire_sources[1:]}
        for root_node, wire_bytes in reversed(entity.wire_sources):
            sub_isolated = _own_isolated(root_node, restored_roots)
            if not sub_isolated:
                continue
            for part_id, entry in _wire_entries(
                sub_isolated, _isolated_attachments(wire_bytes, template=root_node),
            ).items():
                wires.setdefault(part_id, entry)
    entity.isolated = [(part, wires[id(part)]) for part in top if id(part) in wires]
    if entity.parser_reading is not None and (top := _top_isolated(entity.parser_reading)):
        _add_isolated(
            entity, top, _isolated_attachments(entity.data, template=_mailparser_template(), whole_headers=True),
        )
    if entity.other_reading is not None and (top := _top_isolated(entity.other_reading)):
        _add_isolated(entity, top, _isolated_attachments(entity.data, template=entity.other_reading))


def _add_isolated(entity: _EpilogueEntity, parts: list[Message], wire: list[dict[str, Any]]) -> None:
    """Add the isolated parts of another reading of ``entity`` that it does not hold yet."""
    def key(entry: dict[str, Any]) -> tuple[str, str, str, str | None]:
        return entry["mail_content_type"], entry["filename"], entry.get("wire_content_id") or "", entry["payload"]

    entries = _wire_entries(parts, wire)
    held = Counter(key(entry) for _, entry in entity.isolated)
    for part in parts:
        entry = entries.get(id(part))
        if entry is None:
            continue
        if held[key(entry)]:
            held[key(entry)] -= 1
        else:
            entity.isolated.append((part, entry))


def _epilogue_chunk_texts(
    chunk: list[dict[str, Any]],
    found: dict[int, tuple[int, str]],
    hidden: set[int],
    text_alternatives: list[_HtmlAlternative] | None = None,
) -> list[Message]:
    return _epilogue_chunk_texts_impl(
        chunk, found, hidden,
        shown_branches=functools.partial(_shown_branches, html_alternatives=text_alternatives),
    )


def _epilogue_entities(
    parsed: mailparser.MailParser,
    texts_as_sent: mailparser.MailParser | _BodyTexts | None,
    parser_message: Message | None,
    text_alternatives: list[_HtmlAlternative] | None = None,
) -> list[_EpilogueEntity]:
    return _epilogue_entities_impl(
        parsed,
        texts_as_sent,
        parser_message,
        texts_by_entry=_texts_by_entry,
        positions_below_isolated=_positions_below_isolated,
        retained_parts=_retained_parts,
        shown_branches=functools.partial(_shown_branches, html_alternatives=text_alternatives),
        build_entity=_recovered_entity,
    )


def _recovered_entity(
    message: Message,
    data: bytes,
    wire_sources: list[tuple[Message, bytes]],
    chunk: list[dict[str, Any]],
    retained: dict[int, Message],
    *,
    texts: list[Message],
    at_root: bool = True,
    other_reading: Message | None = None,
) -> _EpilogueEntity:
    return _recovered_entity_impl(
        message,
        data,
        wire_sources,
        chunk,
        retained,
        texts=texts,
        at_root=at_root,
        other_reading=other_reading,
        match_parser_reading=_match_parser_reading,
        find_isolated=_find_isolated,
        has_named_inline_text=_has_named_inline_text,
    )


@dataclass(slots=True)
class _BodyReading:
    """What a reader is shown of a message, and its isolated parts with their wire bytes.

    ``isolated`` maps a sort key (the stdlib walk position, or a position past
    the walk for a part only mail-parser or the epilogue holds) to the wire
    attachment, in MIME order. ``scoped`` is true when either parser's tree or
    a recovered epilogue entity holds an isolated part, so the body must be
    decoded from ``plain_parts`` and ``html_parts`` rather than taken from
    mail-parser's flat text. ``bounded_epilogue`` counts the header fields that
    were shortened or changed in recovered epilogue entities. ``recovered`` holds
    those, and the multiparts whose own boundary closed the one around them.
    """

    plain_parts: list[Message]
    html_parts: list[Message]
    sequence: list[Message]
    isolated: dict[int, dict[str, Any]]
    scoped: bool
    bounded_epilogue: int
    recovered: list[_EpilogueEntity]
    html_alternatives: tuple[_HtmlAlternative, ...] = ()
    fallback_plain_parts: tuple[Message, ...] = ()


def _read_body(
    raw: bytes,
    parsed: mailparser.MailParser,
    texts_as_sent: mailparser.MailParser | _BodyTexts | None,
    stdlib_message: Message,
    parser_message: Message | None,
) -> _BodyReading:
    """Body parts and isolated parts from both parsers' trees and any recovered epilogue."""
    plain_parts: list[Message] = []
    html_parts: list[Message] = []
    isolated: list[Message] = []
    html_alternatives: list[_HtmlAlternative] = []
    fallback_plain_parts: list[Message] = []
    sinks: dict[str, Any] = {
        "plain_parts": plain_parts,
        "html_parts": html_parts,
        "isolated_parts": isolated,
        "html_alternatives": html_alternatives,
        "fallback_plain_parts": fallback_plain_parts,
    }
    # Epilogue entities are read only when neither tree holds them: both
    # parsers must have ended the root at the same close delimiter.
    # Alternatives among texts that only mail-parser recovered, kept if shown.
    text_alternatives: list[_HtmlAlternative] = []
    epilogue = (
        _epilogue_entities(parsed, texts_as_sent, parser_message, text_alternatives)
        if parser_message is not None and stdlib_message.epilogue == parser_message.epilogue
        else []
    )
    stdlib_isolated = _top_isolated(stdlib_message)
    parser_isolated = _top_isolated(parser_message) if parser_message is not None else []
    clashes = _clash_entities(parsed, texts_as_sent, stdlib_message, parser_message, text_alternatives)
    sinks["text_alternatives"] = text_alternatives
    recovered = [*epilogue, *clashes.values()]
    scoped = (
        bool(stdlib_isolated or parser_isolated)
        or any(_top_isolated(reading) for entity in recovered for reading in entity.readings())
        or any(entity.has_named_text for entity in recovered)
    )
    if parser_message is None or not (scoped or clashes):
        sequence = _walk_top_level_entity(stdlib_message, embedded=False, **sinks)
    else:
        sequence = _walk_reconciled(stdlib_message, parser_message, embedded=False, clashes=clashes, **sinks)
        # The other reading of a branch can hold more than one with a clash.
        walked = {id(part) for part in isolated}
        isolated.extend(part for clash in clashes.values() for part, _ in clash.isolated if id(part) not in walked)
    # Recovered epilogue entities follow the root's own children, respecting
    # the root container's semantics (alternative selection vs sequential vs digest).
    root_type = stdlib_message.get_content_type()
    wires = {id(part): entry for entity in recovered for part, entry in entity.isolated}
    epilogue_branches: list[list[Message]] = []
    epilogue_branch_plains: list[list[Message]] | None = (
        [list(plain_parts)] if root_type == "multipart/alternative" else None
    )
    epilogue_fallback_plains: list[list[Message]] | None = (
        [list(fallback_plain_parts)] if root_type == "multipart/alternative" else None
    )
    for entity in epilogue:
        plain_start = len(plain_parts)
        entity_fallback: list[Message] = []
        entity_sinks = dict(sinks, fallback_plain_parts=entity_fallback)
        epilogue_branches.append(
            _walk_recovered_entity(entity, embedded=root_type == "multipart/digest", **entity_sinks)
        )
        if epilogue_branch_plains is not None:
            epilogue_branch_plains.append(plain_parts[plain_start:])
        if epilogue_fallback_plains is not None:
            epilogue_fallback_plains.append(entity_fallback)
        else:
            fallback_plain_parts.extend(entity_fallback)
    if epilogue_branches:
        merged_fallback: list[Message] | None = [] if epilogue_fallback_plains is not None else None
        sequence = _shown_branches(
            root_type,
            [sequence, *epilogue_branches],
            html_alternatives=html_alternatives,
            branch_plains=epilogue_branch_plains,
            fallback_plain_parts=merged_fallback,
            branch_fallback_plains=epilogue_fallback_plains,
        )
        if merged_fallback is not None:
            fallback_plain_parts = merged_fallback
    if text_alternatives:
        # They come first: an alternative around one of them was recorded above.
        shown_ids = {id(part) for part in sequence}
        html_alternatives[:0] = [
            found for found in text_alternatives if all(id(part) in shown_ids for part in found.shown)
        ]
    bounded = sum(bounded_header_count(entity.message) for entity in recovered)
    if not scoped:
        return _BodyReading(
            plain_parts,
            html_parts,
            sequence,
            {},
            scoped=False,
            bounded_epilogue=bounded,
            recovered=recovered,
            html_alternatives=tuple(html_alternatives),
            fallback_plain_parts=tuple(fallback_plain_parts),
        )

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
    return _BodyReading(
        plain_parts,
        html_parts,
        sequence,
        indexed,
        scoped=True,
        bounded_epilogue=bounded,
        recovered=recovered,
        html_alternatives=tuple(html_alternatives),
        fallback_plain_parts=tuple(fallback_plain_parts),
    )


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


def _sequential_body_segments(
    sequence: list[Message],
    html_alternatives: Sequence[_HtmlAlternative],
    *,
    text_body_part_ids: Container[int] | None = None,
    text_body_part_counts: Counter[str] | None = None,
) -> tuple[SequentialBodySegment, ...]:
    """The consecutive body parts as sent, with enclosing plain fallbacks for each HTML branch.

    Empty for a single part or only text/plain. Blank parts are left out, unless
    a plain alternative stands for them. Which parts are visible is only known
    after hidden text and images are filtered, so nothing is resolved here.
    """
    if len(sequence) < 2 or not any(part.get_content_subtype() == "html" for part in sequence):
        return ()
    shown_ids = {id(part) for part in sequence}
    part_numbers: dict[int, int] = {}
    part_in_text_body: dict[int, bool] = {}
    remaining_counts = Counter(text_body_part_counts) if text_body_part_counts is not None else None

    def register_plain(part: Message, text: str) -> tuple[int, bool]:
        key = id(part)
        if key in part_numbers:
            return part_numbers[key], part_in_text_body[key]
        number = len(part_numbers)
        part_numbers[key] = number
        if text_body_part_ids is not None:
            present = key in text_body_part_ids
        elif remaining_counts is not None:
            if remaining_counts[text] > 0:
                remaining_counts[text] -= 1
                present = True
            else:
                present = False
        else:
            present = True
        part_in_text_body[key] = present
        return number, present

    decoded_sequence: list[tuple[Message, str, str]] = [
        (part, part.get_content_subtype(), _decode_text_part(part)) for part in sequence
    ]
    plain_seq_meta: dict[int, tuple[int, bool]] = {}
    for part, subtype, text in decoded_sequence:
        if subtype != "html":
            plain_seq_meta[id(part)] = register_plain(part, text)

    member_alternatives: dict[int, list[int]] = {}
    member_fallbacks: dict[int, list[SequentialFallbackCandidate]] = {}
    fallback_plain_by_alt: dict[int, str] = {}
    # Inner alternatives come first; keep every enclosing candidate so the
    # pipeline resolves bottom-up and falls outward if an inner fallback cleans
    # to empty.
    for number, alternative in enumerate(html_alternatives):
        members = [id(part) for part in alternative.shown]
        if any(member not in shown_ids for member in members):
            continue
        candidate_branches: list[tuple[SequentialFallbackPart, ...]] = []
        for plains in reversed(alternative.fallback_branches):
            branch_parts: list[SequentialFallbackPart] = []
            has_text = False
            for plain_part in plains:
                decoded = _decode_text_part(plain_part)
                if decoded.strip():
                    has_text = True
                part_id, in_body = register_plain(plain_part, decoded)
                branch_parts.append(SequentialFallbackPart(decoded, part_id, in_body))
            if has_text:
                candidate_branches.append(tuple(branch_parts))
        if not candidate_branches:
            continue
        candidate = SequentialFallbackCandidate(number, tuple(candidate_branches))
        # Materialize the compatibility fallback string once per alternative so
        # multi-member HTML branches share a single object (no N * L growth).
        fallback_plain_by_alt[number] = _join_other_texts([p.text for p in candidate_branches[0]])
        for member in members:
            member_alternatives.setdefault(member, []).append(number)
            member_fallbacks.setdefault(member, []).append(candidate)

    segments: list[SequentialBodySegment] = []
    for part, subtype, text in decoded_sequence:
        key = id(part)
        alts = tuple(member_alternatives.get(key, ()))
        inner_alt = alts[0] if alts else None
        if subtype == "html":
            cands = tuple(member_fallbacks.get(key, ()))
            fallback_plain = fallback_plain_by_alt[cands[0].alternative] if cands else None
            if text.strip() or cands:
                segments.append(
                    SequentialBodySegment(
                        "html", text, fallback_plain, inner_alt,
                        alternatives=alts, fallbacks=cands,
                    )
                )
        elif text.strip():
            part_id, in_body = plain_seq_meta[key]
            segments.append(
                SequentialBodySegment(
                    "plain", text, None, inner_alt,
                    alternatives=alts, part_id=part_id, in_text_body=in_body,
                )
            )
    if len(segments) < 2 or not any(segment.kind == "html" for segment in segments):
        return ()
    return tuple(segments)


def _join_other_texts(texts: list[str]) -> str:
    """Other texts shown together as body, one blank line apart.

    ``parsed.body`` puts a literal delimiter line between them, which a reader
    cannot tell from the sender's own text.
    """
    return keep_literal_quotes(_joined_by_blank_lines, texts)


def _joined_by_blank_lines(texts: Sequence[str]) -> str:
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
            if charset and is_not_charset(charset):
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


def _positions_strictly_below_isolated(tree: list[dict[str, Any]]) -> dict[int, int]:
    """Positions in ``mime_tree`` strictly below an isolated ``message/*`` part, with the number of those."""
    below: list[int] = []  # How many isolated parts each position is, or is in.
    strictly_below: dict[int, int] = {}
    for index, entry in enumerate(tree):
        parent = entry.get("parent")
        depth = below[parent] if type(parent) is int and 0 <= parent < index else 0
        if depth:
            strictly_below[index] = depth
        below.append(depth + is_isolated_type(str(entry.get("content_type") or "")))
    return strictly_below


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
    parsed: mailparser.MailParser | _BodyTexts,
    message: Message,
    candidates: list[_StdlibAttachmentCandidate],
    listed: _ListedParts | None,
) -> str:
    """The body of a message without plain or HTML text: its other texts that can be read.

    A part that is not ``text/*`` and does not decode to readable text is left
    out when it is listed as an attachment. ``listed`` holds, for an attached
    message, the parts of attached messages the outermost message lists; each
    one left out here is taken from it. The outermost message never lists the
    late parts of an attached one. mail-parser's texts carry no type, so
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
    # Parts rebuilt from an epilogue are in no Message tree.
    same_tree = [
        (entry.get("parent"), entry.get("content_type")) for entry in tree if not entry.get("recovered")
    ] == [(parents.get(node), node.get_content_type()) for node in nodes]
    # The parts that _ordered_attachments always lists.
    listed_parts = {
        c.index: c for c in candidates
        if (c.late or same_tree) and _is_unlisted_leaf(c) and c.part.get_content_maintype() != "text"
    }
    below = _positions_below_isolated(tree)
    shown = []
    for index, text in zip(positions, texts, strict=True):
        if index in below or (same_tree and index < len(nodes) and _name_was_dropped(nodes[index])):
            continue
        found = listed_parts.get(index)
        if found is not None and found.part.get_content_type() in TNEF_TYPES:
            continue  # Never text to read, also when it is damaged.
        data = _attachment_bytes(found.part) if found is not None else None
        if found is not None and data is not None:
            readable = _readable_text(data, _part_charset(found.part))
            if readable is not None:
                text = readable
            elif listed is None or (not found.late and listed.take(found.part)):
                continue
        shown.append(text)
    return _join_other_texts(shown)


def _is_punycode(label: str) -> bool:
    """Whether ``label`` names Python's quadratic punycode codec."""
    try:
        return codecs.lookup(label.encode("ascii", "ignore").decode("ascii")).name == "punycode"
    except (LookupError, ValueError):
        return False


def _decoded_as_sent(part: Message, payload: object, charset: str) -> str:
    """The body text mail-parser reads from the bytes of a part, before it normalizes the text.

    Normalizing takes quadratic time for a run of combining marks on some Python versions.
    """
    if not isinstance(payload, bytes):
        return ""
    encoding = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
    if payload.isascii() and encoding in {"", "7bit", "8bit"}:
        return payload.decode("ascii")
    if _is_punycode(charset):
        return payload.decode("utf-8", "replace")
    try:
        text = payload.decode(charset)
        text.encode("utf-8")
    except (LookupError, ValueError):
        return payload.decode("utf-8", "replace")
    return text


class _SentTextParser(mailparser.MailParser):
    """mail-parser with body text as the characters each part decodes to.

    mail-parser normalizes the text it decodes to NFC, which can remove or write
    HTML, CSS and Markdown syntax: ">" and U+0338 become one character, U+037E
    becomes ";" and U+1FEF a backtick.
    """

    def __init__(self, message: Message) -> None:
        # Every part by its index in mime_tree, also those in no Message tree.
        self.parts: dict[int, Message] = {}
        # Every body text as decoded here, to tell whether mail-parser used them.
        self.decoded: Counter[str] = Counter()
        super().__init__(message)

    def _decode_part_headers(self, part: Message, part_index: int) -> None:
        self.parts[part_index] = part
        super()._decode_part_headers(part, part_index)

    def _decode_body_payload(self, part: Message, payload: object, charset: str, part_index: int) -> str:
        # The first reading of the message has recorded the defects.
        text = _decoded_as_sent(part, payload, charset)
        self.decoded[text] += 1
        return text


def _read_again(message: Message) -> _SentTextParser | None:
    """The second reading, or ``None`` when mail-parser's own methods no longer fit the class."""
    try:
        return _SentTextParser(message)
    except Exception:
        return None


@dataclass(slots=True)
class _BodyTexts:
    """The body texts of a mail-parser reading, decoded here."""

    text_plain: list[str]
    text_html: list[str]
    text_not_managed: list[str]
    mime_tree: object


def _all_texts(reading: mailparser.MailParser) -> tuple[list[str], list[str], list[str]]:
    return list(reading.text_plain or []), list(reading.text_html or []), list(reading.text_not_managed or [])


def _with_texts_as_sent(parsed: mailparser.MailParser) -> mailparser.MailParser | _BodyTexts | None:
    """A reading whose body texts are not normalized: ``parsed`` itself when none was changed.

    Otherwise the message is read a second time. That relies on methods
    mail-parser can rename or change in any release, so its texts are used only
    when each one is a text ``_SentTextParser`` decoded. If not, the parts
    mail-parser reads as body are decoded here. ``None`` when these are not
    known: the caller decodes the scoped walk.
    """
    message = getattr(parsed, "message", None)
    if not isinstance(message, Message):
        return None
    if not any(_all_texts(parsed)) or _texts_are_as_sent(parsed, message):
        return parsed
    sent = _read_again(message)
    if sent is not None:
        texts = _all_texts(sent)
        if (
            [len(kind) for kind in texts] == [len(kind) for kind in _all_texts(parsed)]
            and Counter(text for kind in texts for text in kind) <= sent.decoded
        ):
            return sent
    return _texts_decoded_here(parsed, message)


def _texts_are_as_sent(parsed: mailparser.MailParser, message: Message) -> bool:
    """Whether every body text is, character for character, what its own part decodes to.

    False as well when a text has no part in the tree of ``message``.
    """
    nodes = list(message.walk())
    plain, html_texts, other = _all_texts(parsed)
    if (
        not other
        and not any(node.epilogue for node in nodes)
        and not _EPILOGUE_RECOVERY_CATEGORIES.intersection(getattr(parsed, "defects_categories", None) or ())
    ):
        # No part can be recovered from an epilogue. With as many texts of a kind
        # as leaves, each text is that of the leaf in its place.
        leaves: dict[str, list[Message]] = {"plain": [], "html": []}
        for node in nodes:
            if not node.is_multipart() and node.get_content_subtype() in leaves:
                leaves[node.get_content_subtype()].append(node)
        if len(leaves["plain"]) == len(plain) and len(leaves["html"]) == len(html_texts):
            return all(
                text == _decoded_as_sent(part, part.get_payload(decode=True), _part_charset(part) or "utf-8")
                for part, text in zip((*leaves["plain"], *leaves["html"]), (*plain, *html_texts), strict=True)
            )
    # Building mime_tree decodes the attachments, so most mail is compared without it.
    found = _texts_by_entry(parsed)
    if found is None or len(parsed.mime_tree) != len(nodes):
        return False
    return all(
        text == _entry_text(nodes[index], parsed.mime_tree[index]) for index, (_, text) in found.items()
    )


def _entry_text(part: Message, entry: dict[str, Any]) -> str:
    """The text of the part a ``mime_tree`` entry describes, in the charset mail-parser reads."""
    return _decoded_as_sent(part, part.get_payload(decode=True), str(entry.get("charset") or "utf-8"))


def _retained_parts(parsed: mailparser.MailParser) -> dict[int, Message]:
    """The original parts mail-parser retained for its ``mime_tree``, by index."""
    records = getattr(parsed, "_tree_records", None)
    if not isinstance(records, list):
        return {}
    return {
        index: part
        for index, record in enumerate(records)
        if isinstance((part := getattr(record, "part", None)), Message)
    }


def _close_clash_subtrees(nodes: list[Message], needed_parents: set[int]) -> dict[int, tuple[Message, bytes]]:
    """Rebuild inner ``ancestor--`` multipart subtrees from ancestor epilogues."""
    parent_of: dict[int, int] = {}
    for index, node in enumerate(nodes):
        if node.is_multipart():
            payload = node.get_payload()
            if isinstance(payload, list):
                for child in payload:
                    parent_of[id(child)] = index

    clashes: list[int | None] = []
    open_parts: list[tuple[int, str | None]] = []
    by_boundary: dict[str, list[int]] = {}
    for index, node in enumerate(nodes):
        parent = parent_of.get(id(node))
        boundary = node.get_boundary() if node.get_content_maintype() == "multipart" else None
        if boundary is None and not node.is_multipart():
            clashes.append(None)
            continue
        while open_parts and open_parts[-1][0] != parent:
            _, closed_boundary = open_parts.pop()
            if closed_boundary is not None:
                by_boundary[closed_boundary].pop()
                if not by_boundary[closed_boundary]:
                    del by_boundary[closed_boundary]
        found_clashes: list[int] = []
        if boundary is not None:
            candidates = [boundary, boundary + "--"]
            if boundary.endswith("--"):
                candidates.append(boundary[:-2])
            for candidate in candidates:
                found_clashes += by_boundary.get(candidate, [])[-1:]
        open_parts.append((index, boundary))
        if boundary is not None:
            by_boundary.setdefault(boundary, []).append(index)
        clashes.append(max(found_clashes, default=None))

    read: set[int] = set()
    rebuilt: dict[int, tuple[Message, bytes]] = {}
    for index in range(len(clashes) - 1, -1, -1):
        clash = clashes[index]
        if clash is None or clash in read:
            continue
        inner = nodes[index].get_boundary()
        outer = nodes[clash].get_boundary()
        epilogue = nodes[clash].epilogue
        if (
            inner is None
            or outer is None
            or not isinstance(epilogue, str)
            or inner != outer + "--"
            or "\r" in inner
            or "\n" in inner
        ):
            continue
        read.add(clash)
        if index not in needed_parents:
            continue
        close = re.search(
            r"(?:\A|(?<=[\r\n]))--" + re.escape(inner) + r"--[ \t]*(?:\r\n|\r|\n|\Z)",
            epilogue,
        )
        hidden = epilogue if close is None else epilogue[: close.end()]
        declared = next(
            (str(as_sent(value)) for name, value in nodes[index].raw_items() if name.lower() == "content-type"),
            "",
        )
        if (
            declared
            and not re.search(r"(?:\r\n|\r|\n)(?![ \t])", declared)
            and bounded_header("Content-Type", declared) is declared
        ):
            container_type = declared
        else:
            quoted = inner.replace("\\", "\\\\").replace('"', '\\"')
            container_type = f'{nodes[index].get_content_type()}; boundary="{quoted}"'
        try:
            wire = f"Content-Type: {container_type}\n\n--{inner}\n{hidden}".encode("utf-8", "surrogateescape")
            rebuilt[index] = BytesParser(policy=MAIL_POLICY).parsebytes(wire), wire
        except (UnicodeError, ValueError, RecursionError):
            continue
    return rebuilt


def _clash_entities(
    parsed: mailparser.MailParser,
    texts_as_sent: mailparser.MailParser | _BodyTexts | None,
    message: Message,
    parser_message: Message | None,
    text_alternatives: list[_HtmlAlternative] | None = None,
) -> dict[int, _EpilogueEntity]:
    """The multiparts mail-parser rebuilt because their own boundary closed an enclosing one.

    By ``id()`` of the part of ``parser_message`` that lost its parts. Those
    inside an attached message are left out. Each one is checked on its own, so
    the parsers can disagree on the rest of the message.
    """
    if (
        parser_message is None
        or "StartBoundaryNotFoundDefect" not in (getattr(parsed, "defects_categories", None) or ())
        or not isinstance(tree := getattr(parsed, "mime_tree", None), list)
        or not all(isinstance(entry, dict) for entry in tree)
    ):
        return {}
    nodes = list(parser_message.walk())
    chunks = {chunk[0].get("parent"): chunk for chunk in _recovered_chunks(tree, len(nodes))}
    below = _positions_below_isolated(tree)
    needed = {
        parent for parent in chunks
        if isinstance(parent, int) and 0 < parent < len(nodes) and parent not in below
        and tree[parent].get("content_type") == nodes[parent].get_content_type()
    }
    if not needed:
        return {}
    # What only the stdlib tree holds: it can have read the clashing parts itself.
    held = Counter(_raw_leaf(node) for node in message.walk() if not node.is_multipart())
    held -= Counter(_raw_leaf(node) for node in nodes if not node.is_multipart())
    found = (_texts_by_entry(texts_as_sent) if texts_as_sent is not None else None) or {}
    retained = _retained_parts(parsed)
    entities = {}
    for parent, (root, wire) in sorted(_close_clash_subtrees(nodes, needed).items()):
        chunk = chunks[parent]
        sources = _restore_nested_boundaries(root, wire, chunk)
        leaves = Counter(_raw_leaf(node) for node in root.walk() if not node.is_multipart())
        if held and leaves <= held:
            continue
        same_types = [node.get_content_type() for node in root.walk()] == [entry.get("content_type") for entry in chunk]
        entities[id(nodes[parent])] = _recovered_entity(
            root, wire, sources, chunk, retained,
            texts=[] if same_types else _epilogue_chunk_texts(chunk, found, below, text_alternatives),
            at_root=False,
        )
    return entities


def _texts_decoded_here(parsed: mailparser.MailParser, message: Message) -> _BodyTexts | None:
    """The text of every part that mail-parser's ``mime_tree`` marks as body.

    No text is compared with mail-parser's, so a part cannot stand for another
    one with the same normalized text. ``None`` when no body part is known.
    """
    found = _texts_by_entry(parsed)
    parts = _parts_by_entry(parsed, message) if found is not None else None
    if found is None or parts is None:
        return None
    texts: tuple[list[str], list[str], list[str]] = ([], [], [])
    unresolved: set[int] = set()
    for index, (which, _) in found.items():
        part = parts.get(index)
        if part is None:
            unresolved.add(index)
            continue
        texts[which].append(_entry_text(part, parsed.mime_tree[index]))
    if found and len(unresolved) == len(found):
        return None
    tree = parsed.mime_tree
    if unresolved:
        tree = [
            dict(entry, roles=[role for role in (entry.get("roles") or ()) if role != "body"])
            if idx in unresolved else entry
            for idx, entry in enumerate(tree)
        ]
    return _BodyTexts(*texts, tree)


def _parts_by_entry(parsed: mailparser.MailParser, message: Message) -> dict[int, Message] | None:
    """The part each entry of ``mime_tree`` describes, also those rebuilt from an epilogue."""
    tree = parsed.mime_tree
    # mail-parser keeps the parts it built the tree from, but not in its public interface.
    kept = _retained_parts(parsed)
    if len(kept) == len(tree):
        return kept
    nodes = list(message.walk())
    if len(tree) < len(nodes) or [node.get_content_type() for node in nodes] != [
        entry.get("content_type") for entry in tree[: len(nodes)]
    ]:
        return None
    parts: dict[int, Message] = dict(enumerate(nodes))
    if len(nodes) == len(tree):
        return parts
    chunks = _recovered_chunks(tree, len(nodes))
    needed_clashes = {
        parent
        for chunk in chunks
        if isinstance((parent := chunk[0].get("parent")), int) and 0 < parent < len(nodes)
    }
    clashes = _close_clash_subtrees(nodes, needed_clashes) if needed_clashes else {}
    has_root_chunks = any(chunk[0].get("parent") == 0 for chunk in chunks)
    continuation = iter(_epilogue_entities(parsed, None, message)) if has_root_chunks else iter(())
    for chunk in chunks:
        expected = [entry.get("content_type") for entry in chunk]
        parent = chunk[0].get("parent")
        sub_nodes: list[Message] | None = None
        if isinstance(parent, int) and parent in clashes:
            sub, wire = clashes.pop(parent)
            _restore_nested_boundaries(sub, wire, chunk)
            sub_nodes = list(sub.walk())
        elif parent == 0:
            entity = next(continuation, None)
            if entity is not None:
                sub_nodes = list(entity.message.walk())
        if sub_nodes is not None and [node.get_content_type() for node in sub_nodes] == expected:
            for entry, node in zip(chunk, sub_nodes, strict=True):
                if isinstance((idx := entry.get("index")), int):
                    parts[idx] = node
    return parts


def _with_content_ids_as_sent(
    attachments: list[dict[str, Any]], candidates: list[_StdlibAttachmentCandidate],
) -> list[dict[str, Any]]:
    """Undo mail-parser's NFC in Content-IDs, which the body names as sent."""
    queues: dict[str, deque[str]] = {}
    has_non_nfc = False
    for candidate in candidates:
        cid = candidate.content_id
        # A longer one is kept as mail-parser reads it: some Python versions take
        # quadratic time to normalize a run of combining marks.
        if not cid or len(cid) > _MAX_CONTENT_ID_LENGTH:
            continue
        normal = normalize("NFC", cid)
        queues.setdefault(normal, deque()).append(cid)
        if normal != cid:
            has_non_nfc = True
    if not has_non_nfc:
        return attachments
    restored = []
    for part in attachments:
        cid = str(part.get("content-id") or "").strip().strip("<>")
        if cid in queues and queues[cid]:
            raw_cid = queues[cid].popleft()
            restored.append(dict(part, **{"content-id": raw_cid}) if raw_cid != cid else part)
        else:
            if cid and len(cid) <= _MAX_CONTENT_ID_LENGTH:
                normal = normalize("NFC", cid)
                queue = queues.get(normal)
                if queue and cid in queue:
                    queue.remove(cid)
            restored.append(part)
    return restored


def _texts_by_entry(parsed: mailparser.MailParser | _BodyTexts) -> dict[int, tuple[int, str]] | None:
    """mail-parser's body texts by position in its ``mime_tree``, each with its kind.

    The kind is 0 for plain text, 1 for HTML and 2 for other text. The texts are
    matched to the tree's body entries in order; ``None`` when they cannot be.
    """
    texts = (
        list(getattr(parsed, "text_plain", None) or []),
        list(getattr(parsed, "text_html", None) or []),
        list(getattr(parsed, "text_not_managed", None) or []),
    )
    tree = getattr(parsed, "mime_tree", None)
    if not isinstance(tree, list) or not all(isinstance(entry, dict) for entry in tree):
        return None
    found: dict[int, tuple[int, str]] = {}
    used = [0, 0, 0]
    for index, entry in enumerate(tree):
        if "body" not in (entry.get("roles") or ()):
            continue
        subtype = str(entry.get("content_type") or "").partition("/")[2]
        which = 0 if subtype == "plain" else 1 if subtype == "html" else 2
        if used[which] >= len(texts[which]):
            return None
        found[index] = which, texts[which][used[which]]
        used[which] += 1
    return found if used == [len(kind) for kind in texts] else None


def _recovered_body_texts(parsed: mailparser.MailParser | _BodyTexts) -> tuple[list[str], list[str], list[str]] | None:
    """mail-parser's plain, HTML and other body texts, none read below an isolated part.

    For a message where mail-parser rebuilt parts from an epilogue. Those parts
    are in its body text and ``mime_tree`` only, not in any Message tree the
    top-level walk checked, so their texts are matched to the tree's body
    entries. Returns ``None`` when they cannot be, and the caller decodes the
    scoped walk instead.
    """
    tree = getattr(parsed, "mime_tree", None)
    if not isinstance(tree, list) or not all(isinstance(entry, dict) for entry in tree):
        return None
    below = _positions_below_isolated(tree)
    if not below:
        return (
            list(getattr(parsed, "text_plain", None) or []),
            list(getattr(parsed, "text_html", None) or []),
            list(getattr(parsed, "text_not_managed", None) or []),
        )
    found = _texts_by_entry(parsed)
    if found is None:
        return None
    kept: tuple[list[str], list[str], list[str]] = ([], [], [])
    for index, (which, text) in found.items():
        if index not in below:
            kept[which].append(text)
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


def _part_header_key(part: dict[str, Any]) -> tuple[str, str, str, bool]:
    """Identity fields of an extracted attachment dict that require no payload decoding."""
    kind = str(part.get("mail_content_type") or "").strip().lower()
    filename = str(part.get("filename") or "")
    cid = str(
        part.get("content-id") or (part.get("wire_content_id") if is_isolated_type(kind) else "") or ""
    ).strip().strip("<>")
    # Without a name, a part marked as an attachment is not one that is unmarked.
    marked = not (filename or cid) and (
        str(part.get("content-disposition") or "").partition(";")[0].strip().lower() == "attachment"
    )
    return kind, filename, cid, marked


def _candidate_header_key(candidate: _StdlibAttachmentCandidate) -> tuple[str, str, str, bool]:
    """Header identity of a stdlib candidate, matching ``_part_header_key`` without decoding payloads."""
    kind = str(candidate.part.get_content_type() or "").strip().lower()
    filename = candidate.filename
    cid = candidate.content_id
    disposition = (
        str(candidate.part.get("Content-Disposition") or candidate.disposition).partition(";")[0].strip().lower()
    )
    marked = not (filename or cid) and disposition == "attachment"
    return kind, filename, cid, marked


def _part_payload_key(part: dict[str, Any]) -> tuple[str, bytes | str] | None:
    """Canonical decoded bytes of a payload, falling back to wire text when undecodable or defective."""
    payload = part.get("payload")
    if payload is None:
        return None
    if str(part.get("content_transfer_encoding") or "").strip().lower() == "base64":
        probe_defects: list[PartDefect] = []
        try:
            decoded = decode_mime_base64(str(payload), defects=probe_defects)
        except ValueError:
            return "raw", "".join(str(payload).split())
        if probe_defects:
            return "raw", "".join(str(payload).split())
        return "bytes", decoded
    charset = str(part.get("charset") or "utf-8").strip() or "utf-8"
    return "bytes", encode_labelled(str(payload), charset)


def _part_identity_key(part: dict[str, Any], options: dict[str, bool]) -> tuple[Any, ...]:
    kind, filename, cid, marked = _part_header_key(part)
    payload = None
    if (
        options["include_attachment_payloads"]
        or (cid and options["include_inline_data_uris"])
        or (kind in CALENDAR_TYPES and options["include_calendar_parts"])
        or is_isolated_type(kind)
    ):
        payload = _part_payload_key(part)
    return kind, filename, cid, marked, payload


def _append_missing_parts(
    retained: list[dict[str, Any]], additions: list[dict[str, Any]], options: dict[str, bool],
) -> None:
    """Union two attachment inventories, preserving order and multiplicity within each."""
    if not additions:
        return
    types = {p["mail_content_type"] for p in additions}
    available = Counter(_part_identity_key(p, options) for p in retained if p["mail_content_type"] in types)
    for part in additions:
        identity = _part_identity_key(part, options)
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
    return encode_labelled(str(payload), charset)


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
        lambda entry: (
            entry["declared_filename"] in ("", name)
            and not (cid and entry.get("wire_content_id") and entry["wire_content_id"] != cid)
            and same_bytes(entry)
        ),
    )
    for rule in rules:
        for entry in candidates:
            if rule(entry):
                paired.add(id(entry))
                return entry
    return None


def _unnamed_as_declared(
    candidates: list[_StdlibAttachmentCandidate], options: dict[str, bool],
) -> list[dict[str, Any]]:
    """The attachments of ``candidates``, without a generated name for those that declare none."""
    parts = _materialize_stdlib_attachments(candidates, **options)
    for candidate, part in zip(candidates, parts, strict=True):
        part["filename"] = candidate.filename
    return parts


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
    strictly_below = (
        _positions_strictly_below_isolated(cast("list[dict[str, Any]]", tree))
        if isinstance(tree, list)
        else {}
    )
    declared_names = set()
    listed_names: dict[str, str] = {}
    parser_calendars = []
    has_isolated = False
    nodes, shadowed = _message_nodes(message)
    in_attached: dict[int, int] = {}  # The depth by id(); a container comes before its parts.
    for index, part in enumerate(nodes):
        kind = part.get_content_type()
        if depth := in_attached.get(id(part), 0) + is_isolated_type(kind):
            in_attached.update((id(child), depth) for child in _child_parts(part))
        name = _declared_filename(part)
        if name:
            # Without tree metadata an entry carries mail-parser's own reading.
            listed_names[decode_header_part(_part_filename(part))] = name
            declared_names.add(name)
        if kind in CALENDAR_TYPES and index not in shadowed:
            parser_calendars.append(_StdlibAttachmentCandidate(
                index, part, name, str(part.get("Content-ID") or "").strip("<>"),
                part.get_content_disposition() or "", attached=id(part) in in_attached,
                depth=in_attached.get(id(part), 0),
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

    retained: list[dict[str, Any]] = []
    recovered_by_index: dict[int, dict[str, Any]] = {}
    recovered_unindexed: list[dict[str, Any]] = []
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
        if match is not None:
            retained.append(match)
        else:
            extra = (
                {"_from_attached_message": True, "_embedded_depth": strictly_below[entry["index"]]}
                if entry is not None and entry.get("index") in strictly_below
                else {}
            )
            retained.append(dict(attachment, filename=name, **extra))
        if entry is not None and entry.get("recovered"):
            entry_index = entry.get("index")
            if isinstance(entry_index, int):
                recovered_by_index[entry_index] = retained[-1]
            else:
                recovered_unindexed.append(retained[-1])

    retained.extend(part for part in pool if id(part) not in paired)
    # The parser that exposes the extra calendar or named file can differ in
    # either direction. Match retained content, never a slot in the other tree.
    stdlib_extras = [
        c for c in candidates if not c.late and (
            prefer_stdlib or c.part.get_content_type() in CALENDAR_TYPES or _is_unlisted_leaf(c)
            or _name_was_dropped(c.part)
        )
    ]
    for supplement in (parser_calendars, stdlib_extras):
        _append_missing_parts(retained, _unnamed_as_declared(supplement, options), options)
    # mail-parser has these late parts and does not list them, so each one is
    # kept, also beside an equal part. Unmatched parts from a divergent reading
    # reconcile only against slots and matched candidates of the same recovered
    # entity, decoding payloads only on header-identity collisions.
    matched = [c for c in candidates if c.late and c.index >= 0]
    unmatched = [c for c in candidates if c.late and c.index < 0]
    late = _unnamed_as_declared(matched, options)
    if unmatched:
        matched_pairs = list(zip(matched, late, strict=True))
        groups: dict[tuple[int, int], tuple[_EpilogueEntity | None, int, list[_StdlibAttachmentCandidate]]] = {}
        for candidate in unmatched:
            group_key = (id(candidate.entity) if candidate.entity is not None else 0, candidate.reading_id)
            if group_key not in groups:
                groups[group_key] = (candidate.entity, candidate.reading_id, [])
            groups[group_key][2].append(candidate)
        compared = dict(options, include_attachment_payloads=True)
        for entity, reading_id, entity_unmatched in groups.values():
            if entity is not None:
                claimed = entity.claimed_positions.get(reading_id, set())
                entity_recovered = [
                    part
                    for idx, part in recovered_by_index.items()
                    if idx in entity.chunk_indexes and idx not in claimed
                ]
                entity_matched = [
                    (cand, part)
                    for cand, part in matched_pairs
                    if cand.entity is entity and cand.index not in claimed
                ]
            else:
                entity_recovered = [*recovered_by_index.values(), *recovered_unindexed]
                entity_matched = matched_pairs
            restored_recovered = _with_content_ids_as_sent(entity_recovered, entity_unmatched)
            existing_keys = (
                {_part_header_key(part) for part in restored_recovered}
                | {_part_header_key(part) for _, part in entity_matched}
            )
            colliding_keys = {_candidate_header_key(cand) for cand in entity_unmatched} & existing_keys
            if not colliding_keys:
                late.extend(_unnamed_as_declared(entity_unmatched, options))
                continue
            entity_pool = [part for part in restored_recovered if _part_header_key(part) in colliding_keys]
            for cand, part in entity_matched:
                if _part_header_key(part) not in colliding_keys:
                    continue
                entity_pool.append(
                    _unnamed_as_declared([cand], compared)[0] if part["payload"] is None else part
                )
            available = Counter(_part_identity_key(part, compared) for part in entity_pool)
            for cand in entity_unmatched:
                if _candidate_header_key(cand) not in colliding_keys:
                    late.append(_unnamed_as_declared([cand], options)[0])
                    continue
                part = _unnamed_as_declared([cand], compared)[0]
                identity = _part_identity_key(part, compared)
                if available[identity]:
                    available[identity] -= 1
                else:
                    if not (
                        options["include_attachment_payloads"]
                        or (cand.content_id and options["include_inline_data_uris"])
                        or (part["mail_content_type"] in CALENDAR_TYPES and options["include_calendar_parts"])
                        or is_tnef_entry(part)
                    ):
                        part.update(payload=None, _unread_part=cand.part)
                    late.append(part)
    retained.extend(late)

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
    texts: mailparser.MailParser | _BodyTexts | None,
    message: Message,
    candidates: list[_StdlibAttachmentCandidate],
    forwarded: dict[int, dict[str, Any]],
    defects: list[PartDefect],
    **options: bool,
) -> list[dict[str, Any]]:
    parser_parts = list(parsed.attachments or [])
    named_count = sum(bool(candidate.filename) for candidate in candidates if not candidate.late)
    prefer_stdlib = named_count > len(parser_parts)
    # mail-parser reads a part whose name did not fit the limits as text.
    unnamed = sum(
        candidate.disposition != "attachment" and _name_was_dropped(candidate.part)
        for candidate in candidates if not candidate.late
    )
    if named_count - unnamed > len(parser_parts):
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
            texts.parts if isinstance(texts, _SentTextParser) else _retained_parts(parsed),
            loaded=isinstance(texts, _SentTextParser),
        )
        if not _trees_agree(tree, message, parser_parts):
            local_message = parser_message if isinstance(parser_message, Message) else message
            return _fallback_attachments(
                raw, parser_parts, local_message, tree, candidates, forwarded, prefer_stdlib, options,
            )
        # Isolated parts come from their wire bytes (``forwarded``); nodes the
        # stdlib parser invented inside them are never listed on their own.
        shadowed = _tree_shadowed_indexes(tree)
        strictly_below = _positions_strictly_below_isolated(cast("list[dict[str, Any]]", tree))
        for entry in cast("list[dict[str, Any]]", tree):
            position = entry["attachment"]
            if position is None or is_isolated_type(entry["content_type"]) or entry["index"] in shadowed:
                continue
            attachment = parser_parts[position]
            index = entry["index"]
            updates: dict[str, Any] = {}
            if not entry["filename"]:
                updates["filename"] = generated_attachment_name(
                    index + 1, entry["content_type"], entry["content_disposition"], entry["content_id"],
                )
            if index in strictly_below:
                updates.update(_from_attached_message=True, _embedded_depth=strictly_below[index])
            if updates:
                attachment = dict(attachment, **updates)
            by_index[index] = attachment

    missing = [
        c for c in candidates
        if c.index not in by_index
        and (
            prefer_stdlib
            or c.part.get_content_type() in CALENDAR_TYPES
            or _is_unlisted_leaf(c)
            or _name_was_dropped(c.part)
        )
    ]
    by_index.update(zip((c.index for c in missing), _materialize_stdlib_attachments(missing, **options), strict=True))
    return [by_index[index] for index in sorted(by_index)]


@functools.cache
def _mailparser_template() -> tuple[type[Message], Policy]:
    template = cast(Message, mailparser.parse_from_bytes(b"\n").message)
    return type(template), template.policy


def read_with_mailparser(raw: bytes, message: Message) -> mailparser.MailParser:
    """mail-parser's reading of ``raw``; ``message`` is its parse with ``MAIL_POLICY``."""
    if not bounded_header_count(message):
        return mailparser.parse_from_bytes(raw)
    # mail-parser decodes header text with the sender's labels itself, so it is
    # given a message of its own class whose headers are within the limits.
    template_cls, template_policy = _mailparser_template()
    parser = BytesParser(_class=template_cls, policy=bounding(template_policy))
    return mailparser.MailParser(parser.parsebytes(raw))


# ---------------------------------------------------------------------------
# Clean messages: mail-parser's reading, built from the stdlib parse
# ---------------------------------------------------------------------------

# Most messages have nothing for mail-parser to recover, and its reading of them
# follows from the stdlib tree that is parsed in any case. Everything below
# accepts only what both parsers read the same way, and gives up on the rest:
# a message that is not known to be clean goes to mail-parser.
# ``tests/core/test_mime_parity.py`` compares the two readings.
_STDLIB_FAST_PATH_ENABLED = True
_MAX_CLEAN_DEPTH = 16
_MAX_CLEAN_MIME_FIELD = 1_000  # Also bounds what the caches below keep.
_CLEAN_MULTIPARTS = frozenset({"multipart/mixed", "multipart/alternative", "multipart/related"})
_CLEAN_ENCODINGS = frozenset({"7bit", "8bit", "binary", "quoted-printable", "base64"})
_IDENTITY_ENCODINGS = frozenset({"7bit", "8bit", "binary"})
_CLEAN_CODECS = frozenset({
    "ascii", "utf-8", "iso8859-1", "iso8859-2", "iso8859-3", "iso8859-4", "iso8859-5", "iso8859-6", "iso8859-7",
    "iso8859-8", "iso8859-9", "iso8859-10", "iso8859-13", "iso8859-14", "iso8859-15", "iso8859-16",
    "cp1250", "cp1251", "cp1252", "cp1253", "cp1254", "cp1255", "cp1256", "cp1257", "cp1258", "koi8-r", "koi8-u",
    "gb2312", "gbk", "gb18030", "big5", "euc_jp", "shift_jis", "iso2022_jp", "euc_kr",
})
_CLEAN_CHARSET_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_ADDRESS_FIELDS = frozenset({"bcc", "cc", "delivered-to", "from", "reply-to", "to"})
_MIME_FIELDS = frozenset({"content-type", "content-disposition", "content-transfer-encoding", "content-id"})
# A strict subset of RFC 2045: one value, then "; name=value" pairs of ASCII text,
# without comments, escapes, RFC 2231 sections or a fold inside a value.
_CLEAN_FOLD = r"(?:(?:\r?\n)?[ \t])*+"
_CLEAN_TOKEN = r"[A-Za-z0-9!#$&+.^_`{|}~-]++"
_CLEAN_PARAMETER_RE = re.compile(
    rf';{_CLEAN_FOLD}(?P<name>{_CLEAN_TOKEN})=(?:(?P<token>{_CLEAN_TOKEN})|"(?P<quoted>[ !#-;=?-\[\]-~]*+)")'
)
_CLEAN_LEAD_RE = re.compile(rf"{_CLEAN_TOKEN}(?:/{_CLEAN_TOKEN})?")
_CLEAN_TAIL_RE = re.compile(rf";?{_CLEAN_FOLD}")
_CLEAN_BOUNDARY_RE = re.compile(
    r"[0-9A-Za-z'+_,./:=?-](?:[0-9A-Za-z'+_,./:=? -]{0,68}[0-9A-Za-z'+_,./:=?-])?"
)
_CLEAN_CONTENT_ID_RE = re.compile(r"<[!-;=?-~]+>|[!-;=?-~]+")
_SUBJECT_FOLD_RE = re.compile(r"\r?\n(?=[ \t])")
_UUENCODE_BLOCK_RE = re.compile(r"(?:^|\r)begin [0-7]{3,4} ", re.MULTILINE)
# The everyday forms of an address: a bare one, or one in angle brackets after a
# name of plain words or a quoted one. mail-parser's own function reads the rest.
_CLEAN_ADDR_SPEC = r"[A-Za-z0-9_+-]++(?:\.[A-Za-z0-9_+-]++)*+@[A-Za-z0-9-]++(?:\.[A-Za-z0-9-]++)*+"
_CLEAN_ADDRESS_RE = re.compile(
    r"(?:(?P<words>[A-Za-z0-9]++(?: [A-Za-z0-9]++)*+) "
    r"|\"(?P<quoted>[A-Za-z0-9,.'_-]++(?: [A-Za-z0-9,.'_-]++)*+)\" )"
    rf"<(?P<named>{_CLEAN_ADDR_SPEC})>|(?P<bare>{_CLEAN_ADDR_SPEC})"
)
_CLEAN_ADDRESS_BREAK_RE = re.compile(r",(?:\r?\n)?[ \t]")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CLEAN_DATE_RE = re.compile(
    rf"(?:(?P<weekday>{'|'.join(_WEEKDAYS)}), )?(?P<day>[0-9]{{1,2}}) (?P<month>{'|'.join(_MONTHS)}) "
    r"(?P<year>[0-9]{4}) (?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2}) "
    r"(?:(?P<sign>[+-])(?P<hours>[0-9]{2})(?P<minutes>[0-5][0-9])|GMT|UTC)(?: \([A-Za-z0-9 :+-]*\))?"
)

# A caller that replaced a part of mail-parser wants that reading.
_PARSE_FROM_BYTES = mailparser.parse_from_bytes
_PARSER_MEMBER_NAMES = tuple(dict.fromkeys(
    name for name in (*vars(mailparser.MailParser), "__getattribute__", "__new__")
    if not name.startswith("__") or name in {"__init__", "__getattr__", "__getattribute__", "__new__"}
))


def _parser_members() -> tuple[object, ...]:
    return tuple(map(vars(mailparser.MailParser).get, _PARSER_MEMBER_NAMES))


_PARSER_MEMBERS = _parser_members()


def _stdlib_fast_path_allowed() -> bool:
    """Whether clean input may be read without mail-parser, which must be as it was imported."""
    return (
        _STDLIB_FAST_PATH_ENABLED
        and mailparser.parse_from_bytes is _PARSE_FROM_BYTES
        and _parser_members() == _PARSER_MEMBERS
    )


@dataclass(slots=True)
class _StdlibReading:
    """What mail-parser reads from a clean message: the attributes of its ``MailParser`` used here."""

    message: Message
    headers: dict[str, Any]
    from_: list[tuple[str, str]]
    date: datetime | None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    text_plain: list[str] = field(default_factory=list)
    text_html: list[str] = field(default_factory=list)
    text_not_managed: list[str] = field(default_factory=list)
    mime_tree: list[dict[str, Any]] = field(default_factory=list)
    defects: list[dict[str, Any]] = field(default_factory=list)
    defects_categories: frozenset[str] = frozenset()


@functools.lru_cache(maxsize=256)
def _clean_parameters(value: str) -> tuple[str, Mapping[str, str]] | None:
    """The lowercased first value and the parameters of a strictly formed MIME field, else ``None``."""
    lead = _CLEAN_LEAD_RE.match(value)
    if lead is None:
        return None
    parameters: dict[str, str] = {}
    position = lead.end()
    while found := _CLEAN_PARAMETER_RE.match(value, position):
        name = found["name"].lower()
        if name in parameters:
            return None
        parameters[name] = found["token"] if found["token"] is not None else found["quoted"]
        position = found.end()
    if not _CLEAN_TAIL_RE.fullmatch(value, position):
        return None
    return lead[0].lower(), MappingProxyType(parameters)


@functools.lru_cache(maxsize=64)
def _is_clean_charset(label: str) -> bool:
    """Whether a charset label names a codec that both parsers read text with."""
    if not _CLEAN_CHARSET_RE.fullmatch(label):
        return False
    try:
        return codecs.lookup(label).name in _CLEAN_CODECS
    except (LookupError, ValueError):
        return False


def _clean_header_text(name: str, value: str) -> str | None:
    """A raw header value as mail-parser decodes it, or ``None`` when it would record a defect."""
    if value.isascii() and "=?" not in value:
        return (_SUBJECT_FOLD_RE.sub("", value) if name == "subject" else value).strip()
    defects: list[Any] = []
    try:
        text = decode_header_part(_SUBJECT_FOLD_RE.sub("", value) if name == "subject" else value, defects=defects)
    except Exception:  # mail-parser records any failure of its own as a defect.
        return None
    return None if defects else text


def _clean_addresses(value: str) -> list[tuple[str, str]] | None:
    """The names and addresses mail-parser lists for an address header without a defect, else ``None``."""
    addresses = []
    position = 0
    while found := _CLEAN_ADDRESS_RE.match(value, position):
        addresses.append((found["words"] or found["quoted"] or "", found["named"] or found["bare"]))
        if found.end() == len(value):
            return addresses
        separator = _CLEAN_ADDRESS_BREAK_RE.match(value, found.end())
        if separator is None:
            break
        position = separator.end()
    defects: list[Any] = []
    try:
        parsed = get_addresses(value, defects=defects, decode_names=True)
    except Exception:  # mail-parser records any failure of its own as a defect.
        return None
    if defects:
        return None
    return [("" if name == address else name, address) for name, address in parsed if address]


def _clean_date(value: str) -> datetime | None:
    """The UTC time of a strictly formed RFC 5322 date, else ``None``."""
    found = _CLEAN_DATE_RE.fullmatch(value)
    if found is None or int(found["year"]) < 1900:
        return None
    try:
        moment = datetime(
            int(found["year"]), _MONTHS.index(found["month"]) + 1, int(found["day"]),
            int(found["hour"]), int(found["minute"]), int(found["second"]), tzinfo=timezone.utc,
        )
        if found["weekday"] and _WEEKDAYS[moment.weekday()] != found["weekday"]:
            return None
        if found["sign"]:
            offset = timedelta(hours=int(found["hours"]), minutes=int(found["minutes"]))
            moment = moment + offset if found["sign"] == "-" else moment - offset
    except (OverflowError, ValueError):
        return None
    return moment


def _received_is_clean(values: list[str]) -> bool:
    """Whether mail-parser reads the trace headers without a defect. It is asked itself."""
    defects: list[Any] = []
    try:
        receiveds_parsing(values, defects=defects, date_defects=defects, on_error=defects.append)
    except Exception:  # mail-parser records any failure of its own as a defect.
        return False
    return not defects


def _clean_root_headers(message: Message) -> _StdlibReading | None:
    """A reading with the header values of ``message``, or ``None`` when mail-parser must read them."""
    spellings: dict[str, str] = {}
    values: dict[str, list[Any]] = {}
    received: list[str] = []
    sent: datetime | None = None
    for name, value in message.raw_items():
        if type(value) is not str:
            return None  # A value shortened to the limits.
        key = name.lower()
        repeated = key in values
        spellings.setdefault(key, name)
        if key in _ADDRESS_FIELDS:
            addresses = _clean_addresses(value)
            if addresses is None:
                return None
            if not repeated:
                values[key] = [addresses]
            continue
        if key in {"date", "resent-date"}:
            moment = _clean_date(value)
            if moment is None or repeated:
                return None
            if key == "date":
                sent = moment
        elif key == "received":
            received.append(value)
        text = _clean_header_text(key, value)
        if text is None:
            return None
        values.setdefault(key, []).append(text)
    if received and not _received_is_clean(received):
        return None
    return _StdlibReading(
        message=message,
        headers={name: found[0] if len(found := values[key]) == 1 else found for key, name in spellings.items()},
        from_=values.get("from", [[]])[0],
        date=sent,
    )


def _clean_part_fields(part: Message, *, is_root: bool) -> dict[str, str] | None:
    """The MIME header fields of a part, by lowercased name, when no field of it can give a defect."""
    fields: dict[str, str] = {}
    for name, value in part.raw_items():
        key = name.lower()
        if key in _MIME_FIELDS:
            if key in fields or len(value) > _MAX_CLEAN_MIME_FIELD:
                return None
            fields[key] = value
        # The values of the root were read before.
        if not is_root and key not in _ADDRESS_FIELDS and (
            type(value) is not str or _clean_header_text(key, value) is None
        ):
            return None
    return fields


def _clean_stdlib_reading(message: Message) -> _StdlibReading | None:
    """mail-parser's reading of ``message``, or ``None`` unless the message is known to be clean.

    ``message`` is its parse with ``MAIL_POLICY``. Nothing is changed in it.
    """
    if message.defects:
        return None
    reading = _clean_root_headers(message)
    if reading is None:
        return None
    boundaries: set[str] = set()
    stack: list[tuple[Message, int | None, int]] = [(message, None, 0)]
    while stack:
        part, parent, depth = stack.pop()
        fields = _clean_part_fields(part, is_root=parent is None)
        if part.defects or fields is None or depth > _MAX_CLEAN_DEPTH:
            return None
        declared = fields.get("content-type")
        if declared is None:
            kind, parameters = "text/plain", cast(Mapping[str, str], {})
        elif (found := _clean_parameters(declared)) is None or "/" not in found[0]:
            return None
        else:
            kind, parameters = found
        charset = parameters.get("charset")
        if charset is not None and not _is_clean_charset(charset):
            return None
        index = len(reading.mime_tree)
        entry = {
            "index": index, "parent": parent, "depth": depth, "content_type": kind, "content_type_raw": declared,
            "charset": charset.lower() if charset is not None else None, "content_disposition": None,
            "filename": None, "content_id": None, "boundary": None, "roles": ["container"], "attachment": None,
            "defects": [], "recovered": False,
        }
        reading.mime_tree.append(entry)
        if not part.is_multipart():
            if not _read_clean_leaf(reading, part, entry, fields, parameters):
                return None
            continue
        boundary = parameters.get("boundary", "")
        if (
            kind not in _CLEAN_MULTIPARTS
            or not _CLEAN_BOUNDARY_RE.fullmatch(boundary) or "=?" in boundary
            or "name" in parameters or "content-disposition" in fields or "content-id" in fields
            or fields.get("content-transfer-encoding", "7bit").lower() not in _IDENTITY_ENCODINGS
            or (part.epilogue or "").strip()
            # A delimiter of one multipart must not be one of another.
            or not boundaries.isdisjoint({boundary, boundary + "--", boundary.removesuffix("--")})
        ):
            return None
        boundaries.add(boundary)
        entry["boundary"] = boundary
        stack.extend((child, index, depth + 1) for child in reversed(_child_parts(part)))
    return reading


def _read_clean_leaf(
    reading: _StdlibReading, part: Message, entry: dict[str, Any], fields: Mapping[str, str], parameters: Mapping[str, str],
) -> bool:
    """Add the attachment and the body text of a leaf to ``reading``; whether the leaf is clean."""
    kind = entry["content_type"]
    encoding = fields.get("content-transfer-encoding")
    if kind.startswith("multipart/") or is_isolated_type(kind):
        return False
    if encoding is not None and encoding.lower() not in _CLEAN_ENCODINGS:
        return False
    encoding = (encoding or "").lower()
    content_id = fields.get("content-id", "")
    if content_id and ("=?" in content_id or not _CLEAN_CONTENT_ID_RE.fullmatch(content_id)):
        return False
    disposition = None
    name = parameters.get("name")
    if (declared := fields.get("content-disposition")) is not None:
        found = _clean_parameters(declared)
        if found is None or found[0] not in {"inline", "attachment"}:
            return False
        disposition = found[0]
        name = found[1].get("filename", name)
    is_text = kind in {"text/plain", "text/html"}
    is_unnamed_calendar = kind == "text/calendar" and name is None and disposition != "attachment" and not content_id
    filename = None
    if name is not None:
        filename = _clean_header_text("", name)
        if (
            not filename or filename != _declared_filename(part)
            or may_be_tnef(kind, _sanitize_attachment_filename(filename))
        ):
            return False
    elif not is_unnamed_calendar and (not is_text or disposition == "attachment"):
        return False  # mail-parser makes a name up, or reads the part as text of another type.
    if may_be_tnef(kind, ""):
        return False
    entry.update(content_disposition=disposition, filename=filename, content_id=content_id or None, roles=[])

    if filename is not None:
        if encoding == "base64":
            payload = part.get_payload()
            if not isinstance(payload, str) or not payload.isascii():
                return False
        else:
            octets = part.get_payload(decode=True)
            if not isinstance(octets, bytes):
                return False
            payload = base64.b64encode(octets).decode("ascii")
        entry["roles"].append("attachment")
        entry["attachment"] = len(reading.attachments)
        reading.attachments.append({
            "filename": filename,
            "payload": payload,
            "binary": True,
            "mail_content_type": kind,
            "content-id": content_id,
            "content-disposition": declared or "",
            "charset": entry["charset"],
            "content_transfer_encoding": "base64",
        })
        if not (is_text and disposition == "inline"):
            return True

    # Named inline text has both a body and an attachment view.
    known = len(part.defects)
    octets = part.get_payload(decode=True)
    if not isinstance(octets, bytes) or part.defects:
        del part.defects[known:]
        return False
    if octets.isascii() and encoding in {"", "7bit", "8bit"}:
        text = octets.decode("ascii")
    else:
        try:
            text = octets.decode(entry["charset"] or "utf-8")
            text.encode("utf-8")
        except (LookupError, ValueError):
            return False
    if "begin " in text and _UUENCODE_BLOCK_RE.search(text):
        return False
    if text:
        entry["roles"].append("body")
        target = (
            reading.text_not_managed if is_unnamed_calendar
            else reading.text_html if kind == "text/html"
            else reading.text_plain
        )
        target.append(text)
    return True


def _is_clean_stdlib_eligible(message: Message, security: SecurityView | None) -> bool:
    """Whether the stdlib parse of a message gives what mail-parser reads from it."""
    return security is None and _clean_stdlib_reading(message) is not None


def _parsed_message(raw: bytes) -> Message:
    return BytesParser(policy=MAIL_POLICY).parsebytes(raw)


def _leniently_parsed_message(raw: bytes) -> Message:
    """The message as mail-parser splits it, which also reads boundaries that are not ASCII."""
    template_cls, template_policy = _mailparser_template()
    return BytesParser(_class=template_cls, policy=bounding(template_policy)).parsebytes(raw)


def _stubbed(
    raw: bytes, *, include_attachment_payloads: bool, include_inline_data_uris: bool, include_calendar_parts: bool,
) -> tuple[bytes, dict[bytes, tuple[int, int]]]:
    """``raw`` to parse, a large one without its large attachments, and the spans of those."""
    if len(raw) < LARGE_MESSAGE_THRESHOLD:
        return raw, {}
    if include_attachment_payloads:
        return stub_large_binary_attachments_with_spans(
            raw,
            include_inline_data_uris=include_inline_data_uris,
            include_calendar_parts=include_calendar_parts,
        )
    return stub_large_binary_attachments(
        raw,
        include_inline_data_uris=include_inline_data_uris,
        include_calendar_parts=include_calendar_parts,
    ), {}


class _Unmanaged(NamedTuple):
    """A security or AMP part that no attachment was made of, and the places of its notice and cover."""

    part: Message | None
    notice: int
    cover: int | None


def _outline_leaf(part: Message, *, shown: bool, fallback: bool = False) -> OutlineLeaf:
    if not _is_body_text_part(part):
        return OutlineLeaf("other", content_id=content_id(part))
    return OutlineLeaf(
        "html" if part.get_content_subtype() == "html" else "plain", _decode_text_part(part),
        shown=shown, fallback=fallback,
    )


def _outlined(
    view: SecurityView, message: Message, reading: _BodyReading, unmanaged: Sequence[_Unmanaged] = (),
) -> SecurityOutline:
    """What the scopes, the AMP fallback and the notices of ``view`` depend on, for the ``message`` read from it.

    The ``unmanaged`` parts are in no place of ``message``.
    """
    nodes = list(message.walk())
    place = {id(part): index for index, part in enumerate(nodes)}
    shown = {id(part) for part in reading.sequence}
    # Body text that only another reading of the structure holds is outside of everything.
    elsewhere = [part for part in reading.sequence if id(part) not in place]
    shown_places = [place[id(part)] for part in reading.sequence if id(part) in place]
    first_shown, last_shown = min(shown_places, default=0), max(shown_places, default=-1)
    fallback = {id(part) for part in reading.fallback_plain_parts}
    fallback.update(id(part) for found in reading.html_alternatives for part in found.sibling_plain)
    leaves = [
        _outline_leaf(nodes[index], shown=id(nodes[index]) in shown, fallback=id(nodes[index]) in fallback)
        for index in view.contents
    ]
    amp = [
        OutlineAmp(
            bisect_left(view.contents, mark.start), bisect_left(view.contents, mark.end),
            whole=mark.root or (
                bool(shown_places) and not elsewhere and mark.start <= first_shown and last_shown < mark.end
            ),
            notice=mark.notice,
        )
        for mark in view.amp_marks
    ]
    leaves.extend(_outline_leaf(part, shown=True) for part in elsewhere)
    # Each unmanaged part is content beside all the rest.
    covers = list(view.covers)
    for found in unmanaged:
        if found.cover is not None:
            covers[found.cover] = OutlineCover(len(leaves), len(leaves) + 1)
        leaves.append(OutlineLeaf("other"))
    return SecurityOutline(tuple(leaves), tuple(covers), tuple(amp), tuple(view.omission_notices))


def _withheld_parts(
    view: SecurityView | None, message: Message, parser_message: Message | None,
    candidates: list[_StdlibAttachmentCandidate], recovered: Sequence[_EpilogueEntity], *, body_is_empty: bool,
) -> tuple[SecurityView | None, bool, list[_Unmanaged]]:
    """``view`` with what only mail-parser found, and whether such text must not become the body.

    Also returns each part reported here. ``recovered`` holds the parts read from the epilogue.

    ``inspect_security`` makes an attachment of every security and AMP part it can
    reach. One that is left over is in a structure that could not be repaired. It
    is reported, never shown, and kept whatever refers to its Content-ID.
    """
    late = [candidate.part for candidate in candidates if candidate.late]
    # Collect protected CIDs and recovered signed containers before checking leaf omissions
    # so recovered signatures are never removed by signature-image filtering (F2).
    recovered_cids: set[str] = set()
    recovered_signed: list[SecurityPart] = []
    for root in (
        *(reading for entity in recovered for reading in entity.readings()),
        *((parser_message,) if parser_message is not None else ()),
    ):
        recovered_cids |= security_content_ids(root)
    for entity in recovered:
        stack = [entity.readings()[0]]
        while stack:
            node = stack.pop()
            kind = node.get_content_type()
            if node.is_multipart() and kind == "multipart/signed":
                proto = str(node.get_param("protocol") or "").strip().lower()
                scheme: Literal["smime", "openpgp", "unknown"] = (
                    "smime" if "pkcs7" in proto else "openpgp" if "pgp" in proto else "unknown"
                )
                micalg = str(node.get_param("micalg") or "").strip() or None
                recovered_signed.append(SecurityPart(scheme, "signed", "part", micalg=micalg))
            if node.is_multipart() and not is_isolated_type(kind):
                payload = node.get_payload()
                if isinstance(payload, list):
                    stack.extend(reversed([child for child in payload if isinstance(child, Message)]))
    left = [part for part in late if is_special_leaf_type(part.get_content_type())]
    # A multipart that was not split is in no list of attachments.
    left += [
        part for entity in recovered for part in special_leaves(entity.readings()[0])
        if part.get_content_maintype() == "multipart"
    ]
    withheld = bool(left)
    if parser_message is not None:
        held = Counter(_raw_leaf(part) for part in special_leaves(message))
        other = special_leaves(parser_message)
        left += [part for part in other if _raw_leaf(part) not in held]
        withheld = bool(left) or any(not _declared_filename(part) for part in other)
    found: list[tuple[Message | None, SecurityPart | None, OmissionNotice]] = []
    for part in left:
        if part.get_content_type() == "application/pgp-encrypted" and not holds_only_armor(part):
            # Pair recovered OpenPGP control part with its sibling ciphertext rather
            # than naming the Version: 1 control file as preserved ciphertext (F9).
            paired_cipher: Message | None = None
            try:
                pos = late.index(part)
            except ValueError:
                pos = -1
            if pos >= 0 and pos + 1 < len(late):
                nxt = late[pos + 1]
                if nxt.get_content_type() == "application/octet-stream" or holds_only_armor(nxt):
                    paired_cipher = nxt
            found.append((paired_cipher, *unmanaged_ciphertext()))
        else:
            found.append((part, *unmanaged_notice(part)))
    if body_is_empty and not found and (armored := [part for part in late if holds_only_armor(part)]):
        found.append((armored[0], *unmanaged_ciphertext()))
        withheld = True
    if not found and not recovered_cids and not recovered_signed:
        return view, withheld, []
    view = SecurityView(b"", contents=content_positions(message)) if view is None else view
    content_ids = set(recovered_cids) | {
        cid for part, _security, _notice in found if part is not None and (cid := content_id(part))
    }
    view.protected_cids |= content_ids
    for signed_part in recovered_signed:
        view.security_parts.append(signed_part)
        view.covers.append(OutlineCover(0, 0))
    unmanaged = []
    node_count = sum(1 for _ in message.walk())
    for part, security, notice in found:
        cover = None
        notice_index = len(view.omission_notices)
        if security is not None:
            cover = len(view.covers)
            view.security_parts.append(security)
            view.covers.append(OutlineCover(0, 0))
        else:
            if view.amp_info is None:
                view.amp_info = AmpInfo("none", None)
            if notice.kind == "amp_only":
                view.amp_marks.append(AmpMark(0, node_count, True, notice_index))
        if part is not None:
            unmanaged.append(_Unmanaged(part, notice_index, cover))
        elif cover is not None:
            unmanaged.append(_Unmanaged(None, notice_index, cover))
        view.omission_notices.append(notice)
    return view, withheld, unmanaged


def _with_listed_names(
    outline: SecurityOutline, unmanaged: Sequence[_Unmanaged], attachments: list[dict[str, Any]],
) -> SecurityOutline:
    """``outline`` whose notices for the ``unmanaged`` parts name the attachments that hold them."""
    listed: dict[tuple[str, bytes], deque[str]] = {}
    for entry in attachments:
        name = _sanitize_attachment_filename(entry.get("filename"))
        payload = _slot_bytes(entry)
        if name and payload is not None:
            key = str(entry.get("mail_content_type") or ""), hashlib.sha256(payload).digest()
            listed.setdefault(key, deque()).append(name)
    notices = list(outline.notices)
    for ref in {id(notice.attachment): notice.attachment for notice in notices}.values():
        # Each attachment is named for one part.
        names = listed.get((ref.content_type, ref.digest)) if ref is not None else None
        if ref is not None and names and ref.filename in names:
            names.remove(ref.filename)
    for part, index, _cover in unmanaged:
        if part is None:
            continue
        digest = decoded_digest(part)
        names = listed.get((part.get_content_type(), digest)) if digest is not None else None
        if names and digest is not None:
            notices[index] = replace(
                notices[index], attachment=AttachmentRef(part.get_content_type(), names.popleft(), digest),
            )
    return replace(outline, notices=tuple(notices))


def _hide_attached_security_parts(message: Message) -> bool:
    """Mark the unnamed security parts of messages attached to ``message`` as attachments; whether there were any.

    An attached message is read on its own, from its bytes. Without the mark
    mail-parser decodes such a part as body text of the outer message too, and
    reports a charset defect for a binary one.
    """
    hidden = False
    stack = [(message, False)]
    while stack:
        part, attached = stack.pop()
        kind = part.get_content_type()
        children = _child_parts(part)
        attached = attached or is_isolated_type(kind)
        stack.extend((child, attached) for child in children)
        if not attached:
            continue
        for index, child in enumerate(children):
            child_kind = child.get_content_type()
            ciphertext = child_kind == "application/octet-stream" and (
                kind == "multipart/encrypted"
                or (index > 0 and children[index - 1].get_content_type() == "application/pgp-encrypted")
            )
            if (
                (ciphertext or child_kind in _ATTACHED_SECURITY_TYPES) and not child.is_multipart()
                and child.get_content_disposition() != "attachment" and not _declared_filename(child)
            ):
                del child["Content-Disposition"]
                child["Content-Disposition"] = "attachment"
                hidden = True
    return hidden


def _read_by_mailparser(raw: bytes, message: Message) -> mailparser.MailParser:
    """``read_with_mailparser``, which also leaves the security parts of attached messages to those."""
    if not _hide_attached_security_parts(message):
        return read_with_mailparser(raw, message)
    parser_message = _leniently_parsed_message(raw)
    _hide_attached_security_parts(parser_message)
    return mailparser.MailParser(parser_message)


def _bounded_headers_defect(count: int) -> PartDefect:
    return PartDefect(
        part_id="root",
        code="mime_defect",
        message=f"{count} header field(s) are too long to be read in full",
        severity="warning",
    )


def _part_is_actual_tnef(node: Message, filename: str) -> bool:
    """Whether ``node`` is an actual TNEF container (typed TNEF, or TNEF-named with valid signature)."""
    kind = node.get_content_type()
    if not may_be_tnef(kind, filename):
        return False
    if kind in TNEF_TYPES:
        return True
    # Name-only candidate (e.g. application/octet-stream named winmail.dat): require the 4-byte signature.
    if str(node.get("Content-Transfer-Encoding") or "").strip().lower() == "base64":
        raw_payload = node.get_payload()
        if not isinstance(raw_payload, str):
            return False
        # Decode only the first 8 non-whitespace base64 chars to inspect the 4-byte signature cheaply.
        prefix_chars: list[str] = []
        for ch in raw_payload:
            if not ch.isspace():
                prefix_chars.append(ch)
                if len(prefix_chars) == 8:
                    break
        if len(prefix_chars) < 6:
            return False
        try:
            head = base64.b64decode("".join(prefix_chars[:8]).ljust(8, "="))
        except binascii.Error:
            return False
        return head.startswith(b"\x78\x9f\x3e\x22")
    raw_bytes = node.get_payload(decode=True)
    return isinstance(raw_bytes, bytes) and raw_bytes.startswith(b"\x78\x9f\x3e\x22")


def _has_tnef_candidate_in_tree(
    stdlib_message: Message,
    candidates: Sequence[_StdlibAttachmentCandidate],
    indexed_isolated: Mapping[int, dict[str, Any]],
) -> bool:
    """Whether ``stdlib_message``, ``candidates``, or any opaque forward holds an actual TNEF container."""
    if any(_part_is_actual_tnef(candidate.part, candidate.filename) for candidate in candidates):
        return True
    for node in stdlib_message.walk():
        if not node.is_multipart() and _part_is_actual_tnef(
            node, _sanitize_attachment_filename(_declared_filename(node)),
        ):
            return True
    scanned_bytes = 0
    for attachment in indexed_isolated.values():
        if (
            not attachment.get("wire_opaque")
            or attachment.get("mail_content_type") not in _FORWARDED_TYPES
            or not attachment.get("payload")
        ):
            continue
        payload = str(attachment["payload"])
        approx_bytes = (len(payload) * 3) // 4
        if scanned_bytes + approx_bytes > 64 * 1024 * 1024:
            break
        scanned_bytes += approx_bytes
        try:
            decoded = base64.b64decode(payload)
            inner_msg = _parsed_message(decoded)
        except Exception:
            continue
        for node in inner_msg.walk():
            if not node.is_multipart() and _part_is_actual_tnef(
                node, _sanitize_attachment_filename(_declared_filename(node)),
            ):
                return True
    return False


def _direct_tnef_from_refused_opaque(
    content: bytes,
    *,
    source: Path,
    state: _ContainerState,
    depth: int,
) -> list[TnefOccurrence]:
    """Extract direct TNEF container inventory from an over-limit opaque forward without admitting its message.

    ``depth`` is the one of that message.
    """
    try:
        inner_msg = _parsed_message(content)
    except Exception:
        return []
    found_parts: list[tuple[str, bytes]] = []
    stack = [inner_msg]
    while stack:
        node = stack.pop()
        kind = node.get_content_type()
        if node is not inner_msg and is_isolated_type(kind):
            continue
        if node.is_multipart():
            payload = node.get_payload()
            if isinstance(payload, list):
                stack.extend(reversed([child for child in payload if isinstance(child, Message)]))
            continue
        if not may_be_tnef(kind, _sanitize_attachment_filename(_declared_filename(node))):
            continue
        data: bytes | None
        if str(node.get("Content-Transfer-Encoding") or "").strip().lower() == "base64":
            raw_payload = node.get_payload()
            try:
                data = decode_mime_base64(raw_payload) if isinstance(raw_payload, str) else None
            except binascii.Error:
                data = None
        else:
            raw_bytes = node.get_payload(decode=True)
            data = raw_bytes if isinstance(raw_bytes, bytes) else None
        if (data is not None and data.startswith(b"\x78\x9f\x3e\x22")) or kind in TNEF_TYPES:
            found_parts.append((kind, data or b""))
    if not found_parts:
        return []
    from dead_letter.core._tnef import TnefContent, TnefOccurrence, read_tnef
    from dead_letter.core._mapi import add_defects, mapi_defect

    budget = state.start_budget()
    occurrences: list[TnefOccurrence] = []
    for _kind, data in found_parts:
        if not data.startswith(b"\x78\x9f\x3e\x22"):
            occ_content = TnefContent([mapi_defect("tnef_unreadable")])
        else:
            occ_content = read_tnef(
                data,
                source=source,
                budget=budget,
                depth=budget.max_depth,
                include_inline_data_uris=False,
                include_calendar_parts=False,
            )
        add_defects(state.defects, occ_content.defects)
        occurrences.append(TnefOccurrence(hashlib.sha256(data).digest(), occ_content, False, depth))
    return occurrences


class _ContainerState:
    """What the TNEF containers of a message and of the messages attached to it share.

    ``budget`` is only there once a container was found, or when the message came out
    of a container itself. From then on attached MIME messages count towards it too.
    A container can be found after more of them were read than it allows in all:
    ``is_late`` then tells to read the message again, with a budget from the start.
    """

    __slots__ = ("budget", "defects", "is_late", "_forwards", "_refused")

    def __init__(self, budget: CompoundBudget | None = None) -> None:
        self.budget = budget
        self.defects: list[PartDefect] = []
        self.is_late = False
        self._forwards = 0
        self._refused = False

    def start_budget(self) -> CompoundBudget:
        if self.budget is None:
            from dead_letter.core._cfb import CompoundBudget

            self.budget = CompoundBudget()
            self.is_late = self._forwards > self.budget.max_embedded_messages
            self.budget.embedded_messages = min(self._forwards, self.budget.max_embedded_messages)
        return self.budget

    def admit_forward(self, position: int, depth: int) -> bool:
        """Count an attached MIME message that is about to be parsed, or refuse it.

        It is the one at ``position``, from 1, in a message that is ``depth`` deep.
        """
        budget = self.budget
        if (
            position > MAX_EMBEDDED_MESSAGES or depth >= MAX_EMBEDDED_MESSAGE_DEPTH
            or (budget is not None and budget.embedded_messages >= budget.max_embedded_messages)
        ):
            self._refused = True
            return False
        if budget is None:
            self._forwards += 1
        else:
            budget.consume_embedded()
        return True

    def finish(self) -> list[PartDefect]:
        """The defects of all containers, and of attached messages that share their limits."""
        if self.budget is not None and self._refused:
            from dead_letter.core._mapi import add_defects, mapi_defect

            add_defects(self.defects, [mapi_defect("msg_embedded_limit_exceeded")])
        return self.defects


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
        _source_resolved=True,
    )


@_names_read_once()
def parse_eml_bytes(
    raw: bytes,
    *,
    source: str | Path,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
    include_calendar_parts: bool = True,
    include_header_metadata: bool = False,
    clean_header_metadata: bool = False,
    attachment_payload_types: Collection[str] | None = None,
    _embedded_depth: int = 0,
    _admit_embedded: Callable[[int], bool] | None = None,
    _shown_texts: Counter[tuple[str, bytes]] | None = None,
    _listed_parts: _ListedParts | None = None,
    _containers: _ContainerState | None = None,
    _container_budget: CompoundBudget | None = None,
    _source_resolved: bool = False,
) -> ParsedEmail:
    """Parse already-read bytes using the same MIME path as ``parse_eml``.

    ``source`` is provenance only: its contents are never read here. This lets
    bounded readers hash exactly the bytes that were parsed, without a second
    read of a potentially changing file or a second MIME implementation.
    ``include_calendar_parts=False`` skips decoding calendar payloads
    for callers that will not summarize them; the parts stay listed as
    attachments. ``include_header_metadata=True`` also reads the structured
    address and threading headers, which only the in-memory API returns, and
    ``clean_header_metadata`` removes hidden text from them before lists are
    split. Without ``include_attachment_payloads``, ``attachment_payload_types`` names
    the types whose payloads are decoded all the same; the rest is as without it.
    ``_admit_embedded`` is for a message that came out of a container with
    limits of its own: it gets the depth of each attached message about to be
    parsed, counts it, and returns False to leave it out. ``_shown_texts`` collects the unnamed other text shown as body
    here or in an attached message, which the enclosing message must not list.
    ``_listed_parts`` holds the unnamed other parts of attached messages that the
    outermost message lists, so a section leaves out only what is kept there.
    ``_containers`` is the state of the outermost message, for the TNEF containers
    here; ``_container_budget`` has the limits of the container the message came out of.
    """
    if type(raw) is not bytes:
        raise TypeError("expected_eml_bytes")
    source = (source if isinstance(source, Path) else Path(source)) if _source_resolved else Path(source).resolve()
    payload_types = None if include_attachment_payloads else attachment_payload_types
    collects_parts = include_attachment_payloads or payload_types is not None
    stub_options = {
        "include_attachment_payloads": collects_parts,
        "include_inline_data_uris": include_inline_data_uris,
        "include_calendar_parts": include_calendar_parts,
    }
    sent = raw
    parse_raw, stub_spans = _stubbed(raw, **stub_options)
    sent_headers: Mapping[str, Any] | None = None
    try:
        stdlib_message = _parsed_message(parse_raw)
        security = inspect_security(
            raw,
            stdlib_message,
            parse=_parsed_message,
            declared_filename=_declared_filename,
            parse_lenient=_leniently_parsed_message,
            stubbed=parse_raw if parse_raw is not raw else None,
            stub_spans=lambda: sorted(stub_spans.values()) or _find_stub_spans(
                raw, include_inline_data_uris=include_inline_data_uris,
            ),
            max_depth=MAX_EMBEDDED_MESSAGE_DEPTH,
        )
        if security is not None and security.raw is not raw:
            # From here on the rewritten message is the message, except for its headers.
            raw = security.raw
            parse_raw, stub_spans = _stubbed(raw, **stub_options)
            stdlib_message = _parsed_message(parse_raw)
            if (root_headers := security.root_headers) is not None:
                sent_headers = read_with_mailparser(root_headers, _parsed_message(root_headers)).headers
        clean = (
            _clean_stdlib_reading(stdlib_message) if security is None and _stdlib_fast_path_allowed() else None
        )
        # The readers below take from either one only what both have.
        parsed = (
            _read_by_mailparser(parse_raw, stdlib_message) if clean is None else cast(mailparser.MailParser, clean)
        )
    except (MailParserRecursionError, RecursionError) as exc:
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

    subject = _wire_subject(stdlib_message)
    parser_message = getattr(parsed, "message", None)
    if not isinstance(parser_message, Message):
        parser_message = None
    # No reader below takes a body text from ``parsed``, whose texts are normalized.
    texts = _with_texts_as_sent(parsed) if clean is None else parsed
    reading = _read_body(parse_raw, parsed, texts, stdlib_message, parser_message)
    candidates = _collect_stdlib_attachment_candidates(stdlib_message, reading.recovered)
    plain_parts, html_parts, body_sequence = reading.plain_parts, reading.html_parts, reading.sequence
    # mail-parser flattens forwarded messages, reads every message/* part as
    # body text and dual-lists named inline text. Its body fallback can also
    # contain raw calendar data. Only in these cases do we need to decode the
    # scoped body again. Also apply our charset fallback to explicitly declared
    # legacy or unsupported body codecs.
    scoped_body = reading.scoped or any(
        c.part.get_content_type() in CALENDAR_TYPES
        or (
            c.filename and c.part.get_content_type() in {"text/plain", "text/html"}
            and (c.disposition == "inline" or _name_was_dropped(c.part))
        )
        for c in candidates if not c.late
    )
    scoped_body = scoped_body or any(
        _part_charset(part) not in (None, "us-ascii", "utf-8")
        for part in (*plain_parts, *html_parts)
    )
    if texts is None:
        texts, scoped_body = parsed, True
    recovered_texts = None
    if not scoped_body and _EPILOGUE_RECOVERY_CATEGORIES.intersection(
        getattr(parsed, "defects_categories", None) or ()
    ):
        recovered_texts = _recovered_body_texts(texts)
        scoped_body = recovered_texts is None
    text_body_part_ids: set[int] | None = None
    text_body_part_counts: Counter[str] | None = None
    text_body_parts_list: list[str] = []
    flowed_unmapped = False
    flowed_sources = [stdlib_message, parser_message, *(entity.message for entity in reading.recovered)]
    if scoped_body:
        text_body_parts_list = [_decode_text_part(part) for part in plain_parts]
        text_body = keep_literal_quotes("\n".join, text_body_parts_list)
        text_body_part_ids = {id(part) for part in plain_parts}
        html_bodies = [body for part in html_parts if (body := _decode_text_part(part))]
    elif recovered_texts is not None:
        plain_texts, html_texts, _ = recovered_texts
        html_bodies = [body for body in html_texts if body]
        text_body_parts_list, flowed_unmapped = _unwrap_flowed_texts(plain_texts, plain_parts, flowed_sources)
        text_body = keep_literal_quotes("\n".join, text_body_parts_list)
        text_body_part_counts = Counter(text_body_parts_list)
    else:
        html_bodies = [body for body in (texts.text_html or []) if body]
        text_body_parts_list, flowed_unmapped = _unwrap_flowed_texts(
            list(texts.text_plain or ()), plain_parts, flowed_sources,
        )
        text_body = keep_literal_quotes("\n".join, text_body_parts_list)
        text_body_part_counts = Counter(text_body_parts_list)
    # A late calendar part keeps other text out of the body like any calendar
    # part, but mail-parser's own plain and HTML text is still used.
    other_text_shown = (
        not scoped_body and not text_body and not html_bodies
        and not any(c.late and c.part.get_content_type() in CALENDAR_TYPES for c in candidates)
    )
    security, withheld, unmanaged = _withheld_parts(
        security, stdlib_message, parser_message, candidates, reading.recovered, body_is_empty=other_text_shown,
    )
    other_text_shown = other_text_shown and not withheld
    if other_text_shown:
        text_body = _other_body_text(texts, stdlib_message, candidates, _listed_parts)
    shown_texts = (
        _texts_shown_as_body(parsed, stdlib_message if parser_message is None else parser_message)
        if other_text_shown else Counter()
    )
    # Consecutive body parts (multipart/mixed siblings) are all content; a
    # single shown part keeps the selection below.
    sequential_html = _compose_sequential_body(body_sequence)
    if sequential_html is not None:
        html_bodies = [sequential_html]
    elif html_bodies:
        selected_html_parts = [
            part for part in body_sequence if part.get_content_subtype() == "html"
        ]
        if selected_html_parts and len(selected_html_parts) < len(html_parts):
            # When multipart/alternative dropped an earlier HTML alternative,
            # use only the selected HTML branch(es) so an empty/whitespace
            # winning HTML branch cannot resurrect an unselected earlier HTML part.
            html_bodies = [
                body
                for part in selected_html_parts
                if (body := _decode_text_part(part)).strip()
            ]
    defects = _extract_part_defects(parsed)
    if flowed_unmapped:
        defects.append(PartDefect(
            part_id="root", code="format_flowed_unmapped", severity="warning",
            message="a format=flowed text could not be matched to its part; its line breaks are kept as sent",
        ))
    if security is not None:
        defects.extend(security.defects)
    if bounded := bounded_header_count(stdlib_message) + reading.bounded_epilogue:
        defects.append(_bounded_headers_defect(bounded))
    mime_model = build_mime_model(text_body=text_body, html_bodies=html_bodies, defects=defects)
    selected_candidate = select_body_candidate(mime_model) if mime_model.body_candidates else None
    html_body = selected_candidate.content if selected_candidate is not None and selected_candidate.kind == "html" else None
    selected_body_kind = selected_candidate.kind if selected_candidate is not None else None
    all_selected_html = bool(body_sequence) and all(
        part.get_content_subtype() == "html" for part in body_sequence
    )
    empty_html_alternative = selected_body_kind == "plain" and (
        all_selected_html or _has_empty_html_alternative(reading.html_alternatives)
    )
    empty_html_only = selected_body_kind is None and all_selected_html
    fallback_text_body: str | None = None
    fallback_text_body_parts_list: list[str] = []
    if len(reading.fallback_plain_parts) < len(plain_parts):
        fallback_text_body_parts_list = [_decode_text_part(part) for part in reading.fallback_plain_parts]
        fallback_text_body = keep_literal_quotes("\n".join, fallback_text_body_parts_list)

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
    containers = _ContainerState(_container_budget) if _containers is None else _containers
    if _containers is None and _container_budget is None and _has_tnef_candidate_in_tree(
        stdlib_message, candidates, indexed_isolated,
    ):
        # Activate the shared container budget before admitting the first forward so
        # excess forwards are refused immediately rather than parsed twice (T-R2-1).
        containers.start_budget()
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
        if payload is None:
            continue
        if _admit_embedded is not None:
            if not _admit_embedded(_embedded_depth + 1):
                continue
        elif not containers.admit_forward(forwards, _embedded_depth):
            if attachment.get("wire_opaque") and containers.budget is not None:
                refused_tnef = _direct_tnef_from_refused_opaque(
                    base64.b64decode(payload), source=source, state=containers, depth=_embedded_depth + 1,
                )
                if refused_tnef:
                    attachment["_refused_tnef_occurrences"] = refused_tnef
            continue
        content = base64.b64decode(payload)
        embedded_shown: Counter[tuple[str, bytes]] = Counter()
        try:
            embedded = parse_eml_bytes(
                content,
                source=source,
                include_attachment_payloads=False,
                include_inline_data_uris=False,
                include_calendar_parts=False,
                _embedded_depth=_embedded_depth + 1,
                _admit_embedded=_admit_embedded,
                _shown_texts=embedded_shown,
                # The parts of a forward that is base64-encoded or uuencoded, or not
                # in the stdlib tree, are not listed. An equal one belongs to another.
                _listed_parts=(
                    _ListedParts([]) if attachment.get("wire_opaque") or position >= in_stdlib_tree
                    else _listed_parts
                ),
                _containers=containers,
                _source_resolved=True,
            )
        except Exception:
            # Still recorded as an attachment; only its rendered section is lost.
            continue
        embedded.attachment_ref = AttachmentRef(
            kind, _sanitize_attachment_filename(attachment["filename"]), hashlib.sha256(content).digest(),
        )
        embedded_parsed.append(embedded)
        attachment["_embedded_message"] = embedded
        # This message's own tree does not hold the decoded parts of an encoded
        # forward, or any part of one it lacks. An equal text in it belongs to
        # another forward.
        if not attachment.get("wire_encoded") and position < in_stdlib_tree:
            attached_shown.update(embedded_shown)

    # Each unnamed other text part ends in one place: shown as body, here or in
    # an attached message's section, or listed as an attachment.
    declared = candidates
    candidates = _without_known_late_parts(candidates, parsed, texts, other_text_shown=other_text_shown)
    candidates = _without_shown_texts(candidates, shown_texts, attached=False)
    candidates = _without_shown_texts(candidates, attached_shown, attached=True)
    if _shown_texts is not None:
        _shown_texts.update(shown_texts + attached_shown)
    raw_attachments = _ordered_attachments(
        parse_raw, parsed, texts, stdlib_message, candidates, indexed_isolated, defects,
        include_attachment_payloads=include_attachment_payloads,
        include_inline_data_uris=include_inline_data_uris,
        include_calendar_parts=include_calendar_parts,
    )
    raw_attachments = _with_content_ids_as_sent(raw_attachments, declared)

    outline: SecurityOutline | None = None
    if security is not None:
        outline = _outlined(security, stdlib_message, reading, unmanaged)
        if unmanaged:
            outline = _with_listed_names(outline, unmanaged, raw_attachments)
            if security.amp_info is not None and security.amp_info.attachment is None:
                kept = (notice.attachment for notice in outline.notices if notice.kind == "amp_only")
                security.amp_info = replace(security.amp_info, attachment=next(kept, None))

    for part in raw_attachments:
        defects.extend(part.get("wire_defects", ()))

    base64_parts: dict[int, AttachmentPart] = {}
    has_tnef = (
        any(map(is_tnef_entry, raw_attachments))
        or any(embedded._tnef_occurrences for embedded in embedded_parsed)
        or any(part.get("_refused_tnef_occurrences") for part in raw_attachments)
    )
    slot_kinds: list[str] | None = [] if has_tnef and collects_parts else None
    if payload_types is not None:
        for entry in raw_attachments:
            if entry.get("mail_content_type") in payload_types and "_unread_part" in entry:
                entry["payload"] = _encode_stdlib_part_payload(entry["_unread_part"], charset=entry["charset"])
    unread_defects = [] if security is None or include_attachment_payloads else [
        # With payloads, this is found when they are decoded.
        PartDefect(
            part_id=name, code="mime_defect", severity="warning",
            message=f"Attachment {name!r} has no decodable payload",
        )
        for name in security.undecodable
    ]
    defects.extend(unread_defects)
    part_defects: list[PartDefect] = []
    attachment_parts = (
        collect_attachment_parts(
            raw_attachments, defects=part_defects, base64_parts=base64_parts, slot_kinds=slot_kinds,
            content_types=payload_types,
        )
        if collects_parts
        else []
    )
    defects.extend(defect for defect in part_defects if defect not in unread_defects)
    if collects_parts and stub_spans:
        raw_view = memoryview(raw)
        for part in attachment_parts:
            span = stub_spans.pop(part.payload, None)
            if span is not None:
                start, end = span
                part.payload = base64.b64decode(raw_view[start:end])

    # Inline CIDs inside attached message/rfc822 parts stay isolated from the
    # outer message's CID resolution while keeping flattened attachment inventory.
    outer_cid_attachments = [
        part for part in raw_attachments if not part.get("_from_attached_message")
    ]
    outer_body_cids = [
        cid
        for part in (*plain_parts, *html_parts)
        if (cid := str(part.get("Content-ID") or "").strip().strip("<>"))
    ]
    ambiguous_inline_cids = collect_ambiguous_inline_cids(
        outer_cid_attachments,
        extra_content_ids=outer_body_cids,
    )
    inline_cid_to_data_uri, inline_cid_skip_reasons = (
        collect_inline_cid_data_uris_with_skips(
            outer_cid_attachments,
            extra_content_ids=outer_body_cids,
            # Read only now: stub markers were replaced by the real payloads above.
            decoded_payloads={key: part.payload for key, part in base64_parts.items()},
        )
        if include_inline_data_uris
        else ({}, {})
    )

    parsed_email = ParsedEmail(
        source=source,
        subject=subject,
        sender=sender,
        date=date_value,
        text_body=text_body or "",
        html_body=html_body,
        headers=_normalize_headers(dict(parsed.headers or {} if sent_headers is None else sent_headers)),
        attachments=collect_attachment_names(raw_attachments),
        attachment_parts=attachment_parts,
        inline_cid_to_filename=collect_inline_cid_map(
            outer_cid_attachments,
            extra_content_ids=outer_body_cids,
        ),
        inline_cid_to_data_uri=inline_cid_to_data_uri,
        calendar_parts=extract_calendar_parts(raw_attachments)
        if include_calendar_parts
        else [],
        oversized_calendar_parts=count_oversized_calendar_parts(raw_attachments)
        if include_calendar_parts
        else 0,
        body_candidates=mime_model.body_candidates,
        selected_body_kind=selected_body_kind,
        defects=defects,
        embedded_messages=embedded_parsed,
        report_parts=report_parts,
        inline_cid_skip_reasons=inline_cid_skip_reasons,
        ambiguous_inline_cids=ambiguous_inline_cids,
        outer_body_cids=frozenset(outer_body_cids),
        empty_html_alternative=empty_html_alternative,
        empty_html_only=empty_html_only,
        fallback_text_body=fallback_text_body,
        text_body_parts=tuple(text_body_parts_list) if len(text_body_parts_list) > 1 else (),
        fallback_text_body_parts=(
            tuple(fallback_text_body_parts_list) if len(fallback_text_body_parts_list) > 1 else ()
        ),
        sequential_body_segments=_sequential_body_segments(
            body_sequence,
            reading.html_alternatives,
            text_body_part_ids=text_body_part_ids,
            text_body_part_counts=text_body_part_counts,
        ),
        raw_header_metadata=(
            _header_metadata(stdlib_message, strip_hidden_text=clean_header_metadata)
            if include_header_metadata and _embedded_depth == 0 else None
        ),
        security_parts=security.security_parts if security is not None else [],
        amp_info=security.amp_info if security is not None else None,
        omission_notices=security.omission_notices if security is not None else [],
        protected_cids=security.protected_cids if security is not None else frozenset(),
        security_outline=outline,
        _source_resolved=True,
    )
    if has_tnef:
        from dead_letter.core._tnef import add_tnef_content  # Few messages need the MAPI modules.

        add_tnef_content(
            parsed_email,
            raw_attachments,
            slot_kinds=slot_kinds,
            read_bytes=lambda entry: part.payload if (part := base64_parts.get(id(entry))) else _slot_bytes(entry),
            state=containers,
            depth=_embedded_depth,
            include_inline_data_uris=include_inline_data_uris,
            include_calendar_parts=include_calendar_parts,
        )
    if payload_types is not None:
        # The files of a TNEF container have any type. The other two tell which names have a
        # file, and here most have none for no fault of theirs.
        parsed_email.attachment_parts = [
            part for part in parsed_email.attachment_parts if part.content_type in payload_types
        ]
        parsed_email._attachment_slot_kinds, parsed_email._attachment_part_refs = [], []
    if _containers is None:
        if containers.is_late:
            # The limits cover the attached messages before the first container too.
            from dead_letter.core._cfb import CompoundBudget

            return parse_eml_bytes(
                sent,
                source=source,
                include_attachment_payloads=include_attachment_payloads,
                include_inline_data_uris=include_inline_data_uris,
                include_calendar_parts=include_calendar_parts,
                include_header_metadata=include_header_metadata,
                clean_header_metadata=clean_header_metadata,
                attachment_payload_types=attachment_payload_types,
                _container_budget=CompoundBudget(),
                _source_resolved=True,
            )
        parsed_email._tnef_occurrences = []  # No other message lists them.
        # One warning for all containers, also those in attached messages.
        codes = {defect.code for defect in parsed_email.defects}
        parsed_email.defects += [defect for defect in containers.finish() if defect.code not in codes]
    plain_candidates = (
        text_body or "",
        *text_body_parts_list,
        fallback_text_body or "",
        *fallback_text_body_parts_list,
    )
    if outline is not None or any(
        is_inline_pgp_message(candidate)
        or (candidate.count("-") >= 10 and "-----BEGIN PGP MESSAGE" in clean_header_value("Subject", candidate))
        for candidate in plain_candidates
    ):
        # What is shown decides them, so the rules for that are those of the pipeline.
        from dead_letter.core._pipeline import security_as_rendered

        security_as_rendered(parsed_email)
    return parsed_email
