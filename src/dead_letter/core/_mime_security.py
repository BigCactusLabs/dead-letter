"""S/MIME, OpenPGP/MIME and AMP parts of a message (RFC 8551, RFC 3156, AMP for Email).

The body and attachment readers know nothing of these parts. A message that
holds one is rewritten in memory first, in the two ways they already handle:

* A part the reader must not see as body (a signature, ciphertext, an OpenPGP
  control part, AMP) becomes a named base64 attachment of the same decoded bytes.
* An opaque S/MIME ``signed-data`` part becomes a ``multipart/mixed`` of the
  MIME entity it encapsulates and the original part.

A message whose MIME structure hides such parts from a strict parser is repaired
in memory before that, so they are found like any others: see ``_repaired``.

Only the spans of those parts change. A message without one is not touched, and
the source file never is. No signature is verified and nothing is decrypted or
decompressed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from copy import copy
from dataclasses import dataclass, field
from email.message import Message
from email.policy import compat32
from email.utils import collapse_rfc2231_value
from pathlib import PurePosixPath
from typing import Literal, NamedTuple
from urllib.parse import quote

try:
    # The reader and limits mail-parser uses for the parts in a root epilogue.
    from mailparser.epilogue import EpilogueFeedParser, EpilogueLimitError
except ImportError:  # pragma: no cover - mail-parser releases without epilogue recovery
    EpilogueFeedParser, EpilogueLimitError = None, RecursionError

from dead_letter.core._asn1_cms import CmsInspection, inspect_cms
from dead_letter.core._html_parser import parse_html
from dead_letter.core._mime_epilogue import _epilogue_spans
from dead_letter.core._mime_stub import _STUB_PREFIX
from dead_letter.core._unicode_hidden import clean_header_value
from dead_letter.core.attachments import (
    CALENDAR_TYPES,
    _sanitize_attachment_filename,
    decode_mime_base64,
    is_isolated_type,
)
from dead_letter.core.charset_labels import decode_labelled
from dead_letter.core.types import (
    AmpInfo,
    AttachmentRef,
    OmissionNotice,
    OutlineCover,
    PartDefect,
    SecurityOutline,
    SecurityPart,
)

AMP_TYPE = "text/x-amp-html"
_PKCS7_MIME_TYPES = frozenset({"application/pkcs7-mime", "application/x-pkcs7-mime"})
_PGP_CONTROL_TYPE = "application/pgp-encrypted"
_SIGNATURE_TYPES: dict[str, tuple[Literal["smime", "openpgp"], str]] = {
    "application/pkcs7-signature": ("smime", "smime.p7s"),
    "application/x-pkcs7-signature": ("smime", "smime.p7s"),
    "application/pgp-signature": ("openpgp", "signature.asc"),
}
_SPECIAL_TYPES = frozenset({
    "multipart/signed", "multipart/encrypted", AMP_TYPE, _PGP_CONTROL_TYPE, *_PKCS7_MIME_TYPES,
})
# The ``smime-type`` values that agree with each CMS content type.
_SMIME_TYPES = {
    "enveloped": frozenset({"enveloped-data"}),
    "auth_enveloped": frozenset({"authenveloped-data"}),
    "encrypted": frozenset({"enveloped-data"}),
    "signed": frozenset({"signed-data", "signed-receipt", "certs-only"}),
    "certs_only": frozenset({"certs-only"}),
    "compressed": frozenset({"compressed-data"}),
}
_KNOWN_SMIME_TYPES = frozenset().union(*_SMIME_TYPES.values())
_MAX_PARAMETER_LENGTH = 100

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LINE_RE = re.compile(rb"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_FIELD_NAME_RE = re.compile(rb"([!-9;-~]+)[ \t]*:")
_HEADER_LINE_RE = re.compile(rb"From |[!-9;-~]*:|[ \t]")
_PGP_VERSION_RE = re.compile(r"^[ \t]*version[ \t]*:[ \t]*1[ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
_PGP_COMMENT_RE = re.compile(r"[ \t]*comment[ \t]*:", re.IGNORECASE)
_PGP_MESSAGE_LINE_RE = re.compile(r"^-----BEGIN PGP MESSAGE(?:, PART [0-9/]+)?-----[ \t]*\r?$", re.MULTILINE)
_ARMOR_HEADER_RE = re.compile(r"-----BEGIN (PGP MESSAGE(?:, PART [0-9]+(?:/[0-9]+)?)?)-----[ \t]*")
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
# In a text that is decoded for its role, before its declared charset.
# Check 4-byte UTF-32 BOMs before 2-byte UTF-16LE (whose 2-byte prefix matches UTF-32LE).
_BYTE_ORDER_MARKS = (
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
# Structural repairs of one message, each of which parses it again.
_MAX_REPAIRS = 8
# The limits mail-parser sets for the parts it reads from a root epilogue.
_MAX_EPILOGUE_PARTS = 4096
_MAX_EPILOGUE_CHARACTERS = 8 * 1024**2
# Every part handled here has one of these subtypes, and no header folds inside a token.
_SPECIAL_SUBTYPE_RE = re.compile(rb"pkcs7-mime|pgp-encrypted|x-amp-html|signed|encrypted", re.IGNORECASE)
# A part that is never body text, declared inside a multipart that was not split.
_HELD_TYPE_RE = re.compile(
    r"^content-type[ \t]*:\s*(?:"
    r"(?P<amp>text/x-amp-html)"
    r"|(?P<smime>application/(?:x-)?pkcs7-mime)"
    r"|(?P<openpgp_encrypted>multipart/encrypted)"
    r"|(?P<openpgp_control>application/pgp-encrypted)"
    r"|(?P<signature>application/(?:x-)?pkcs7-signature|application/pgp-signature|multipart/signed)"
    r")\b",
    re.IGNORECASE | re.MULTILINE,
)
_OCTET_STREAM_HEADER_RE = re.compile(
    r"^content-type[ \t]*:\s*application/octet-stream\b",
    re.IGNORECASE | re.MULTILINE,
)
# Marks a part that was kept whole for the next reading. Its value is never the sender's.
_WHOLE_FIELD = "X-Dead-Letter-Whole"


class _QuietSecurityTypes(logging.Filter):
    """Drop mail-parser's note that it has no use for a text of a type handled here.

    It logs every such part inside an attached message too. Without a logging
    setup Python prints that to stderr, for mail with nothing wrong in it.
    """

    _TYPES = frozenset(
        kind.partition("/")[2] for kind in (*_SPECIAL_TYPES, *_SIGNATURE_TYPES)
    )
    _NOTE_RE = re.compile(r"Email content '([^']*)' not handled")

    def filter(self, record: logging.LogRecord) -> bool:
        note = self._NOTE_RE.fullmatch(record.getMessage())
        return note is None or note.group(1) not in self._TYPES


logging.getLogger("mailparser.core").addFilter(_QuietSecurityTypes())


def is_inline_pgp_message(text: str) -> bool:
    """Whether the whole of ``text`` is one armored OpenPGP message, not text that mentions one."""
    text = text.strip("\ufeff \t\r\n")
    if not text.startswith("-----BEGIN PGP MESSAGE"):
        return False
    first, *inner = _LINE_BREAK_RE.split(text)
    header = _ARMOR_HEADER_RE.fullmatch(first)
    return (
        header is not None and bool(inner) and inner.pop() == f"-----END {header.group(1)}-----"
        and not any(line.startswith("-----") for line in inner)
    )


def _is_pgp_signature(text: str | bytes) -> bool:
    """Whether the whole of ``text`` is one armored signature, read line by line like a message."""
    if isinstance(text, bytes):
        text = text.decode("latin-1")
    first, *inner = _LINE_BREAK_RE.split(text.strip("\ufeff \t\r\n"))
    return (
        first.rstrip(" \t") == "-----BEGIN PGP SIGNATURE-----"
        and bool(inner) and inner.pop() == "-----END PGP SIGNATURE-----"
        and not any(line.startswith("-----") for line in inner)
    )


def _is_pgp_control(text: str) -> bool:
    """Whether the whole of a text is the control information of RFC 3156, section 4."""
    lines = [line for line in _LINE_BREAK_RE.split(text) if line.strip() and not _PGP_COMMENT_RE.match(line)]
    return len(lines) == 1 and _PGP_VERSION_RE.fullmatch(lines[0]) is not None


def _is_signature_type(kind: str) -> bool:
    """Whether ``kind``, named by an unknown ``protocol``, can be the type of a signature.

    One that is shown as body, holds other parts or has rules of its own cannot.
    """
    maintype, _, subtype = kind.partition("/")
    return bool(maintype and subtype) and maintype != "multipart" and not (
        kind in {"text/plain", "text/html"} or kind in _SPECIAL_TYPES or kind in CALENDAR_TYPES
        or is_isolated_type(kind)
    )


class AmpMark(NamedTuple):
    """An AMP part: the walk positions from ``start`` to ``end`` can hold its static fallback."""

    start: int
    end: int
    root: bool  # Those are the whole message.
    notice: int  # Of its entry in ``omission_notices``.


@dataclass(slots=True)
class SecurityView:
    """A message as the body and attachment readers get it, and what was found in it.

    ``raw`` is the input object itself unless a part was rewritten. When the
    root entity was, ``root_headers`` holds the header block as sent.

    The remaining fields name parts by their position in the walk of the message
    parsed from ``raw``. ``contents`` holds the leaves that are content, unlike a
    signature, and ``covers`` which of ``contents`` each security part covers.
    ``omission_notices`` holds a notice for every AMP part: which of them apply,
    and the fallback and every scope, is known only once the body is chosen.
    """

    raw: bytes
    root_headers: bytes | None = None
    security_parts: list[SecurityPart] = field(default_factory=list)
    amp_info: AmpInfo | None = None
    omission_notices: list[OmissionNotice] = field(default_factory=list)
    defects: list[PartDefect] = field(default_factory=list)
    contents: list[int] = field(default_factory=list)
    covers: list[OutlineCover] = field(default_factory=list)
    amp_marks: list[AmpMark] = field(default_factory=list)
    protected_cids: frozenset[str] = frozenset()
    # Names of parts whose bytes cannot be decoded.
    undecodable: list[str] = field(default_factory=list)


def resolved_scopes(
    covers: Sequence[OutlineCover], count: int, visible: Callable[[int], bool],
) -> list[Literal["message", "part"]]:
    """``message`` for each layer with nothing visible outside it among ``count`` pieces of content.

    A piece is asked for only when that decides a scope, and mostly once.
    """
    ends: dict[bool, int | None] = {}

    def outermost(last: bool) -> int | None:
        if last not in ends:
            order = range(count - 1, -1, -1) if last else range(count)
            ends[last] = next((index for index in order if visible(index)), None)
        return ends[last]

    def whole(cover: OutlineCover) -> bool:
        if any(visible(index) for index in cover.outside):
            return False
        if cover.start and (first := outermost(False)) is not None and first < cover.start:
            return False
        return cover.end == count or (last := outermost(True)) is None or last < cover.end

    return ["message" if whole(cover) else "part" for cover in covers]


def static_fallback(
    outline: SecurityOutline, start: int, end: int, visible: Callable[[int], bool],
) -> Literal["html", "plain", "none"]:
    """The kind of body text among the leaves from ``start`` to ``end`` that a reader is shown."""
    shown = [index for index in range(start, end) if outline.leaves[index].shown]
    for kind in ("html", "plain"):
        if any(outline.leaves[index].kind == kind and visible(index) for index in shown):
            return kind
    if any(outline.leaves[index].fallback and visible(index) for index in range(start, end)):
        return "plain"
    return "none"


def resolved_amp(
    outline: SecurityOutline, visible: Callable[[int], bool], rendered: Literal["html", "plain", "none"] | None = None,
) -> tuple[list[OmissionNotice], list[Literal["html", "plain", "none"]]]:
    """The notices that apply, and the fallback of each AMP part.

    ``rendered`` is the kind of the body as rendered, if it was: it decides for an
    AMP part that is beside all of it.
    """
    known: dict[tuple[int, int], Literal["html", "plain", "none"]] = {}
    fallbacks: list[Literal["html", "plain", "none"]] = []
    unneeded: set[int] = set()
    for mark in outline.amp:
        if mark.whole and rendered is not None:
            found = rendered
        elif (found := known.get((mark.start, mark.end))) is None:
            found = known[mark.start, mark.end] = static_fallback(outline, mark.start, mark.end, visible)
        fallbacks.append(found)
        if found != "none":
            unneeded.add(mark.notice)
    return [notice for index, notice in enumerate(outline.notices) if index not in unneeded], fallbacks


class _Span(NamedTuple):
    """Where a part lies in the message, and the boundaries of the multiparts around it."""

    start: int
    body: int
    end: int
    boundaries: tuple[bytes, ...]


class _Edit(NamedTuple):
    """The new header fields, line break and body of the part at ``span``."""

    span: _Span
    fields: bytes
    newline: bytes
    body: bytes

    def entity(self) -> bytes:
        return b"".join((self.fields, self.newline, self.body))


class _Layer(NamedTuple):
    """An opaque signature already unwrapped, and how many of them are around its content."""

    defects: tuple[PartDefect, ...]
    depth: int


class _Stubbed(Exception):
    """A part is needed whose bytes were replaced before the message was parsed."""


class _Stubs:
    """Where the large attachments of ``raw`` were left out of ``stubbed``, while that copy is rewritten.

    ``find`` gives their spans in ``raw``. Nothing is located before the first change.
    """

    def __init__(self, raw: bytes, stubbed: bytes, find: Callable[[], Sequence[tuple[int, int]]]) -> None:
        self._raw = raw
        self._stubbed = stubbed
        self._find = find
        self._spans: Sequence[tuple[int, int]] = ()
        self._places: list[tuple[int, int]] | None = None

    def copy(self) -> _Stubs:
        other = _Stubs(self._raw, self._stubbed, self._find)
        other._spans, other._places = self._spans, self._places
        return other

    def _locate(self) -> list[tuple[int, int]]:
        self._spans = self._find()
        prev = 0
        for start, end in self._spans:
            if not (prev <= start <= end <= len(self._raw)):
                raise _Stubbed
            prev = end
        kept = len(self._raw) - sum(end - start for start, end in self._spans)
        size, rest = divmod(len(self._stubbed) - kept, max(len(self._spans), 1))
        places: list[tuple[int, int]] = []
        shift = 0
        for start, end in self._spans:
            place_start = start + shift
            place_end = place_start + size
            if not (0 <= place_start <= place_end <= len(self._stubbed)):
                raise _Stubbed
            places.append((place_start, place_end))
            shift += size - (end - start)
        if rest or size < 0 or self._put_back(self._stubbed, places) != self._raw:
            raise _Stubbed
        return places

    def _put_back(self, data: bytes, places: list[tuple[int, int]]) -> bytes:
        chunks: list[bytes | memoryview] = []
        view = memoryview(self._raw)
        end = 0
        for (start, stop), (raw_start, raw_end) in zip(places, self._spans, strict=True):
            chunks += data[end:start], view[raw_start:raw_end]
            end = stop
        chunks.append(data[end:])
        return b"".join(chunks)

    def move(self, edits: Sequence[tuple[int, int, bytes]]) -> None:
        """Follow ``edits`` of the copy, in order. One that reaches into an attachment needs its bytes."""
        places = self._locate() if self._places is None else self._places
        moved: list[tuple[int, int]] = []
        shift = at = 0
        for start, end in places:
            while at < len(edits) and edits[at][1] <= start:
                shift += len(edits[at][2]) - (edits[at][1] - edits[at][0])
                at += 1
            if at < len(edits) and edits[at][0] < end:
                raise _Stubbed
            moved.append((start + shift, end + shift))
        self._places = moved

    def restored(self, data: bytes) -> bytes:
        """``data``, the copy as rewritten, with the attachments in it; ``raw`` itself when it was not."""
        return self._raw if self._places is None else self._put_back(data, self._places)


def _rewritten(raw: bytes, edits: Iterable[tuple[int, int, bytes]], stubs: _Stubs | None) -> bytes:
    """``raw`` with each ``(start, end, new bytes)`` of ``edits`` applied; they do not overlap."""
    edits = sorted(edits, key=lambda edit: edit[:2])
    if stubs is not None:
        stubs.move(edits)
    chunks: list[bytes] = []
    end = 0
    for start, stop, new in edits:
        chunks += raw[end:start], new
        end = stop
    chunks.append(raw[end:])
    return b"".join(chunks)


def _children(part: Message) -> list[Message]:
    payload = part.get_payload() if part.is_multipart() else None
    return [child for child in payload if isinstance(child, Message)] if isinstance(payload, list) else []


def _own_parts(message: Message) -> Iterator[Message]:
    """The message and its parts in document order, without those of a message attached to it."""
    stack = [message]
    while stack:
        node = stack.pop()
        yield node
        if not is_isolated_type(node.get_content_type()):
            stack.extend(reversed(_children(node)))


def _held_types_in_bytes(node: Message, data: bytes) -> tuple[str, ...]:
    """Which parts that are never body text appear inside raw multipart bytes ``data``."""
    if not data:
        return ()
    text = _LINE_BREAK_RE.sub("\n", _role_text(node, data))
    raw_groups = list(dict.fromkeys(match.lastgroup or "" for match in _HELD_TYPE_RE.finditer(text)))
    if not raw_groups:
        return ()
    has_ciphertext = (
        _PGP_MESSAGE_LINE_RE.search(text) is not None
        or _OCTET_STREAM_HEADER_RE.search(text) is not None
    )
    resolved: list[str] = []
    for group in raw_groups:
        if group in {"openpgp_encrypted", "openpgp_control"}:
            mapped = "openpgp" if has_ciphertext else "openpgp_control"
        else:
            mapped = group
        if mapped not in resolved:
            resolved.append(mapped)
    return tuple(resolved)


def _held_types(node: Message) -> tuple[str, ...]:
    """Which parts that are never body text an unsplit multipart holds."""
    if node.get_content_maintype() != "multipart" or node.is_multipart():
        return ()
    data = _decoded(node)
    if data is None:
        raw_payload = getattr(node, "_payload", None)
        data = raw_payload.encode("latin-1", "replace") if isinstance(raw_payload, str) else b""
    return _held_types_in_bytes(node, data)


def has_special_part(message: Message) -> bool:
    """Whether the message itself, not one attached to it, holds a part handled here."""
    return any(node.get_content_type() in _SPECIAL_TYPES or _held_types(node) for node in _own_parts(message))


def special_leaves(message: Message) -> list[Message]:
    """The parts of the message itself that are never body text, whatever is known of them."""
    return [
        node for node in _own_parts(message)
        if not node.is_multipart() and (is_special_leaf_type(node.get_content_type()) or _held_types(node))
    ]


def security_content_ids(message: Message) -> set[str]:
    """The Content-IDs of the security and AMP parts of the message itself, signatures and ciphertext included."""
    found = []
    for node in _own_parts(message):
        kind = node.get_content_type()
        if not node.is_multipart() and (is_special_leaf_type(kind) or kind in _SIGNATURE_TYPES):
            found.append(node)
        children = _children(node)
        found += [
            child for index, child in enumerate(children)
            if child.get_content_type() == "application/octet-stream" and (
                kind == "multipart/encrypted"
                or (index > 0 and children[index - 1].get_content_type() == _PGP_CONTROL_TYPE)
            )
        ]
    return {cid for node in found if (cid := content_id(node))}


def content_id(part: Message) -> str:
    """The Content-ID of a part as the attachment readers spell it."""
    return str(part.get("Content-ID") or "").strip().strip("<>")


def is_special_leaf_type(content_type: str) -> bool:
    return content_type in _SPECIAL_TYPES and not content_type.startswith("multipart/")


def content_positions(message: Message) -> list[int]:
    """The walk positions of the leaves of the message, an attached message being one of them."""
    own = {
        id(node) for node in _own_parts(message)
        if is_isolated_type(node.get_content_type())
        or (not node.is_multipart() and (
            node.get_content_maintype() != "multipart"
            # One that could not be split.
            or bool((_decoded(node) or b"").strip())
        ))
    }
    return [index for index, node in enumerate(message.walk()) if id(node) in own]


def unmanaged_notice(part: Message) -> tuple[SecurityPart | None, OmissionNotice]:
    """What to report of a part of a special type that could not be made an attachment here."""
    kind = part.get_content_type()
    held = _held_types(part)
    if kind == AMP_TYPE or held[:1] == ("amp",):
        return None, OmissionNotice("amp_only")
    if held[:1] == ("smime",):
        return (
            SecurityPart("smime", "indeterminate", "part", readable=False, malformed=True),
            OmissionNotice("smime_unreadable"),
        )
    if held[:1] == ("signature",):
        return (
            SecurityPart("unknown", "signed", "part", malformed=True),
            OmissionNotice("smime_unreadable"),
        )
    if kind not in _PKCS7_MIME_TYPES:
        return unmanaged_ciphertext()
    package = _pkcs7_kind(inspect_cms(_decoded(part) or b""), _param(part, "smime-type").lower())
    return SecurityPart(
        "smime", package, "part", wrapper="opaque_cms" if package == "signed" else None, readable=False,
    ), OmissionNotice(_PKCS7_NOTICES.get(package, "smime_unreadable"))


def unmanaged_ciphertext() -> tuple[SecurityPart, OmissionNotice]:
    return (
        SecurityPart("openpgp", "encrypted", "part", readable=False, malformed=True),
        OmissionNotice("openpgp_encrypted"),
    )


def inspect_security(
    raw: bytes,
    message: Message,
    *,
    parse: Callable[[bytes], Message],
    declared_filename: Callable[[Message], str],
    parse_lenient: Callable[[bytes], Message] | None = None,
    stubbed: bytes | None = None,
    stub_spans: Callable[[], Sequence[tuple[int, int]]] | None = None,
    max_depth: int,
) -> SecurityView | None:
    """Find the security and AMP parts of ``raw``, or return None when it holds none.

    ``message`` is the result of ``parse`` for ``raw``, or for ``stubbed``, a
    copy whose large attachments were replaced; ``stub_spans`` then finds those in
    ``raw``. ``declared_filename`` reads the filename of a part. ``parse_lenient``
    also splits multiparts at boundaries that ``parse`` refuses. At most
    ``max_depth`` opaque signatures are unwrapped inside one another.
    """
    def inspected(data: bytes, message: Message, stubs: _Stubs | None) -> SecurityView | None:
        repair = _repaired(data, message, parse_lenient, stubs) if parse_lenient is not None else None
        if repair is not None and not repair.exhausted:
            repaired = parse(repair.raw)
            if any(map(repair.is_inside, special_leaves(repaired))):
                repair = None  # Not complete, and what is kept whole is kept as it was sent.
            else:
                data, stubs, message = repair.raw, repair.stubs, repaired
        if repair is None and not has_special_part(message):
            return None
        for unwrap in (True, False):
            left_out = stubs.copy() if stubs is not None else None
            view = _Inspector(
                data,
                parse=parse,
                declared_filename=declared_filename,
                max_depth=max_depth if unwrap else 0,
                repair=repair,
                stubs=left_out,
            ).run(message)
            if view is not None:
                break
        else:
            view, left_out = SecurityView(data, root_headers=repair.root_headers if repair is not None else None), stubs
        if left_out is not None:
            view.raw = left_out.restored(view.raw)
        return view

    if stubbed is not None:
        # The large attachments matter only when one of them is such a part.
        try:
            return inspected(stubbed, message, _Stubs(raw, stubbed, stub_spans or (lambda: ())))
        except _Stubbed:
            message = parse(raw)
    return inspected(raw, message, None)


def _param(part: Message, name: str) -> str:
    """A Content-Type parameter on one line, cut to a sane length."""
    try:
        value = part.get_param(name)
        text = "" if value is None else collapse_rfc2231_value(value)
    except (LookupError, ValueError):
        return ""
    return " ".join(_CONTROL_RE.sub(" ", str(text)).split())[:_MAX_PARAMETER_LENGTH]


def _transfer_encoding(part: Message) -> str:
    return str(part.get("Content-Transfer-Encoding", "")).strip().lower()


def _decoded(part: Message) -> bytes | None:
    """The bytes the attachment readers keep for a leaf; None when it cannot be decoded."""
    if _transfer_encoding(part) == "base64":
        payload = part.get_payload()
        try:
            return decode_mime_base64(payload) if isinstance(payload, str) else None
        except binascii.Error:
            return None
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def decoded_digest(part: Message) -> bytes | None:
    """The digest of an ``AttachmentRef`` for a part, or None when it cannot be decoded."""
    data = _decoded(part)
    return None if data is None else hashlib.sha256(data).digest()


def _role_text(part: Message, data: bytes) -> str:
    """The text of a part as its reader would see it, for telling its role. Its bytes are kept as they are."""
    for mark, codec in _BYTE_ORDER_MARKS:
        if data.startswith(mark):
            return data[len(mark):].decode(codec, "replace")
    try:
        charset = part.get_content_charset()
    except (LookupError, ValueError):
        charset = None
    return decode_labelled(data, charset or "utf-8").removeprefix("\ufeff")


def _holds_only_armor(part: Message, data: bytes) -> bool:
    """Whether all the text of a part is one armored OpenPGP message."""
    text = _role_text(part, data)
    if part.get_content_type() == "text/html" and "-----BEGIN PGP MESSAGE" in text:
        body = parse_html(text).body
        text = body.text(separator="\n") if body is not None else ""
    return is_inline_pgp_message(text)


def _is_ciphertext(part: Message, data: bytes) -> bool:
    return not part.is_multipart() and not is_isolated_type(part.get_content_type()) and (
        part.get_content_type() == "application/octet-stream" or _holds_only_armor(part, data)
    )


def _is_signature(part: Message, data: bytes, protocol: str = "") -> bool:
    """Whether a part is a signature: by its type, as armored text, or of the unknown type ``protocol``."""
    kind = part.get_content_type()
    return not part.is_multipart() and (
        kind in _SIGNATURE_TYPES
        or (kind == protocol and _is_signature_type(kind))
        or (part.get_content_maintype() == "text" and _is_pgp_signature(_role_text(part, data)))
    )


def _layer_parts(
    part: Message, whole: Callable[[Message], bool] = lambda part: False,
) -> tuple[list[Message], list[Message]]:
    """The leaves of an encrypted multipart itself, and the parts in it with rules of their own.

    The latter are other security containers, opaque packages, AMP, attached
    messages and what ``whole`` names. What is inside them is not looked into.
    """
    leaves: list[Message] = []
    nested: list[Message] = []
    stack = list(reversed(_children(part)))
    while stack:
        node = stack.pop()
        kind = node.get_content_type()
        if (kind in _SPECIAL_TYPES and kind != _PGP_CONTROL_TYPE) or is_isolated_type(kind) or whole(node):
            nested.append(node)
        elif node.is_multipart():
            stack.extend(reversed(_children(node)))
        else:
            leaves.append(node)
    return leaves, nested


def holds_only_armor(part: Message) -> bool:
    """``_holds_only_armor`` of a part as it was sent."""
    return not part.is_multipart() and _holds_only_armor(part, _decoded(part) or b"")


def _delimiters(raw: bytes, boundary: bytes, start: int, end: int) -> list[tuple[int, int, bool]]:
    """``(start, end, closing)`` of each delimiter line for ``boundary``, as the email parser reads them."""
    found = []
    pattern = re.compile(re.escape(b"--" + boundary) + rb"(--)?[ \t]*(?:\r\n|\r|\n|\Z)")
    for match in pattern.finditer(raw, start, end):
        if match.start() == start or raw[match.start() - 1] in b"\r\n":
            found.append((match.start(), match.end(), match.group(1) is not None))
    return found


def _before_line_break(raw: bytes, start: int, end: int) -> int:
    """``end`` without the line break before it, which belongs to the delimiter line."""
    if end - start >= 2 and raw[end - 2:end] == b"\r\n":
        return end - 2
    return end - 1 if end > start and raw[end - 1] in b"\r\n" else end


def _header_fields(block: bytes) -> list[tuple[str, bytes]]:
    """``(lowercase name, bytes)`` of each field of a header block, continuation lines included."""
    fields: list[tuple[str, list[bytes]]] = []
    for match in _LINE_RE.finditer(block):
        line = match.group()
        if not line.strip(b"\r\n"):
            break
        if line[:1] in b" \t" and fields:
            fields[-1][1].append(line)
            continue
        name = _FIELD_NAME_RE.match(line)
        fields.append((name.group(1).decode("ascii").lower() if name is not None else "", [line]))
    return [(name, b"".join(lines)) for name, lines in fields]


def _header_end(raw: bytes, start: int, end: int) -> int:
    """Where the body of the entity at ``start`` begins, as the email parser reads it."""
    for match in _LINE_RE.finditer(raw, start, end):
        if not match.group().strip(b"\r\n"):
            return match.end()
        if _HEADER_LINE_RE.match(match.group()) is None:
            return match.start()
    return end


def _is_mime_entity(content: bytes) -> bool:
    """Whether encapsulated content starts as a MIME entity, as S/MIME requires.

    CMS also signs plain files (a PDF kept as ``contract.pdf.p7m``), whose
    bytes are not a message to show.
    """
    described = False
    for number, match in enumerate(_LINE_RE.finditer(content)):
        line = match.group()
        if not line.strip(b"\r\n"):
            # An entity without header fields is plain text.
            return described or (number == 0 and b"\0" not in content)
        if number and line[:1] in b" \t":
            continue
        name = _FIELD_NAME_RE.match(line)
        if name is None:
            return False
        described = described or name.group(1).lower().startswith((b"content-", b"mime-version"))
    return described


class _Spans:
    """Where the parts of ``root`` lie in ``raw``, the message it was parsed from."""

    def __init__(self, raw: bytes, root: Message) -> None:
        self._raw = raw
        self._root = root
        self._parents = {id(child): node for node in _own_parts(root) for child in _children(node)}
        self._spans: dict[int, _Span | None] = {}

    def parent(self, part: Message) -> Message | None:
        return self._parents.get(id(part))

    def of(self, part: Message) -> _Span | None:
        """Where ``part`` lies, or None when its bytes are not where the parser read them."""
        if id(part) not in self._spans:
            parent = self._parents.get(id(part))
            if parent is not None:
                self._locate_children(parent)
            elif part is self._root:
                self._spans[id(part)] = self._checked_span(part, 0, len(self._raw), ())
        return self._spans.get(id(part))

    def _locate_children(self, parent: Message) -> None:
        children = _children(parent)
        for child in children:
            self._spans[id(child)] = None
        span = self.of(parent)
        try:
            boundary = (parent.get_boundary() or "").encode("ascii", "surrogateescape")
        except (LookupError, ValueError):
            return
        if span is None or not boundary:
            return
        entities: list[tuple[int, int]] = []
        start: int | None = None
        for line_start, line_end, closing in _delimiters(self._raw, boundary, span.start, span.end):
            if start is not None and line_start == start:
                start = line_end  # Delimiter lines in a row count once.
                continue
            if start is not None:
                entities.append((start, _before_line_break(self._raw, start, line_start)))
                start = None
            if closing:
                break
            start = line_end
        if start is not None:
            entities.append((start, span.end))
        if len(entities) != len(children):
            return
        for child, (entity_start, entity_end) in zip(children, entities, strict=True):
            self._spans[id(child)] = self._checked_span(
                child, entity_start, entity_end, (*span.boundaries, boundary),
            )

    def _checked_span(
        self, part: Message, start: int, end: int, boundaries: tuple[bytes, ...],
    ) -> _Span | None:
        if part.is_multipart():
            return _Span(start, start, end, boundaries)
        payload = getattr(part, "_payload", None)  # get_payload() would decode raw octets.
        if payload is None:
            payload = ""
        try:
            wire = payload.encode("ascii", "surrogateescape") if isinstance(payload, str) else None
        except UnicodeError:
            return None
        if wire is None:
            return None
        if part.get_content_maintype() == "multipart" and not self._raw.endswith(wire, start, end):
            # The parser leaves the line break of the next delimiter line in one it did not split.
            wire = wire[:_before_line_break(wire, 0, len(wire))]
        # Each multipart that ends without its close delimiter also loses a line break.
        for _ in range(len(boundaries) + 1):
            if len(wire) <= end - start and self._raw.endswith(wire, start, end):
                return _Span(start, end - len(wire), end, boundaries)
            end = _before_line_break(self._raw, start, end)
        return None


def _quoted_param(name: str, value: str) -> str:
    return f'{name}="{value}"' if re.fullmatch(r"[A-Za-z0-9./+=_-]+", value) else (
        f"{name}*=utf-8''{quote(value.encode('utf-8', 'replace'), safe='')}"
    )


class _Repair:
    """Makes parts visible that only a lenient parser finds, by rewriting the multiparts that hide them.

    Three things are repaired: a boundary that is not ASCII, a nested boundary
    that closes the multipart around it, and parts after the closing boundary of
    the message. The bytes of the parts do not change, nor do the delimiters of
    any other multipart.
    """

    def __init__(self, raw: bytes, parse: Callable[[bytes], Message], stubs: _Stubs | None) -> None:
        self.raw = raw
        self.stubs = stubs
        self._parse = parse
        self.root_headers: bytes | None = None
        # Boundaries of the multiparts that broke their standard.
        self.boundaries: set[str] = set()
        self.messages: dict[str, None] = {}
        self.exhausted: bool = False
        self._digest = hashlib.sha256(raw).hexdigest()[:40]
        self._splices: dict[tuple[int, int], bytes] = {}
        self._count = 0

    def step(self, message: Message) -> bool:
        """Repair what can be repaired at once in ``message``, the parsed ``raw``."""
        self._splices = {}
        spans = _Spans(self.raw, message)
        # A boundary that clashes is told from the one around it by both as they were sent.
        if not self._separate_clash(message, spans) and not self._replace_boundaries(message, spans):
            self._reopen(message)
        if not self._splices:
            return False
        self.raw = _rewritten(
            self.raw, ((start, stop, new) for (start, stop), new in self._splices.items()), self.stubs,
        )
        return True

    def copy(self) -> _Repair:
        """The repair as it is now, whatever the next steps do."""
        other = copy(self)
        other.stubs = self.stubs.copy() if self.stubs is not None else None
        other.boundaries, other.messages = set(self.boundaries), dict(self.messages)
        return other

    def is_inside(self, leaf: Message) -> bool:
        """Whether a multipart that is to be kept whole, as it was sent, holds a boundary written here."""
        payload = getattr(leaf, "_payload", None)
        return leaf.get_content_maintype() == "multipart" and isinstance(payload, str) and (
            f"=_dead-letter-{self._digest}-" in payload
        )

    def _new_boundary(self) -> str:
        self._count += 1
        return f"=_dead-letter-{self._digest}-r{self._count}"

    def _rebound(self, part: Message, start: int, delimiters: list[tuple[int, int, bool]], stop: int) -> bytes:
        """Give the multipart at ``start`` a new boundary in its header and its delimiter lines."""
        boundary = self._new_boundary()
        self.boundaries.add(boundary)
        body = _header_end(self.raw, start, stop)
        header = self.raw[start:body]
        newline = b"\r\n" if b"\r\n" in header else b"\n"
        if start == 0 and self.root_headers is None:
            self.root_headers = header
        content_type = "; ".join((
            part.get_content_type(), f'boundary="{boundary}"',
            *(_quoted_param(name, value) for name in ("protocol", "micalg") if (value := _param(part, name))),
        ))
        self._splices[start, body] = b"".join((
            *(field for name, field in _header_fields(header) if name != "content-type"),
            b"Content-Type: ", content_type.encode("ascii"), newline, newline,
        ))
        delimiter = b"--" + boundary.encode("ascii")
        for line_start, line_end, closing in delimiters:
            line = self.raw[line_start:line_end]
            self._splices[line_start, line_end] = (
                delimiter + (b"--" if closing else b"") + line[len(line.rstrip(b"\r\n")):]
            )
        return delimiter

    def _replace_boundaries(self, message: Message, spans: _Spans) -> bool:
        for part in _own_parts(message):
            boundary = _boundary(part)
            if not part.is_multipart() or boundary.isascii() or (span := spans.of(part)) is None:
                continue
            # Also those after an early close delimiter: the parts there are still to be found.
            self._rebound(part, span.start, _delimiters(self.raw, boundary, span.start, span.end), span.end)
            self.messages["the boundary of a multipart is not ASCII"] = None
        return bool(self._splices)

    def _epilogue(self, message: Message) -> tuple[list[tuple[int, int, bool]], int, list[tuple[int, int]]]:
        """The delimiter lines of the message, which of them closes it, and the span of each part after that."""
        boundary = _boundary(message)
        if _epilogue_spans is None or not boundary or not message.is_multipart() or (
            message.get_content_maintype() != "multipart"
        ):
            return [], 0, []
        raw = self.raw
        delimiters = _delimiters(raw, boundary, _header_end(raw, 0, len(raw)), len(raw))
        closing = next((index for index, line in enumerate(delimiters) if line[2]), None)
        if closing is None:
            return delimiters, 0, []
        after = delimiters[closing][1]
        return delimiters, closing, [
            # One that is cut short is the last one.
            (after + start, len(raw) if end is None else after + end)
            for start, end in _epilogue_spans(
                raw[after:].decode("ascii", "surrogateescape"), boundary.decode("ascii", "surrogateescape"),
            )
            if start is not None
        ]

    def _separate_clash(self, message: Message, spans: _Spans) -> bool:
        """Split multiparts whose own boundary ``B--`` closed the multipart ``B`` around them."""
        applied = False
        occupied: list[tuple[int, int]] = []
        outer_scopes: dict[int, tuple[Message, bytes, int, int]] = {}

        def try_split(part: Message, around: list[bytes], start: int, end: int, stop: int) -> bool:
            nonlocal applied
            if any(not (end <= lo or start >= hi) for lo, hi in occupied):
                return False
            before = dict(self._splices)
            if not self._split_clash(part, around, start, end, stop):
                return False
            new_keys = [k for k in self._splices if k not in before]
            lo = min((k[0] for k in new_keys), default=start)
            hi = max((k[1] for k in new_keys), default=end)
            if any(not (hi <= o_lo or lo >= o_hi) for o_lo, o_hi in occupied):
                self._splices = before
                return False
            occupied.append((lo, hi))
            applied = True
            return True

        clashes = _all_clashing(message, ())
        for part, around in clashes:
            span, outer_span = spans.of(part), spans.of(around[0][1])
            if span is None or outer_span is None:
                continue
            outer_scopes.setdefault(
                id(around[0][1]), (around[0][1], around[0][0], outer_span.start, outer_span.end),
            )
            try_split(part, [boundary for boundary, _multipart in around], span.start, span.end, outer_span.end)

        # Also batch disjoint clashing siblings hidden after an early closing delimiter
        # of ``message`` or any affected outer multipart (F4).
        root_boundary = _boundary(message)
        if message.is_multipart() and message.get_content_maintype() == "multipart" and root_boundary:
            outer_scopes.setdefault(id(message), (message, root_boundary, 0, len(self.raw)))
        for outer_part, outer_boundary, outer_start, outer_stop in outer_scopes.values():
            body_start = _header_end(self.raw, outer_start, outer_stop)
            delimiters = _delimiters(self.raw, outer_boundary, body_start, outer_stop)
            closing = next((index for index, line in enumerate(delimiters) if line[2]), None)
            if closing is None:
                continue
            scanned = 0
            for index in range(closing + 1, len(delimiters)):
                if delimiters[index][2]:
                    continue
                scanned += 1
                if scanned > _MAX_EPILOGUE_PARTS:
                    break
                seg_start = delimiters[index][1]
                seg_end = delimiters[index + 1][0] if index + 1 < len(delimiters) else outer_stop
                entity = self._parse(self.raw[seg_start:seg_end])
                epilogue_clashes = _all_clashing(entity, ((outer_boundary, outer_part),))
                if not epilogue_clashes:
                    continue
                entity_spans = _Spans(self.raw[seg_start:seg_end], entity)
                for part, around in epilogue_clashes:
                    span = entity_spans.of(part)
                    if span is None:
                        continue
                    stop = outer_stop if around[0][1] is outer_part else seg_end
                    try_split(
                        part,
                        [boundary for boundary, _multipart in around],
                        seg_start + span.start,
                        seg_start + span.end,
                        stop,
                    )
        return applied

    def _split_clash(self, part: Message, around: list[bytes], start: int, end: int, stop: int) -> bool:
        """Give the multipart from ``start`` to ``end`` its own boundary; see ``_clashing_delimiters``."""
        delimiters, unclosed_at = self._clashing_delimiters(around, start, stop)
        if not delimiters:
            return False
        delimiter = self._rebound(part, start, delimiters, end)
        if unclosed_at is not None:
            # The line break before the next delimiter belongs to this one, not to a part.
            at_line = self.raw[unclosed_at - 1] in b"\r\n"
            newline = b"\r\n" if b"\r\n" in self.raw[start:unclosed_at] else b"\n"
            self._splices[unclosed_at, unclosed_at] = (
                delimiter + b"--" + newline if at_line else newline + delimiter + b"--"
            )
        self.messages["the boundary of a multipart closes the one around it"] = None
        return True

    def _clashing_delimiters(
        self, around: list[bytes], start: int, stop: int,
    ) -> tuple[list[tuple[int, int, bool]], int | None]:
        """The delimiter lines of the multipart ``B--`` at ``start``, and where it ends if nothing closes it.

        ``around`` holds the boundaries of the multiparts around it, from ``B`` on, and
        ``stop`` is the end of that one. A line ``--B--`` opens a part of ``B--`` or
        closes ``B``. The first delimiter line that can only be of a multipart around
        ends ``B--`` in any case: what follows belongs to others and is not changed.
        """
        outer, *between = around
        limit = min((
            *(line[0] for line in _delimiters(self.raw, outer, start, stop) if not line[2]),
            *(line[0] for boundary in between for line in _delimiters(self.raw, boundary, start, stop)),
        ), default=stop)
        lines = _delimiters(self.raw, outer + b"--", start, limit)
        for index, line in enumerate(lines):
            if line[2]:
                return lines[:index + 1], None
        if lines:
            last = self.raw[lines[-1][1]:limit]
            described = any(
                name.startswith("content-") for name, _field in _header_fields(last[:_header_end(last, 0, len(last))])
            )
            if not last.strip() or (len(lines) > 1 and not described):
                # No part follows, so this line is the end of ``B``, with any text after it. If ``B``
                # goes on all the same, it is only the end of ``B--``, or the parts there were lost.
                start, end, _closes = lines.pop()
                return ([*lines, (start, end, True)], None) if lines and limit < stop else (lines, start)
        # Without a line after it the message is cut short there.
        return lines, limit if limit < len(self.raw) else None

    def _reopen(self, message: Message) -> None:
        """Move the parts after the closing boundary of the message back into it, or beside a complete layer."""
        delimiters, closing, spans = self._epilogue(message)
        if not spans:
            return
        raw = self.raw
        after = delimiters[closing][1]
        entities = [raw[start:end] for start, end in spans]
        newline = b"\r\n" if b"\r\n" in raw[:after] else b"\n"
        self.messages["parts after the closing boundary were read as parts of the message"] = None
        inside = len(entities)
        if message.get_content_type() in {"multipart/signed", "multipart/encrypted"}:
            inside = self._missing_parts(message, entities)
        if not inside:
            # The layer has all it can get, and these parts are outside of it.
            around = self._new_boundary()
            body = _header_end(raw, 0, len(raw))
            fields = _header_fields(raw[:body])
            if self.root_headers is None:
                self.root_headers = raw[:body]
            delimiter = b"--" + around.encode("ascii")
            self._splices[0, body] = b"".join((
                *(field for name, field in fields if not name.startswith("content-")),
                b'Content-Type: multipart/mixed; boundary="', around.encode("ascii"), b'"', newline, newline,
                delimiter, newline,
                *(field for name, field in fields if name.startswith("content-")), newline,
            ))
            inside = len(entities)
        else:
            delimiter = self._rebound(message, 0, delimiters[:closing], len(raw))
            after = delimiters[closing][0]
        line = delimiter + newline
        end = delimiter + b"--" + newline
        pieces = [piece for entity in entities for piece in (line, entity, newline)]
        # The others stay after the closing boundary. The next step puts them beside the layer.
        rest = [*pieces[inside * 3:], end] if inside < len(entities) else []
        # So do any after another closing boundary.
        following = [line for line in delimiters[closing + 1:] if line[0] >= spans[-1][1]]
        if following and following[0][2] and not all(closes for _start, _end, closes in following):
            at = following[0][1]
            for line_start, line_end, closes in following[1:]:
                rest += raw[at:line_start], end if closes else line
                at = line_end
            rest.append(raw[at:])
        self._splices[after, len(raw)] = b"".join((*pieces[:inside * 3], end, *rest))

    def _missing_parts(self, layer: Message, entities: list[bytes]) -> int:
        """How many of the ``entities`` after a signed or encrypted multipart are needed to complete it.

        None, when it holds all its parts itself. Otherwise all up to the last one it lacks.
        """
        signed = layer.get_content_type() == "multipart/signed"
        protocol = _param(layer, "protocol").lower()

        def roles(part: Message, index: int) -> set[str]:
            if signed:
                kind = part.get_content_type()
                is_signature = (
                    kind in _SIGNATURE_TYPES
                    or (index > 0 and _is_signature(part, _decoded(part) or b"", protocol))
                )
                return {"signature" if is_signature else "content"}
            if part.is_multipart():
                return set()
            data = _decoded(part) or b""
            kind = part.get_content_type()
            if kind in {_PGP_CONTROL_TYPE, protocol}:
                armored = _PGP_MESSAGE_LINE_RE.search(_role_text(part, data)) is not None
                return {"control", "ciphertext"} if armored else {"control"}
            if part.get_content_maintype() == "text" and _is_pgp_control(_role_text(part, data)):
                return {"control"}
            return {"ciphertext"} if _is_ciphertext(part, data) else set()

        missing = {"content", "signature"} if signed else {"control", "ciphertext"}
        for index, part in enumerate(_children(layer) if signed else _layer_parts(layer)[0]):
            missing -= roles(part, index)
        if not signed and protocol not in {"", _PGP_CONTROL_TYPE} and len(_children(layer)) > 1:
            missing = set()  # A scheme unknown here, with both of its parts.
        needed = 0
        for number, entity in enumerate(entities, 1):
            if not missing:
                break
            part = self._parse(entity)
            if signed and part.get_content_type() == "application/octet-stream":
                continue  # A file, whatever the layer declares.
            if missing & (found := roles(part, number)):
                missing -= found
                needed = number
        return needed


def _all_clashing(
    message: Message, around: tuple[tuple[bytes, Message], ...],
) -> list[tuple[Message, tuple[tuple[bytes, Message], ...]]]:
    """All multiparts not split because their boundary is ``B--`` in a multipart ``B``."""
    found: list[tuple[Message, tuple[tuple[bytes, Message], ...]]] = []
    stack = [(message, around)]
    while stack:
        part, around = stack.pop()
        if is_isolated_type(part.get_content_type()):
            continue
        boundary = _boundary(part)
        if not part.is_multipart():
            if part.get_content_maintype() == "multipart" and boundary.endswith(b"--"):
                outer = next(
                    (index for index in range(len(around) - 1, -1, -1) if around[index][0] + b"--" == boundary), None,
                )
                if outer is not None:
                    found.append((part, around[outer:]))
            continue
        if len(around) < 32:
            stack.extend((child, (*around, (boundary, part))) for child in reversed(_children(part)))
    return found


def _boundary(part: Message) -> bytes:
    try:
        return (part.get_boundary() or "").encode("utf-8", "surrogateescape")
    except (LookupError, ValueError):
        return b""


def _recognized(message: Message, raw: bytes) -> Counter[tuple[str, bytes]]:
    """The parts that are found in a message, by type and content, also those mail-parser finds in its epilogue.

    A multipart that is not split counts for nothing, and a signed or encrypted one as such.
    """
    roots = [message]
    epilogue = message.epilogue
    boundary = _boundary(message)
    if (
        _epilogue_spans is not None and EpilogueFeedParser is not None
        and isinstance(epilogue, str) and boundary and b"--" + boundary in raw
    ):
        nodes, characters = _MAX_EPILOGUE_PARTS, _MAX_EPILOGUE_CHARACTERS
        default = "message/rfc822" if message.get_content_type() == "multipart/digest" else "text/plain"
        for start, end in _epilogue_spans(epilogue, boundary.decode("ascii", "surrogateescape")):
            if start is None or end is None:
                continue
            reader = EpilogueFeedParser(Message, compat32, nodes, characters, default)
            try:
                reader.feed(epilogue[start:end])
                roots.append(reader.close())
            except (EpilogueLimitError, RecursionError):
                break
            nodes, characters = reader.remaining, reader.remaining_characters
    found: Counter[tuple[str, bytes]] = Counter()
    for root in roots:
        for node in _own_parts(root):
            kind = node.get_content_type()
            if node.is_multipart():
                if is_isolated_type(kind) or kind in _SPECIAL_TYPES:
                    found[kind, b""] += 1
            elif node.get_content_maintype() != "multipart":
                # The line break at the end can belong to a delimiter line or not.
                found[kind, hashlib.sha256((_decoded(node) or b"").rstrip(b"\r\n")).digest()] += 1
    return found


def _repaired(
    raw: bytes, message: Message, parse_lenient: Callable[[bytes], Message], stubs: _Stubs | None = None,
) -> _Repair | None:
    """``raw`` with the parts in it that ``message`` does not show, if that finds a part handled here.

    Mail without such parts is read by the other rules for malformed messages. So
    is what is left of a message from the first repair on that would lose a part.
    """
    boundary = _boundary(message).decode("utf-8", "surrogateescape")
    if not (boundary and isinstance(message.epilogue, str) and "--" + boundary in message.epilogue) and not any(
        node.get_content_maintype() == "multipart" and not node.is_multipart() and _boundary(node)
        for node in _own_parts(message)
    ):
        return None
    if _SPECIAL_SUBTYPE_RE.search(raw) is None:
        return None
    repair = _Repair(raw, parse_lenient, stubs.copy() if stubs is not None else None)
    accepted = None
    found = parse_lenient(raw)
    known = _recognized(found, raw)
    converged = False
    for _ in range(_MAX_REPAIRS):
        if not repair.step(found):
            converged = True
            break
        found = parse_lenient(repair.raw)
        now = _recognized(found, repair.raw)
        if known - now:
            break
        known = now
        if has_special_part(found):
            accepted = repair.copy()
    if not converged:
        # Guard against silently dropping trailing parts when clashing boundaries
        # still remain unresolved at _MAX_REPAIRS (F4).
        probe = repair.copy()
        if _all_clashing(found, ()) or probe._separate_clash(found, _Spans(repair.raw, found)):
            if not message.is_multipart():
                return None
            exhausted = _Repair(raw, parse_lenient, stubs.copy() if stubs is not None else None)
            exhausted.exhausted = True
            exhausted.messages["the boundary of a multipart closes the one around it"] = None
            return exhausted
    return accepted


class _Inspector:
    """Walks a message and rewrites its parts until no part is left to rewrite."""

    def __init__(
        self,
        raw: bytes,
        *,
        parse: Callable[[bytes], Message],
        declared_filename: Callable[[Message], str],
        max_depth: int,
        repair: _Repair | None = None,
        stubs: _Stubs | None = None,
    ) -> None:
        self._parse = parse
        self._declared_filename = declared_filename
        self._max_depth = max_depth
        self._repair = repair
        self._stubs = stubs
        # By boundary. Each boundary holds a digest of the message it is written
        # into, so no content of that message can contain it.
        self._layers: dict[str, _Layer] = {}
        # What is held by the multiparts kept whole, by the value of their mark, which is as safe.
        self._whole: dict[str, tuple[str, ...]] = {}
        self._reset(raw)

    def _reset(self, raw: bytes) -> None:
        self._raw = raw
        self._digest: str | None = None
        self._nodes: list[Message] = []
        self._index: dict[int, int] = {}
        self._ends: list[int] = []
        self._names: Counter[str] | None = None
        self._payloads: dict[int, bytes | None] = {}
        self._edits: list[_Edit] = []
        self._new_layers: dict[str, _Layer] = {}
        self._seen_layers: set[str] = set()
        self._security: list[SecurityPart] = []
        self._notices: list[OmissionNotice] = []
        self._defects: list[PartDefect] = []
        self._amp: AmpInfo | None = None
        # By walk position, like the fields of SecurityView.
        self._covers: list[tuple[int, int, frozenset[int] | None]] = []
        self._amp_marks: list[AmpMark] = []
        self._artifacts: set[int] = set()
        # Containers that count as content, because what they stand for is in none of their parts.
        self._represented: set[int] = set()
        self._protected: set[int] = set()
        self._undecodable: list[str] = []

    def run(self, message: Message) -> SecurityView | None:
        """The view of the message, or None when a rewritten part was not read back as written."""
        root_headers = self._repair.root_headers if self._repair is not None else None
        # A pass unwraps one more level. Naming parts can take one more, and the last one finds nothing.
        for _ in range(self._max_depth + 3):
            self._read(message)
            if self._seen_layers != self._layers.keys():
                return None
            if not self._edits:
                return self._view(root_headers)
            if root_headers is None and (
                not message.is_multipart() or (self._repair is not None and self._repair.exhausted)
            ) and (root := self._spans.of(message)):
                root_end = _header_end(self._raw, root.start, root.end) if message.is_multipart() else root.body
                root_headers = self._raw[:root_end]
            raw = _rewritten(
                self._raw, ((edit.span.start, edit.span.end, edit.entity()) for edit in self._edits), self._stubs,
            )
            self._layers |= self._new_layers
            self._reset(raw)
            message = self._parse(self._raw)
        return None

    def _read(self, message: Message) -> None:
        self._spans = _Spans(self._raw, message)
        self._nodes = list(message.walk())
        self._index = {id(node): index for index, node in enumerate(self._nodes)}
        self._ends = list(range(1, len(self._nodes) + 1))
        for index in range(len(self._nodes) - 1, -1, -1):
            if children := _children(self._nodes[index]):
                self._ends[index] = self._ends[self._index[id(children[-1])]]
        self._walk(message, depth=0)

    def _view(self, root_headers: bytes | None) -> SecurityView:
        """What the last reading found, which rewrote nothing."""
        contents = sorted(
            {index for index in content_positions(self._nodes[0]) if index not in self._artifacts} | self._represented
        )
        covers = []
        for start, end, covered in self._covers:
            first, last = bisect_left(contents, start), bisect_left(contents, end)
            covers.append(OutlineCover(first, last, tuple(
                index for index in range(first, last) if contents[index] not in covered
            ) if covered is not None else ()))
        return SecurityView(
            raw=self._raw,
            root_headers=root_headers,
            security_parts=self._security,
            amp_info=self._amp,
            omission_notices=self._notices,
            defects=[
                *(PartDefect(part_id="root", code="mime_defect", message=message, severity="warning")
                  for message in (self._repair.messages if self._repair is not None else ())),
                *self._defects,
            ],
            contents=contents,
            covers=covers,
            amp_marks=self._amp_marks,
            protected_cids=frozenset(
                cid for index in self._protected if (cid := content_id(self._nodes[index]))
            ),
            undecodable=self._undecodable,
        )

    # Rewriting.

    def _keep(
        self, part: Message, default_name: str, *, hide: bool = False, content_type: str | None = None,
        mark: str = "",
    ) -> AttachmentRef | None:
        """Make sure a leaf is listed as an attachment of its exact decoded bytes.

        With ``hide`` it is marked as an attachment whatever it declares, so its
        text is never read as body. ``content_type`` replaces an unusable one, and
        ``mark`` tells the next reading what the part was.
        Returns None when its bytes cannot be decoded: then nothing of it is kept.
        """
        self._protected.add(self._index[id(part)])
        ref, edit = self._as_attachment(part, default_name, hide=hide, content_type=content_type)
        if edit is not None:
            if mark:
                own = b"".join(field for name, field in _header_fields(edit.fields) if name != _WHOLE_FIELD.lower())
                edit = edit._replace(fields=own + f"{_WHOLE_FIELD}: {mark}".encode("ascii") + edit.newline)
            self._edits.append(edit)
        return ref

    def _as_attachment(
        self, part: Message, default_name: str, *, hide: bool = False, content_type: str | None = None,
    ) -> tuple[AttachmentRef | None, _Edit | None]:
        declared, renamed = self._name(part, default_name)
        data = self._data(part)
        name = _sanitize_attachment_filename(declared or default_name)
        ref = None
        if data is None:
            self._undecodable.append(name)
        else:
            ref = AttachmentRef(content_type or part.get_content_type(), name, hashlib.sha256(data).digest())
        encoded = _transfer_encoding(part) == "base64"
        mark = renamed or not declared or (hide and part.get_content_disposition() != "attachment")
        if encoded and not mark and content_type is None:
            return ref, None
        span = self._spans.of(part)
        if span is None:
            return ref, None
        body_pos = _header_end(self._raw, span.start, span.end) if part.is_multipart() else span.body
        header = self._raw[span.start:body_pos]
        newline = b"\r\n" if b"\r\n" in header else b"\n"
        dropped = {
            name for name, drop in (
                ("content-transfer-encoding", not encoded),
                ("content-disposition", mark),
                ("content-type", content_type is not None),
            ) if drop
        }
        lines = [field for name, field in _header_fields(header) if name not in dropped]
        if lines and not lines[-1].endswith((b"\r", b"\n")):
            lines[-1] += newline
        if content_type is not None:
            lines.append(b"Content-Type: " + content_type.encode("ascii") + newline)
        if mark:
            name = quote((declared or default_name).encode("utf-8", "replace"), safe="")
            # As a plain value too short names stay readable to every parser.
            value = f'filename="{name}"' if "%" not in name else f"filename*=utf-8''{name}"
            lines.append(f"Content-Disposition: attachment; {value}".encode("ascii") + newline)
        if encoded:
            body = self._raw[span.body:span.end]
        else:
            lines.append(b"Content-Transfer-Encoding: base64" + newline)
            body = base64.encodebytes(data or b"").replace(b"\n", newline)
        return ref, _Edit(span, b"".join(lines), newline, body)

    def _name(self, part: Message, default_name: str) -> tuple[str, bool]:
        """The filename to keep a part under, and whether it is not the one it declares.

        The notices and ``amp`` name the file, and never with an invisible
        character. A name that loses one must not become that of another part.
        """
        declared = self._declared_filename(part)
        name = _sanitize_attachment_filename(declared)
        cleaned = _sanitize_attachment_filename(clean_header_value("Content-Disposition", name))
        if cleaned == name:
            return declared, False
        if self._names is None:
            self._names = Counter(
                _sanitize_attachment_filename(self._declared_filename(node)).casefold()
                for node in _own_parts(self._nodes[0])
            )
        wanted = PurePosixPath(cleaned or default_name)
        cleaned = wanted.name
        while (number := self._names[cleaned.casefold()]):
            self._names[cleaned.casefold()] += 1
            cleaned = f"{wanted.stem}-{number + 1}{wanted.suffix}"
        self._names[cleaned.casefold()] += 1
        return cleaned, True

    def _raw_digest(self) -> str:
        if self._digest is None:
            self._digest = hashlib.sha256(self._raw).hexdigest()[:40]
        return self._digest

    def _unwrapped(self, part: Message, content: bytes, default_name: str) -> tuple[_Edit, str] | None:
        """``part`` as a multipart of ``content`` and the original part, and its boundary."""
        span = self._spans.of(part)
        if span is None or any(
            _delimiters(content, boundary, 0, len(content)) for boundary in span.boundaries
        ):
            return None
        _ref, kept = self._as_attachment(part, default_name)
        if kept is None:
            header, body = self._raw[span.start:span.body], self._raw[span.body:span.end]
        else:
            header, body = kept.fields, kept.body
        newline = b"\r\n" if b"\r\n" in header else b"\n"
        boundary = f"=_dead-letter-{self._raw_digest()}-{len(self._new_layers)}"
        delimiter = b"--" + boundary.encode("ascii")
        fields = _header_fields(header)
        own = b"".join(field for name, field in fields if not name.startswith("content-"))
        described = b"".join(field for name, field in fields if name.startswith("content-"))
        return _Edit(
            span,
            own + b'Content-Type: multipart/mixed; boundary="' + boundary.encode("ascii") + b'"' + newline,
            newline,
            newline.join((delimiter, content, delimiter + newline + described, body, delimiter + b"--", b"")),
        ), boundary

    # Finding.

    def _data(self, part: Message) -> bytes | None:
        """``_decoded(part)``, decoded once per pass: ciphertext can be most of the message."""
        if id(part) not in self._payloads:
            if (
                part.get_content_maintype() == "multipart"
                and (
                    not part.is_multipart()
                    or (self._repair is not None and self._repair.exhausted and part is self._nodes[0])
                )
                and _transfer_encoding(part) not in {"base64", "quoted-printable"}
                and (span := self._spans.of(part)) is not None
            ):
                # Use the corrected wire span so a nested unsplit multipart does
                # not carry the line break belonging to its enclosing delimiter.
                body_pos = _header_end(self._raw, span.start, span.end) if part.is_multipart() else span.body
                data: bytes | None = self._raw[body_pos:span.end]
            else:
                data = _decoded(part)
            if self._stubs is not None and data is not None and (data == b"\0" or data.startswith(_STUB_PREFIX)):
                raise _Stubbed
            self._payloads[id(part)] = data
        return self._payloads[id(part)]

    def _defect(self, message: str) -> None:
        self._defects.append(PartDefect(part_id="root", code="mime_defect", message=message, severity="warning"))

    def _add(self, found: SecurityPart, covered: Sequence[Message], *, among: Message | None = None) -> None:
        """Record a layer over ``covered``: one entity, or leaves that are not all there is ``among`` a part."""
        indexes = [self._index[id(part)] for part in covered]
        self._security.append(found)
        if among is not None:
            start = self._index[id(among)]
            self._covers.append((start, self._ends[start], frozenset(indexes)))
        elif indexes:
            self._covers.append((indexes[0], self._ends[indexes[0]], None))
        else:
            self._covers.append((0, 0, None))

    def _malformed(self, part: Message) -> bool:
        """Whether a multipart had to be repaired."""
        return self._repair is not None and (part.get_boundary() or "") in self._repair.boundaries

    def _walk(self, part: Message, *, depth: int, alternative: Message | None = None) -> None:
        """Read one entity. ``alternative`` is the ``multipart/alternative`` around it, if any."""
        kind = part.get_content_type()
        if is_isolated_type(kind):
            return  # An attached message is read, and reports its own parts, on its own.
        children = _children(part)
        if held := self._held(part):
            self._kept_whole(part, held, alternative)
        elif kind == "multipart/encrypted":
            self._encrypted(part, children, depth, alternative)
        elif kind == "multipart/signed":
            self._signed(part, children, depth, alternative)
        elif children:
            boundary = part.get_boundary() or ""
            if (layer := self._layers.get(boundary)) is not None:
                self._seen_layers.add(boundary)
                self._defects.extend(layer.defects)
                self._add(SecurityPart("smime", "signed", "message", wrapper="opaque_cms"), children[:1])
                # The second child is the original package.
                self._artifacts.add(self._index[id(children[1])])
                self._protected.add(self._index[id(children[1])])
                self._walk(children[0], depth=layer.depth, alternative=alternative)
                return
            if kind == "multipart/alternative" and (
                # One that is itself a branch of another is part of the same choice.
                alternative is None or self._spans.parent(part) is not alternative
            ):
                alternative = part
            self._walk_children(children, depth=depth, alternative=alternative)
        elif kind in _PKCS7_MIME_TYPES:
            self._pkcs7(part, depth)
        elif kind == _PGP_CONTROL_TYPE:
            self._stray_openpgp(part, None)
        elif kind == AMP_TYPE:
            self._add_amp(part, self._keep(part, "amp-message.amp.html", hide=True), alternative)

    def _add_amp(self, part: Message, ref: AttachmentRef | None, alternative: Message | None) -> None:
        if self._amp is None:
            self._amp = AmpInfo("none", ref)
        start = self._index[id(alternative)] if alternative is not None else 0
        self._amp_marks.append(AmpMark(start, self._ends[start], start == 0, len(self._notices)))
        self._notices.append(OmissionNotice("amp_only", ref))

    def _held(self, part: Message) -> tuple[str, ...]:
        """What a multipart that could not be split holds that is never body text, if anything."""
        if self._whole and (held := self._whole.get(str(part.get(_WHOLE_FIELD) or "").strip())):
            return held
        if (
            self._repair is not None
            and self._repair.exhausted
            and self._nodes
            and part is self._nodes[0]
            and part.get_content_maintype() == "multipart"
        ):
            return _held_types_in_bytes(part, self._data(part) or b"")
        openpgp = part.get_content_type() == "multipart/encrypted" and (
            _param(part, "protocol").lower() in {"", _PGP_CONTROL_TYPE}
        )
        return () if openpgp else _held_types(part)  # That one is ciphertext as a whole.

    def _kept_whole(self, part: Message, held: tuple[str, ...], alternative: Message | None) -> None:
        """Keep a multipart that cannot be split as one attachment: as body its source would be shown."""
        if part.get_content_maintype() == "multipart":
            mark = f"{self._raw_digest()}-{len(self._edits)}"
            self._whole[mark] = held
            ref = self._keep(
                part, "unreadable-part.txt", hide=True, content_type="application/octet-stream", mark=mark,
            )
        else:
            ref = self._keep(part, "unreadable-part.txt", hide=True)
        self._defect("a multipart that could not be split was kept whole as an attachment")
        for kind in held:
            if kind == "amp":
                self._add_amp(part, ref, alternative)
            elif kind == "smime":
                self._add(SecurityPart(
                    "smime", "indeterminate", "message", readable=False, malformed=True,
                ), [part])
                self._notices.append(OmissionNotice("smime_unreadable", ref))
            elif kind == "openpgp_control":
                self._add_encrypted(None, [part], openpgp=True, malformed=True)
            elif kind == "unknown_encrypted":
                self._add_encrypted(ref, [part], openpgp=False, malformed=True)
            elif kind == "signature":
                self._add(SecurityPart("unknown", "signed", "message", malformed=True), [part])
            else:
                self._add_encrypted(ref, [part], openpgp=True, malformed=True)

    def _walk_children(
        self, children: Sequence[Message], *, depth: int, alternative: Message | None,
    ) -> None:
        taken: set[int] = set()
        for index, child in enumerate(children):
            if id(child) in taken:
                continue
            if child.get_content_type() == _PGP_CONTROL_TYPE and not child.is_multipart():
                # Some gateways turn multipart/encrypted into multipart/mixed.
                ciphertext = children[index + 1] if index + 1 < len(children) else None
                if ciphertext is not None and (
                    ciphertext.get_content_type() in _SPECIAL_TYPES
                    or self._held(ciphertext)
                    or not _is_ciphertext(ciphertext, self._data(ciphertext) or b"")
                ):
                    ciphertext = None
                taken.add(id(ciphertext))
                self._stray_openpgp(child, ciphertext)
                continue
            self._walk(child, depth=depth, alternative=alternative)

    def _signed(
        self, part: Message, children: list[Message], depth: int, alternative: Message | None,
    ) -> None:
        protocol = _param(part, "protocol").lower()
        declared = _SIGNATURE_TYPES.get(protocol)
        # A scheme unknown here. Its signature is of the type it declares, unless that is one to read.
        unknown = protocol if declared is None and _is_signature_type(protocol) else ""
        signatures: list[Message] = []
        mislabelled = False
        for index, child in enumerate(children):
            if child.is_multipart():
                continue
            kind = child.get_content_type()
            if kind in _SIGNATURE_TYPES or (index and kind == unknown):
                signatures.append(child)
            elif (
                index
                and child.get_content_maintype() == "text"
                and kind not in _SPECIAL_TYPES
                and _is_signature(child, self._data(child) or b"")
            ):
                signatures.append(child)
                mislabelled = True
        found: tuple[Literal["smime", "openpgp"], str] | None = None
        if signatures and (kind := signatures[-1].get_content_type()) != unknown:
            found = _SIGNATURE_TYPES.get(kind, ("openpgp", "signature.asc"))
        effective = found or declared
        # RFC 1847 requires the protocol parameter.
        well_formed = (
            len(children) == 2 and signatures == [children[1]] and not mislabelled and declared == found
        )
        malformed = not well_formed or self._malformed(part)
        content = children[:1] if well_formed else [child for child in children if child not in signatures]
        # Without exactly one signed part, only the first one can be it.
        self._add(SecurityPart(
            effective[0] if effective is not None else "unknown",
            "signed",
            "message",
            micalg=_param(part, "micalg") or None,
            malformed=malformed,
        ), content[:1])
        if malformed:
            self._defect("multipart/signed does not hold exactly one signed part and its declared signature")
        for signature in signatures:
            kind = signature.get_content_type()
            _scheme, name = _SIGNATURE_TYPES.get(
                kind, ("unknown", "signature.bin") if kind == unknown else ("openpgp", "signature.asc"),
            )
            # Only these need the mark; most signatures are kept exactly as they came.
            self._keep(signature, name, hide=kind == unknown or signature.get_content_maintype() == "text")
        self._artifacts.update(self._index[id(signature)] for signature in signatures)
        self._walk_children(content, depth=depth, alternative=alternative)

    def _encrypted(
        self, part: Message, children: list[Message], depth: int, alternative: Message | None,
    ) -> None:
        protocol = _param(part, "protocol").lower()
        if not children:
            # Without a boundary the parser keeps the whole content as one text. It is
            # kept under a type that the next pass recognizes and every reader can list.
            openpgp = protocol in {"", _PGP_CONTROL_TYPE}
            if openpgp:
                ref = self._keep(part, "encrypted.asc", hide=True, content_type=_PGP_CONTROL_TYPE)
                self._represented.add(self._index[id(part)])
                self._add_encrypted(ref, [part], openpgp=True, malformed=True)
            else:
                self._kept_whole(part, ("unknown_encrypted",), alternative)
            return
        leaves, nested = _layer_parts(part, lambda node: bool(self._held(node)) or (
            node.is_multipart() and (node.get_boundary() or "") in self._layers
        ))
        controls = [leaf for leaf in leaves if leaf.get_content_type() == _PGP_CONTROL_TYPE]
        openpgp = protocol in {"", _PGP_CONTROL_TYPE} or bool(controls)
        well_formed = (
            protocol == _PGP_CONTROL_TYPE
            and len(children) == 2 and leaves == children and controls == children[:1]
            and _PGP_VERSION_RE.search(_role_text(children[0], self._data(children[0]) or b"")) is not None
            and children[1].get_content_type() == "application/octet-stream"
            and not self._malformed(part)
        )
        ciphertext: list[tuple[Message, AttachmentRef | None]] = []
        for leaf in leaves:
            data = self._data(leaf) or b""
            control = leaf.get_content_type() == _PGP_CONTROL_TYPE
            if _PGP_MESSAGE_LINE_RE.search(_role_text(leaf, data)) if control else _is_ciphertext(leaf, data):
                ciphertext.append((leaf, self._keep(leaf, "encrypted.asc", hide=True)))
            elif control or (leaf.get_content_maintype() == "text" and _is_pgp_control(_role_text(leaf, data))):
                self._keep(leaf, "pgp-version.txt", hide=True)
                self._artifacts.add(self._index[id(leaf)])
            # Anything else, such as the footer of a mailing list, is in the clear.
        covered = [leaf for leaf, _ref in ciphertext]
        if not covered:
            # What was encrypted is missing. The layer itself stands for it, also beside other parts.
            covered = [part]
            self._represented.add(self._index[id(part)])
        self._add_encrypted(
            next((ref for _leaf, ref in ciphertext if ref is not None), None), covered,
            among=part, openpgp=openpgp, malformed=not well_formed,
        )
        # These are inside of this layer, or beside its ciphertext, and have their own rules.
        self._walk_children(nested, depth=depth, alternative=alternative)

    def _stray_openpgp(self, control: Message, ciphertext: Message | None) -> None:
        """An OpenPGP control part outside ``multipart/encrypted``, and the ciphertext after it."""
        armored = _PGP_MESSAGE_LINE_RE.search(_role_text(control, self._data(control) or b"")) is not None
        ref = self._keep(control, "encrypted.asc" if armored else "pgp-version.txt", hide=True)
        if ciphertext is not None:
            self._artifacts.add(self._index[id(control)])
            ref = self._keep(ciphertext, "encrypted.asc", hide=True)
        elif not armored:
            # The control part says that something was encrypted, and holds none of it.
            ref = None
        self._add_encrypted(ref, [ciphertext or control], openpgp=True, malformed=True)

    def _add_encrypted(
        self, ref: AttachmentRef | None, covered: Sequence[Message], *,
        among: Message | None = None, openpgp: bool, malformed: bool,
    ) -> None:
        self._add(SecurityPart(
            "openpgp" if openpgp else "unknown", "encrypted", "message", readable=False, malformed=malformed,
        ), covered, among=among)
        self._notices.append(OmissionNotice("openpgp_encrypted" if openpgp else "unknown_encrypted", ref))
        if malformed:
            self._defect("encrypted content does not hold exactly an OpenPGP control part and one encrypted part")

    def _pkcs7(self, part: Message, depth: int) -> None:
        declared = _param(part, "smime-type").lower()
        cms = inspect_cms(self._data(part) or b"")
        contradicted = (
            cms.kind is not None and declared in _KNOWN_SMIME_TYPES
            and declared not in _SMIME_TYPES.get(cms.kind, frozenset())
        ) or (cms.content is not None and declared == "certs-only")
        defects: tuple[PartDefect, ...] = ()
        if contradicted:
            known = len(self._defects)
            self._defect(f"the smime-type parameter contradicts the CMS content type ({cms.kind})")
            defects = (self._defects[known],)
        if cms.content is not None and depth < self._max_depth and _is_mime_entity(cms.content):
            unwrapped = self._unwrapped(part, cms.content, "smime.p7m")
            if unwrapped is not None:
                edit, boundary = unwrapped
                self._edits.append(edit)
                self._new_layers[boundary] = _Layer(defects, depth + 1)
                return
        ref = self._keep(part, "smime.p7m")
        kind = _pkcs7_kind(cms, declared)
        self._add(SecurityPart(
            "smime", kind, "message", wrapper="opaque_cms" if kind == "signed" else None,
            readable=kind == "certs_only",
        ), [part])
        if kind != "certs_only":
            self._notices.append(OmissionNotice(_PKCS7_NOTICES.get(kind, "smime_unreadable"), ref))


_PKCS7_NOTICES: dict[str, Literal["smime_encrypted", "smime_compressed"]] = {
    "encrypted": "smime_encrypted", "compressed": "smime_compressed",
}


def _pkcs7_kind(
    cms: CmsInspection, declared: str,
) -> Literal["signed", "encrypted", "certs_only", "compressed", "indeterminate"]:
    """The kind of a package: its own content type, and what it declares only without one."""
    if cms.kind is None:
        if declared in {"enveloped-data", "authenveloped-data"}:
            return "encrypted"
        if declared in {"signed-data", "signed-receipt"}:
            return "signed"
        return "compressed" if declared == "compressed-data" else "indeterminate"
    if cms.kind in {"enveloped", "auth_enveloped", "encrypted"}:
        return "encrypted"
    if cms.kind == "signed" or cms.kind == "certs_only" or cms.kind == "compressed":
        return cms.kind
    return "indeterminate"
