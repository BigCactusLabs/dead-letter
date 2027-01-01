"""Bounded, read-only inspection of CMS (RFC 5652) packages in BER or DER.

Reads the outer ``ContentInfo`` and, for ``SignedData``, its structure and the
encapsulated content. Nothing is decrypted, decompressed or verified, and
certificates and signatures are skipped over, never read. Of the digest algorithms
and the signers only the framing is checked. Every length is checked against the
input before it is used, indefinite lengths are followed without recursion, and
the number of elements visited and the size of the content are limited.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple

from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES

CmsKind = Literal["signed", "certs_only", "enveloped", "auth_enveloped", "encrypted", "compressed", "other"]

# Elements visited in one package. A 64 MiB content streamed in 1 KiB octet
# string segments has 65,536 of them.
MAX_ELEMENTS = 200_000
# Open constructed elements of indefinite length, and nested octet strings.
MAX_NESTING = 32
_MAX_OID_BYTES = 64

_TAG_INTEGER = 0x02
_TAG_OCTET_STRING = 0x04
_TAG_OID = 0x06
_TAG_CONSTRUCTED_OCTET_STRING = 0x24
_TAG_SEQUENCE = 0x30
_TAG_SET = 0x31
_TAG_CONTEXT_0 = 0xA0
_TAG_CONTEXT_1 = 0xA1
# The CMSVersion values of a SignedData (RFC 5652, section 5.1), each in its only encoding.
_SIGNED_DATA_VERSIONS = frozenset({b"\x01", b"\x03", b"\x04", b"\x05"})


def _oid(dotted: str) -> bytes:
    """The DER content octets of an object identifier."""
    first, second, *rest = (int(arc) for arc in dotted.split("."))
    encoded = bytearray()
    for arc in (first * 40 + second, *rest):
        groups = [arc & 0x7F]
        while arc := arc >> 7:
            groups.append(0x80 | (arc & 0x7F))
        encoded.extend(reversed(groups))
    return bytes(encoded)


_ID_DATA = _oid("1.2.840.113549.1.7.1")
_ID_SIGNED_DATA = _oid("1.2.840.113549.1.7.2")
_KINDS: dict[bytes, CmsKind] = {
    _ID_SIGNED_DATA: "signed",
    _oid("1.2.840.113549.1.7.3"): "enveloped",
    # PKCS #7 signedAndEnvelopedData: not in CMS, and just as unreadable.
    _oid("1.2.840.113549.1.7.4"): "enveloped",
    _oid("1.2.840.113549.1.7.6"): "encrypted",
    _oid("1.2.840.113549.1.9.16.1.9"): "compressed",
    _oid("1.2.840.113549.1.9.16.1.23"): "auth_enveloped",
}


@dataclass(frozen=True, slots=True)
class CmsInspection:
    """What a package says it is.

    ``kind`` is None when the bytes do not start with a readable
    ``ContentInfo``. ``content`` is the encapsulated content of a complete
    ``signed`` package; when that could not be read, ``problem`` is a fixed
    label saying why: ``detached_signature`` is a complete package that signs
    content it does not hold. ``certs_only`` is a complete package with neither
    content nor a signature.
    """

    kind: CmsKind | None
    content: bytes | None = None
    problem: str | None = None


class _BerError(ValueError):
    """A package that cannot be read. The message is always a fixed label."""


class _Element(NamedTuple):
    tag: int
    start: int
    end: int | None  # None: indefinite length

    @property
    def constructed(self) -> bool:
        return bool(self.tag & 0x20)


class _Reader:
    """Reads the elements of ``data``, drawing on one element budget."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self._left = MAX_ELEMENTS

    def element(self, pos: int, limit: int) -> _Element:
        """The header of the element at ``pos``; its content never passes ``limit``."""
        self._left -= 1
        if self._left < 0:
            raise _BerError("too_many_elements")
        data = self.data
        if pos + 2 > limit:
            raise _BerError("truncated")
        tag, first = data[pos], data[pos + 1]
        pos += 2
        if tag & 0x1F == 0x1F:
            # No tag number over 30 occurs in the structures read here.
            raise _BerError("unsupported_tag")
        if first < 0x80:
            length = first
        elif first == 0x80:
            if not tag & 0x20:
                raise _BerError("invalid_length")
            return _Element(tag, pos, None)
        else:
            count = first & 0x7F
            if count > 8:
                raise _BerError("invalid_length")
            if pos + count > limit:
                raise _BerError("truncated")
            length = int.from_bytes(data[pos:pos + count], "big")
            pos += count
        if length > limit - pos:
            raise _BerError("truncated")
        return _Element(tag, pos, pos + length)

    def at_end(self, pos: int, element: _Element, limit: int) -> int | None:
        """The position after ``element`` when its content ends at ``pos``, else None."""
        if element.end is not None:
            return pos if pos == element.end else None
        if pos + 2 > limit:
            raise _BerError("truncated")
        return pos + 2 if self.data[pos:pos + 2] == b"\0\0" else None

    def skip(self, element: _Element, limit: int) -> int:
        """The position after ``element``. Only indefinite lengths are looked into."""
        if element.end is not None:
            return element.end
        pos, open_elements = element.start, 1
        while open_elements:
            if pos + 2 > limit:
                raise _BerError("truncated")
            if self.data[pos:pos + 2] == b"\0\0":
                pos += 2
                open_elements -= 1
                continue
            child = self.element(pos, limit)
            if child.end is not None:
                pos = child.end
                continue
            pos = child.start
            open_elements += 1
            if open_elements > MAX_NESTING:
                raise _BerError("nested_too_deep")
        return pos

    def close(self, pos: int, element: _Element, limit: int) -> int:
        """The position after ``element``, whose content must end at ``pos``."""
        after = self.at_end(pos, element, limit)
        if after is None:
            raise _BerError("unexpected_structure")
        return after

    def expect(self, pos: int, limit: int, tag: int) -> _Element:
        element = self.element(pos, limit)
        if element.tag != tag:
            raise _BerError("unexpected_structure")
        return element

    def oid(self, pos: int, limit: int) -> tuple[bytes, int]:
        element = self.expect(pos, limit, _TAG_OID)
        assert element.end is not None  # A primitive tag never has an indefinite length.
        if not 0 < element.end - element.start <= _MAX_OID_BYTES:
            raise _BerError("unexpected_structure")
        return self.data[element.start:element.end], element.end

    def sequences(self, element: _Element, limit: int) -> tuple[bool, int]:
        """Whether a set of sequences has any member, and the position after it.

        Only the framing of the members is read, and it must fill the set exactly.
        """
        bound = limit if element.end is None else element.end
        pos, found = element.start, False
        while (after := self.at_end(pos, element, bound)) is None:
            pos = self.skip(self.expect(pos, bound, _TAG_SEQUENCE), bound)
            found = True
        return found, after

    def octets(self, element: _Element, limit: int, max_bytes: int) -> tuple[bytes, int]:
        """The content of an octet string, primitive or in segments, and the position after it."""
        if element.tag == _TAG_OCTET_STRING:
            assert element.end is not None
            if element.end - element.start > max_bytes:
                raise _BerError("content_too_large")
            return self.data[element.start:element.end], element.end
        if element.tag != _TAG_CONSTRUCTED_OCTET_STRING:
            raise _BerError("unexpected_structure")
        view = memoryview(self.data)
        chunks: list[memoryview] = []
        size = 0
        pos = element.start
        stack = [(element, limit if element.end is None else element.end)]
        while stack:
            current, bound = stack[-1]
            after = self.at_end(pos, current, bound)
            if after is not None:
                pos = after
                stack.pop()
                continue
            child = self.element(pos, bound)
            if child.tag == _TAG_CONSTRUCTED_OCTET_STRING:
                if len(stack) >= MAX_NESTING:
                    raise _BerError("nested_too_deep")
                stack.append((child, bound if child.end is None else child.end))
                pos = child.start
                continue
            if child.tag != _TAG_OCTET_STRING or child.end is None:
                raise _BerError("unexpected_structure")
            size += child.end - child.start
            if size > max_bytes:
                raise _BerError("content_too_large")
            chunks.append(view[child.start:child.end])
            pos = child.end
        return b"".join(chunks), pos


