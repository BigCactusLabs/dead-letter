"""S/MIME, OpenPGP/MIME and AMP parts of a message (RFC 8551, RFC 3156, AMP for Email).

The body and attachment readers know nothing of these parts. A message that
holds one is rewritten in memory first, in the two ways they already handle:

* A part the reader must not see as body (a signature, ciphertext, an OpenPGP
  control part, AMP) becomes a named base64 attachment of the same decoded bytes.
* An opaque S/MIME ``signed-data`` part becomes a ``multipart/mixed`` of the
  MIME entity it encapsulates and the original part.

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
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Literal, NamedTuple
from urllib.parse import quote

from dead_letter.core._asn1_cms import CmsInspection, inspect_cms
from dead_letter.core.attachments import (
    _sanitize_attachment_filename,
    decode_mime_base64,
    is_isolated_type,
)
from dead_letter.core.types import AmpInfo, AttachmentRef, OmissionNotice, PartDefect, SecurityPart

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
_PGP_VERSION_RE = re.compile(rb"^[ \t]*version[ \t]*:[ \t]*1[ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
PGP_MESSAGE_MARK = b"-----BEGIN PGP MESSAGE"
_INLINE_PGP_RE = re.compile(
    r"-----BEGIN PGP MESSAGE(?:, PART [0-9]+(?:/[0-9]+)?)?-----[ \t]*(?:\r\n|\r|\n)"
    r"(?:(?!-----)[^\r\n]*(?:\r\n|\r|\n))*"
    r"-----END PGP MESSAGE(?:, PART [0-9]+(?:/[0-9]+)?)?-----"
)
_PGP_SIGNATURE_RE = re.compile(
    rb"\s*-----BEGIN PGP SIGNATURE-----.*-----END PGP SIGNATURE-----\s*", re.DOTALL,
)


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
    return _INLINE_PGP_RE.fullmatch(text.strip("\ufeff \t\r\n")) is not None


@dataclass(slots=True)
class SecurityView:
    """A message as the body and attachment readers get it, and what was found in it.

    ``raw`` is the input object itself unless a part was rewritten. When the
    root entity was, ``root_headers`` holds the header block as sent.
    """

    raw: bytes
    root_headers: bytes | None = None
    security_parts: list[SecurityPart] = field(default_factory=list)
    amp_info: AmpInfo | None = None
    omission_notices: list[OmissionNotice] = field(default_factory=list)
    defects: list[PartDefect] = field(default_factory=list)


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


def _children(part: Message) -> list[Message]:
    payload = part.get_payload() if part.is_multipart() else None
    return [child for child in payload if isinstance(child, Message)] if isinstance(payload, list) else []


def _has_special_part(part: Message) -> bool:
    """Whether the message itself, not one attached to it, holds a part handled here."""
    stack = [part]
    while stack:
        node = stack.pop()
        kind = node.get_content_type()
        if kind in _SPECIAL_TYPES:
            return True
        if not is_isolated_type(kind):
            stack.extend(_children(node))
    return False


def inspect_security(
    raw: bytes,
    message: Message,
    *,
    parse: Callable[[bytes], Message],
    declared_filename: Callable[[Message], str],
    visible_body_kind: Callable[[Message], Literal["html", "plain"] | None],
    stubbed: bool = False,
    max_depth: int,
) -> SecurityView | None:
    """Find the security and AMP parts of ``raw``, or return None when it holds none.

    ``message`` is the result of ``parse`` for ``raw``, or with ``stubbed`` for
    a copy whose large attachments were replaced. ``declared_filename`` reads
    the filename of a part, and ``visible_body_kind`` tells whether it is a body
    part with anything to show. At most ``max_depth`` opaque signatures are
    unwrapped inside one another.
    """
    if not _has_special_part(message):
        return None
    if stubbed:
        message = parse(raw)
    for unwrap in (True, False):
        inspector = _Inspector(
            raw,
            parse=parse,
            declared_filename=declared_filename,
            visible_body_kind=visible_body_kind,
            max_depth=max_depth if unwrap else 0,
        )
        view = inspector.run(message)
        if view is not None:
            return view
    return SecurityView(raw)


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


def _decoded(part: Message) -> bytes:
    """The bytes the attachment readers keep for a leaf; empty when it cannot be decoded."""
    if _transfer_encoding(part) == "base64":
        payload = part.get_payload()
        try:
            return decode_mime_base64(payload) if isinstance(payload, str) else b""
        except binascii.Error:
            return b""
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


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
    fields: list[tuple[str, bytes]] = []
    for match in _LINE_RE.finditer(block):
        line = match.group()
        if not line.strip(b"\r\n"):
            break
        if line[:1] in b" \t" and fields:
            fields[-1] = (fields[-1][0], fields[-1][1] + line)
            continue
        name = _FIELD_NAME_RE.match(line)
        fields.append((name.group(1).decode("ascii").lower() if name is not None else "", line))
    return fields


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


class _Inspector:
    """Walks a message and rewrites its parts until no part is left to rewrite."""

    def __init__(
        self,
        raw: bytes,
        *,
        parse: Callable[[bytes], Message],
        declared_filename: Callable[[Message], str],
        visible_body_kind: Callable[[Message], Literal["html", "plain"] | None],
        max_depth: int,
    ) -> None:
        self._parse = parse
        self._declared_filename = declared_filename
        self._visible_body_kind = visible_body_kind
        self._max_depth = max_depth
        # By boundary. Each boundary holds a digest of the message it is written
        # into, so no content of that message can contain it.
        self._layers: dict[str, _Layer] = {}
        self._reset(raw)

    def _reset(self, raw: bytes) -> None:
        self._raw = raw
        self._digest: str | None = None
        self._root: Message | None = None
        self._parents: dict[int, Message] = {}
        self._spans: dict[int, _Span | None] = {}
        self._static_kinds: dict[int, Literal["html", "plain", "none"]] = {}
        self._payloads: dict[int, bytes] = {}
        self._edits: list[_Edit] = []
        self._new_layers: dict[str, _Layer] = {}
        self._seen_layers: set[str] = set()
        self._security: list[SecurityPart] = []
        self._notices: list[OmissionNotice] = []
        self._defects: list[PartDefect] = []
        self._amp: AmpInfo | None = None

    def run(self, message: Message) -> SecurityView | None:
        """The view of the message, or None when a rewritten part was not read back as written."""
        root_headers: bytes | None = None
        # A pass unwraps one more level. Naming parts can take one more, and the last one finds nothing.
        for _ in range(self._max_depth + 3):
            self._root = message
            self._walk(message, whole=True, depth=0)
            if self._seen_layers != self._layers.keys():
                return None
            if not self._edits:
                return SecurityView(
                    raw=self._raw,
                    root_headers=root_headers,
                    security_parts=self._security,
                    amp_info=self._amp,
                    omission_notices=self._notices,
                    defects=self._defects,
                )
            if root_headers is None and (root := self._spans.get(id(message))) and not message.is_multipart():
                root_headers = self._raw[:root.body]
            chunks: list[bytes] = []
            end = 0
            for edit in sorted(self._edits, key=lambda edit: edit.span.start):
                chunks += self._raw[end:edit.span.start], edit.entity()
                end = edit.span.end
            chunks.append(self._raw[end:])
            self._layers |= self._new_layers
            self._reset(b"".join(chunks))
            message = self._parse(self._raw)
        return None

    # Spans of parts in the raw message.

    def _span(self, part: Message) -> _Span | None:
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
        span = self._span(parent)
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
        # Each multipart that ends without its close delimiter also loses a line break.
        for _ in range(len(boundaries) + 1):
            if len(wire) <= end - start and self._raw.endswith(wire, start, end):
                return _Span(start, end - len(wire), end, boundaries)
            end = _before_line_break(self._raw, start, end)
        return None

    # Rewriting.

    def _keep(
        self, part: Message, default_name: str, *, hide: bool = False, content_type: str | None = None,
    ) -> AttachmentRef:
        """Make sure a leaf is listed as an attachment of its exact decoded bytes.

        With ``hide`` it is marked as an attachment whatever it declares, so its
        text is never read as body. ``content_type`` replaces an unusable one.
        """
        ref, edit = self._as_attachment(part, default_name, hide=hide, content_type=content_type)
        if edit is not None:
            self._edits.append(edit)
        return ref

    def _as_attachment(
        self, part: Message, default_name: str, *, hide: bool = False, content_type: str | None = None,
    ) -> tuple[AttachmentRef, _Edit | None]:
        declared = self._declared_filename(part)
        data = self._data(part)
        ref = AttachmentRef(
            content_type or part.get_content_type(),
            _sanitize_attachment_filename(declared or default_name),
            hashlib.sha256(data).digest(),
        )
        encoded = _transfer_encoding(part) == "base64"
        mark = not declared or (hide and part.get_content_disposition() != "attachment")
        if encoded and not mark and content_type is None:
            return ref, None
        span = self._span(part)
        if span is None:
            return ref, None
        header = self._raw[span.start:span.body]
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
            body = base64.encodebytes(data).replace(b"\n", newline)
        return ref, _Edit(span, b"".join(lines), newline, body)

    def _unwrapped(self, part: Message, content: bytes, default_name: str) -> tuple[_Edit, str] | None:
        """``part`` as a multipart of ``content`` and the original part, and its boundary."""
        span = self._span(part)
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
        if self._digest is None:
            self._digest = hashlib.sha256(self._raw).hexdigest()[:40]
        boundary = f"=_dead-letter-{self._digest}-{len(self._new_layers)}"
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

    def _data(self, part: Message) -> bytes:
        """``_decoded(part)``, decoded once per pass: ciphertext can be most of the message."""
        if id(part) not in self._payloads:
            self._payloads[id(part)] = _decoded(part)
        return self._payloads[id(part)]

    def _defect(self, message: str) -> None:
        self._defects.append(PartDefect(part_id="root", code="mime_defect", message=message, severity="warning"))

    def _is_blank(self, part: Message) -> bool:
        """Whether a part is body text with nothing to show, such as a mail gateway adds."""
        return (
            part.get_content_type() in {"text/plain", "text/html"}
            and not part.is_multipart()
            and part.get_content_disposition() != "attachment"
            and not self._declared_filename(part)
            and self._visible_body_kind(part) is None
        )

    def _walk(self, part: Message, *, whole: bool, depth: int, alternative: Message | None = None) -> None:
        """Read one entity. ``whole`` is true while it is all the content of the message."""
        kind = part.get_content_type()
        if is_isolated_type(kind):
            return  # An attached message is read, and reports its own parts, on its own.
        scope: Literal["message", "part"] = "message" if whole else "part"
        children = _children(part)
        for child in children:
            self._parents[id(child)] = part
        if kind == "multipart/encrypted":
            self._encrypted(part, children, scope, depth)
        elif kind == "multipart/signed":
            self._signed(part, children, whole=whole, depth=depth, alternative=alternative)
        elif children:
            boundary = part.get_boundary() or ""
            if (layer := self._layers.get(boundary)) is not None:
                self._seen_layers.add(boundary)
                self._defects.extend(layer.defects)
                self._security.append(SecurityPart("smime", "signed", scope, wrapper="opaque_cms"))
                # The second child is the original package.
                self._walk(children[0], whole=whole, depth=layer.depth, alternative=alternative)
                return
            if kind == "multipart/alternative":
                alternative = part
            self._walk_children(children, whole=whole, depth=depth, alternative=alternative)
        elif kind in _PKCS7_MIME_TYPES:
            self._pkcs7(part, scope, depth)
        elif kind == _PGP_CONTROL_TYPE:
            self._stray_openpgp(part, None, scope)
        elif kind == AMP_TYPE:
            ref = self._keep(part, "amp-message.amp.html", hide=True)
            fallback = self._static_kind(alternative if alternative is not None else self._root)
            if self._amp is None:
                self._amp = AmpInfo(fallback, ref)
            if fallback == "none":
                self._notices.append(OmissionNotice("amp_only", ref))

    def _walk_children(
        self, children: Sequence[Message], *, whole: bool, depth: int, alternative: Message | None,
    ) -> None:
        content = [child for child in children if not self._is_blank(child)] if whole else []
        taken: set[int] = set()
        for index, child in enumerate(children):
            if id(child) in taken:
                continue
            if child.get_content_type() == _PGP_CONTROL_TYPE and not child.is_multipart():
                # Some gateways turn multipart/encrypted into multipart/mixed.
                ciphertext = children[index + 1] if index + 1 < len(children) else None
                if ciphertext is not None and not self._is_ciphertext(ciphertext):
                    ciphertext = None
                pair = {id(child), id(ciphertext)}
                taken |= pair
                sole = whole and all(id(other) in pair for other in content)
                self._stray_openpgp(child, ciphertext, "message" if sole else "part")
                continue
            self._walk(child, whole=whole and content == [child], depth=depth, alternative=alternative)

    def _static_kind(self, root: Message | None) -> Literal["html", "plain", "none"]:
        """The kind of static body, below ``root``, that is shown instead of an AMP part."""
        if root is None:
            return "none"
        if (known := self._static_kinds.get(id(root))) is not None:
            return known
        found: set[str] = set()
        stack = [root]
        while stack:
            node = stack.pop()
            if is_isolated_type(node.get_content_type()):
                continue
            stack.extend(_children(node))
            if not node.is_multipart() and (kind := self._visible_body_kind(node)) is not None:
                found.add(kind)
        result: Literal["html", "plain", "none"] = (
            "html" if "html" in found else "plain" if "plain" in found else "none"
        )
        self._static_kinds[id(root)] = result
        return result

    def _signed(
        self, part: Message, children: list[Message], *, whole: bool, depth: int, alternative: Message | None,
    ) -> None:
        signatures: list[Message] = []
        mislabelled = False
        for index, child in enumerate(children):
            if child.is_multipart():
                continue
            if child.get_content_type() in _SIGNATURE_TYPES:
                signatures.append(child)
            elif index and child.get_content_maintype() == "text" and _PGP_SIGNATURE_RE.fullmatch(self._data(child)):
                signatures.append(child)
                mislabelled = True
        protocol = _param(part, "protocol").lower()
        declared = _SIGNATURE_TYPES.get(protocol)
        found: tuple[Literal["smime", "openpgp"], str] | None = None
        if signatures:
            found = _SIGNATURE_TYPES.get(signatures[-1].get_content_type(), ("openpgp", "signature.asc"))
        effective = found or declared
        well_formed = len(children) == 2 and (
            (
                signatures == [children[1]] and not mislabelled
                and (not protocol or declared == found)
            )
            # A scheme unknown here, whose signature is of the type it declares.
            or (not signatures and declared is None and children[1].get_content_type() == protocol != "")
        )
        self._security.append(SecurityPart(
            effective[0] if effective is not None else "unknown",
            "signed",
            "message" if whole else "part",
            micalg=_param(part, "micalg") or None,
            malformed=not well_formed,
        ))
        if not well_formed:
            self._defect("multipart/signed does not hold exactly one signed part and its declared signature")
        for signature in signatures:
            _scheme, name = _SIGNATURE_TYPES.get(signature.get_content_type(), ("openpgp", "signature.asc"))
            # Only text needs the mark; most signatures are kept exactly as they came.
            self._keep(signature, name, hide=signature.get_content_maintype() == "text")
        content = [child for child in children if child not in signatures]
        if well_formed:
            content = children[:1]
            self._walk(content[0], whole=whole, depth=depth, alternative=alternative)
        else:
            self._walk_children(content, whole=whole, depth=depth, alternative=alternative)

    def _is_ciphertext(self, part: Message) -> bool:
        return not part.is_multipart() and not is_isolated_type(part.get_content_type()) and (
            part.get_content_type() == "application/octet-stream" or PGP_MESSAGE_MARK in self._data(part)
        )

    def _encrypted(
        self, part: Message, children: list[Message], scope: Literal["message", "part"], depth: int,
    ) -> None:
        protocol = _param(part, "protocol").lower()
        if not children:
            # Without a boundary the parser keeps the whole content as one text. It is
            # kept under a type that the next pass recognizes and every reader can list.
            openpgp = protocol in {"", _PGP_CONTROL_TYPE}
            ref = self._keep(part, "encrypted.asc", hide=True, content_type=_PGP_CONTROL_TYPE) if openpgp else None
            self._add_encrypted(ref, scope, openpgp=openpgp, malformed=True)
            return
        leaves: list[Message] = []
        stack = children[::-1]
        while stack:
            node = stack.pop()
            nested = _children(node)
            for child in nested:
                self._parents[id(child)] = node
            if nested and not is_isolated_type(node.get_content_type()):
                stack.extend(reversed(nested))
            elif not node.is_multipart() and not is_isolated_type(node.get_content_type()):
                leaves.append(node)
        controls = [leaf for leaf in leaves if leaf.get_content_type() == _PGP_CONTROL_TYPE]
        openpgp = protocol in {"", _PGP_CONTROL_TYPE} or bool(controls)
        well_formed = (
            protocol in {"", _PGP_CONTROL_TYPE}
            and len(children) == 2 and leaves == children and controls == children[:1]
            and _PGP_VERSION_RE.search(self._data(children[0])) is not None
            and children[1].get_content_type() == "application/octet-stream"
        )
        ciphertext: AttachmentRef | None = None
        other: AttachmentRef | None = None
        for leaf in leaves:
            if leaf in controls and PGP_MESSAGE_MARK not in self._data(leaf):
                ref = self._keep(leaf, "pgp-version.txt", hide=True)
                other = other or ref
            elif self._is_ciphertext(leaf) or leaf in controls:
                ref = self._keep(leaf, "encrypted.asc", hide=True)
                ciphertext = ciphertext or ref
            elif leaf.get_content_maintype() == "text" and _PGP_VERSION_RE.search(self._data(leaf)):
                ref = self._keep(leaf, "pgp-version.txt", hide=True)
                other = other or ref
            elif leaf.get_content_type() in _PKCS7_MIME_TYPES or leaf.get_content_type() == AMP_TYPE:
                self._walk(leaf, whole=False, depth=depth)
            # Anything else, such as the footer of a mailing list, is in the clear.
        self._add_encrypted(ciphertext or other, scope, openpgp=openpgp, malformed=not well_formed)

    def _stray_openpgp(
        self, control: Message, ciphertext: Message | None, scope: Literal["message", "part"],
    ) -> None:
        """An OpenPGP control part outside ``multipart/encrypted``, and the ciphertext after it."""
        armored = PGP_MESSAGE_MARK in self._data(control)
        ref = self._keep(control, "encrypted.asc" if armored else "pgp-version.txt", hide=True)
        if ciphertext is not None:
            ref = self._keep(ciphertext, "encrypted.asc", hide=True)
        self._add_encrypted(ref, scope, openpgp=True, malformed=True)

    def _add_encrypted(
        self, ref: AttachmentRef | None, scope: Literal["message", "part"], *, openpgp: bool, malformed: bool,
    ) -> None:
        self._security.append(SecurityPart(
            "openpgp" if openpgp else "unknown", "encrypted", scope, readable=False, malformed=malformed,
        ))
        self._notices.append(OmissionNotice("openpgp_encrypted" if openpgp else "unknown_encrypted", ref))
        if malformed:
            self._defect("encrypted content does not hold exactly an OpenPGP control part and one encrypted part")

    def _pkcs7(self, part: Message, scope: Literal["message", "part"], depth: int) -> None:
        declared = _param(part, "smime-type").lower()
        cms = inspect_cms(self._data(part))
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
        if kind == "certs_only":
            self._security.append(SecurityPart("smime", "certs_only", scope))
            return
        self._security.append(SecurityPart(
            "smime", kind, scope, wrapper="opaque_cms" if kind == "signed" else None, readable=False,
        ))
        self._notices.append(OmissionNotice(
            "smime_encrypted" if kind == "encrypted"
            else "smime_compressed" if kind == "compressed"
            else "smime_unreadable",
            ref,
        ))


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