def inspect_cms(data: bytes, *, max_content_bytes: int = DEFAULT_MAX_MESSAGE_BYTES) -> CmsInspection:
    """Identify a CMS package by its content type and read the content of ``SignedData``.

    Never raises for malformed input. Bytes after the package are ignored.
    """
    reader = _Reader(data)
    limit = len(data)
    kind: CmsKind | None = None
    try:
        # The type is reported even when the package is cut short, so its
        # length is checked only after the identifier is read.
        outer_error: _BerError | None = None
        try:
            outer = reader.element(0, limit)
        except _BerError as exc:
            outer, outer_error = _cut_short(data), exc
        if outer.tag != _TAG_SEQUENCE:
            raise _BerError("unexpected_structure")
        outer_limit = limit if outer.end is None else outer.end
        content_type, pos = reader.oid(outer.start, outer_limit)
        kind = _KINDS.get(content_type, "other")
        if kind != "signed":
            return CmsInspection(kind)
        if outer_error is not None:
            raise outer_error
        content, signers = _signed_content(reader, pos, outer, outer_limit, max_content_bytes)
    except _BerError as exc:
        return CmsInspection(kind, problem=str(exc))
    if content:
        return CmsInspection("signed", content=content)
    return CmsInspection("signed", problem="detached_signature") if signers else CmsInspection("certs_only")


def _cut_short(data: bytes) -> _Element:
    """The outer element of a package whose declared length passes its end."""
    long_form = len(data) > 1 and 0x81 <= data[1] <= 0x88
    start = 2 + (data[1] & 0x7F) if long_form else 2
    return _Element(data[0] if data else 0, start, len(data))


def _signed_content(
    reader: _Reader, pos: int, outer: _Element, limit: int, max_bytes: int,
) -> tuple[bytes | None, bool]:
    """``encapContentInfo.eContent`` of the ``SignedData`` at ``pos``, if any, and whether it has signers.

    The whole structure (RFC 5652, section 5.1) is checked, up to the end of the
    package: a truncated or malformed one is not shown as a whole message.
    """
    explicit = reader.expect(pos, limit, _TAG_CONTEXT_0)
    explicit_limit = limit if explicit.end is None else explicit.end
    signed = reader.expect(explicit.start, explicit_limit, _TAG_SEQUENCE)
    signed_limit = explicit_limit if signed.end is None else signed.end
    version = reader.expect(signed.start, signed_limit, _TAG_INTEGER)
    if reader.data[version.start:version.end] not in _SIGNED_DATA_VERSIONS:
        raise _BerError("unexpected_structure")
    digests = reader.expect(reader.skip(version, signed_limit), signed_limit, _TAG_SET)
    _has_digests, after_digests = reader.sequences(digests, signed_limit)
    encapsulated = reader.expect(after_digests, signed_limit, _TAG_SEQUENCE)
    encapsulated_limit = signed_limit if encapsulated.end is None else encapsulated.end
    inner_type, pos = reader.oid(encapsulated.start, encapsulated_limit)
    content: bytes | None = None
    after = reader.at_end(pos, encapsulated, encapsulated_limit)
    if after is None:
        wrapper = reader.expect(pos, encapsulated_limit, _TAG_CONTEXT_0)
        wrapper_limit = encapsulated_limit if wrapper.end is None else wrapper.end
        octets = reader.element(wrapper.start, wrapper_limit)
        content, pos = reader.octets(octets, wrapper_limit, max_bytes)
        pos = reader.close(pos, wrapper, wrapper_limit)
        after = reader.close(pos, encapsulated, encapsulated_limit)
    element = reader.element(after, signed_limit)
    for optional in (_TAG_CONTEXT_0, _TAG_CONTEXT_1):  # Certificates, then revocation lists.
        if element.tag == optional:
            element = reader.element(reader.skip(element, signed_limit), signed_limit)
    if element.tag != _TAG_SET:
        raise _BerError("unexpected_structure")
    has_signers, after = reader.sequences(element, signed_limit)
    after = reader.close(after, signed, signed_limit)
    after = reader.close(after, explicit, explicit_limit)
    reader.close(after, outer, limit)
    if content and inner_type != _ID_DATA:
        raise _BerError("unsupported_content_type")
    return content, has_signers
