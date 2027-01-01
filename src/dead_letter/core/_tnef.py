"""Outlook TNEF containers (``winmail.dat``): the [MS-OXTNEF] attribute stream.

Pure bytes in, messages and files out. Written from the Microsoft Open
Specifications only. Every length, count and value is untrusted: it is checked
against the bytes that are left and charged to the shared ``CompoundBudget``
before it is used, and no path, link or object that a property names is followed.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from dead_letter.core._cfb import SIGNATURE as CFB_SIGNATURE, CompoundBudget, CompoundBudgetError, MsgFormatError
from dead_letter.core._mapi import (
    ATTACH_BY_REFERENCE,
    ATTACH_BY_VALUE,
    ATTACH_EMBEDDED_MESSAGE,
    ATTACH_NONE,
    ATTACH_STORAGE,
    BodySource,
    MapiAttachment,
    MapiMessage,
    add_defects,
    attachment_from_properties,
    decode_codepage,
    mapi_defect,
    mapi_to_parsed_email,
    message_from_properties,
    resolve_body,
    text_codepage,
)
from dead_letter.core.attachments import (
    TNEF_SIGNATURE,
    TNEF_TYPES,
    _sanitize_attachment_filename,
    is_isolated_type,
    is_tnef_entry,
    may_be_tnef,
)
from dead_letter.core.types import AttachmentPart, AttachmentRef, ParsedEmail, PartDefect, TnefFile, TnefInfo

if TYPE_CHECKING:
    from dead_letter.core.mime import _ContainerState

# Attribute levels and identifiers ([MS-OXTNEF] 2.1.2 and 2.1.3).
_MESSAGE, _ATTACHMENT = 1, 2
_OEM_CODEPAGE = (_MESSAGE, 0x00069007)
_MESSAGE_CLASS = (_MESSAGE, 0x00078008)
_SUBJECT = (_MESSAGE, 0x00018004)
_BODY = (_MESSAGE, 0x0002800C)
_MESSAGE_PROPERTIES = (_MESSAGE, 0x00069003)
_ATTACH_RENDER_DATA = (_ATTACHMENT, 0x00069002)
_ATTACH_TITLE = (_ATTACHMENT, 0x00018010)
_ATTACH_DATA = (_ATTACHMENT, 0x0006800F)
_ATTACH_PROPERTIES = (_ATTACHMENT, 0x00069005)

_HEADER_BYTES = 6  # The signature and a key that has no use here.
_RECORD = struct.Struct("<BII")
_CHECKSUM_BYTES = 2

# Property types ([MS-OXCDATA] 2.11.1).
_STRING8, _UNICODE, _OBJECT, _BINARY, _MULTIPLE = 0x001E, 0x001F, 0x000D, 0x0102, 0x1000
_TIME = 0x0040
_VARIABLE_TYPES = frozenset({_STRING8, _UNICODE, _OBJECT, _BINARY})
_INTEGERS = {0x0002: "<h", 0x0003: "<i", 0x000B: "<H", 0x0014: "<q", _TIME: "<Q"}
# Bytes of a value of fixed size, with its padding.
_FIXED_BYTES = {
    0x0002: 4, 0x0003: 4, 0x0004: 4, 0x0005: 8, 0x0006: 8, 0x0007: 8, 0x000A: 4, 0x000B: 4, 0x0014: 8, _TIME: 8,
    0x0048: 16,
}
_FIRST_NAMED_PROPERTY = 0x8000
_GUID_BYTES = 16
_MIN_PROPERTY_BYTES = 8  # Its tag, and a value or a count.
_IID_IMESSAGE = UUID("00020307-0000-0000-c000-000000000046").bytes_le

_ATTACH_DATA_ID = 0x3701
_ATTACH_METHOD_ID = 0x3705
_ATTACH_FLAGS_ID = 0x3714
_ATTACH_IN_HTML = 0x4  # Of the flags: the file is only for the HTML body.
_RENDER_AS_OLE = 2


class TnefFormatError(ValueError):
    """A TNEF stream that cannot be read. The text is fixed: it never quotes input."""

    def __init__(self, code: str = "tnef_unreadable") -> None:
        super().__init__("The TNEF stream is damaged")
        self.code = code


# --- Attribute and property streams -------------------------------------------


def iter_attributes(data: memoryview, budget: CompoundBudget) -> Iterator[tuple[tuple[int, int], memoryview]]:
    """The ``(level, identifier)`` and the bytes of each attribute, in place.

    Each one is charged before its bytes are touched, and its checksum must match.
    A stream without any attribute is no TNEF stream.
    """
    if len(data) <= _HEADER_BYTES or data[: len(TNEF_SIGNATURE)] != TNEF_SIGNATURE:
        raise TnefFormatError
    budget.consume_bytes(_HEADER_BYTES)
    position = _HEADER_BYTES
    while position < len(data):
        start = position + _RECORD.size
        if start > len(data):
            raise TnefFormatError
        level, identifier, length = _RECORD.unpack_from(data, position)
        if level not in (_MESSAGE, _ATTACHMENT) or length > len(data) - start - _CHECKSUM_BYTES:
            raise TnefFormatError
        budget.consume_node()
        budget.consume_bytes(_RECORD.size + length + _CHECKSUM_BYTES)
        value = data[start : start + length]
        position = start + length + _CHECKSUM_BYTES
        if sum(value) & 0xFFFF != struct.unpack_from("<H", data, start + length)[0]:
            raise TnefFormatError
        yield (level, identifier), value


class _Cursor:
    """Reads forward in a property stream and never past its end."""

    def __init__(self, data: memoryview) -> None:
        self._data = data
        self._position = 0

    @property
    def remaining(self) -> int:
        return len(self._data) - self._position

    def take(self, size: int) -> memoryview:
        if size > self.remaining:
            raise TnefFormatError
        start = self._position
        self._position += size
        return self._data[start : self._position]

    def number(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def sized(self) -> memoryview:
        """A value after its length; the padding of the last one can be missing."""
        value = self.take(self.number())
        self._position += min(-len(value) % 4, self.remaining)
        return value


class PropertyStream:
    """The properties of ``attMAPIProps`` or ``attAttachment`` ([MS-OXTNEF] 2.1.3.4).

    Named and multiple-valued properties are checked and passed over, as nothing
    here uses one. Of several with one identifier, the first of each type counts.
    The stream must end with the last property; only the 1 to 3 bytes that pad its
    value to a multiple of 4 can be missing.
    """

    def __init__(self, data: memoryview, budget: CompoundBudget) -> None:
        self.codepage: int | None = None
        self._values: dict[tuple[int, int], int | memoryview] = {}
        cursor = _Cursor(data)
        count = cursor.number()
        if count > cursor.remaining // _MIN_PROPERTY_BYTES:
            raise TnefFormatError
        budget.consume_node(count)
        for _ in range(count):
            kind, identifier = struct.unpack("<2H", cursor.take(4))
            named = identifier >= _FIRST_NAMED_PROPERTY
            if named:
                self._skip_name(cursor)
            value = self._read_value(cursor, kind, budget)
            if value is not None and not named:
                self._values.setdefault((identifier, kind), value)
        if cursor.remaining:
            raise TnefFormatError

    @staticmethod
    def _skip_name(cursor: _Cursor) -> None:
        cursor.take(_GUID_BYTES)
        kind = cursor.number()
        if kind == 0:
            cursor.number()
        elif kind == 1:
            try:
                bytes(cursor.sized()).decode("utf-16-le")
            except UnicodeDecodeError:  # Also for an odd length.
                raise TnefFormatError from None
        else:
            raise TnefFormatError

    @staticmethod
    def _read_value(cursor: _Cursor, kind: int, budget: CompoundBudget) -> int | memoryview | None:
        """A number, or the bytes of a text, binary value or object; None for what nothing here uses."""
        base = kind & ~_MULTIPLE
        if (size := _FIXED_BYTES.get(base)) is not None:
            if base != kind:
                cursor.take(cursor.number() * size)
                return None
            value = cursor.take(size)
            return struct.unpack_from(_INTEGERS[kind], value)[0] if kind in _INTEGERS else None
        if base not in _VARIABLE_TYPES or kind == _MULTIPLE | _OBJECT:
            raise TnefFormatError
        count = cursor.number()
        if base == kind:
            if count != 1:
                raise TnefFormatError
            value = cursor.sized()
            if kind == _OBJECT and len(value) < _GUID_BYTES:
                raise TnefFormatError
            return value
        if count > cursor.remaining // 4:
            raise TnefFormatError
        budget.consume_node(count)
        for _ in range(count):
            cursor.sized()
        return None

    def number(self, identifier: int) -> int | None:
        for kind in _INTEGERS:
            if kind != _TIME and isinstance(value := self._values.get((identifier, kind)), int):
                return value
        return None

    def time(self, identifier: int) -> int | None:
        value = self._values.get((identifier, _TIME))
        return value if isinstance(value, int) else None

    def view(self, identifier: int, kind: int) -> memoryview | None:
        value = self._values.get((identifier, kind))
        return value if isinstance(value, memoryview) else None

    def binary(self, identifier: int) -> bytes | None:
        value = self.view(identifier, _BINARY)
        return None if value is None else bytes(value)

    def text(self, identifier: int) -> str | None:
        if (value := self.view(identifier, _UNICODE)) is not None:
            return bytes(value[: len(value) & ~1]).decode("utf-16-le", "replace").replace("\x00", "")
        if (value := self.view(identifier, _STRING8)) is not None:
            return decode_codepage(bytes(value), self.codepage).replace("\x00", "")
        return None


_NO_PROPERTIES = memoryview(b"\x00\x00\x00\x00")


# --- Messages -----------------------------------------------------------------


@dataclass(slots=True)
class TnefBody:
    """The bodies of one container, decoded only when the message around it shows none.

    ``legacy_text`` is that of ``attBody``, which counts when ``text``, that of
    ``PidTagBody``, shows nothing. ``attachment`` is the kept container, and
    ``damaged`` tells that properties which can hold a body could not be read.
    """

    html: bytes | str | None
    text: str | None
    legacy_text: str | None
    rtf: bytes | None
    codepage: int | None
    internet_codepage: int | None
    budget: CompoundBudget
    damaged: bool = False
    attachment: AttachmentRef | None = None
    defects: list[PartDefect] = field(default_factory=list)
    _from_rtf: MapiMessage | None = None

    def _resolve(self, **body: Any) -> MapiMessage:
        """A message with only this body, decoded."""
        message = MapiMessage(codepage=self.codepage, internet_codepage=self.internet_codepage, **body)
        resolve_body(message, self.budget)
        return message

    def texts(self) -> list[str]:
        """The plain texts that are not blank, in order of preference."""
        found = [self._resolve(text_body=text).text_body for text in (self.text, self.legacy_text) if text]
        return [text for text in found if text]

    def candidates(self) -> Iterator[tuple[BodySource, str]]:
        """The source and content of each body in order of preference.

        The RTF is read only after the HTML was refused, and only once.
        """
        html = self._resolve(html_body=self.html).html_body
        if isinstance(html, str) and html:
            yield "html", html
        rtf = self._from_rtf
        if rtf is None:
            rtf = self._from_rtf = self._resolve(rtf_compressed=self.rtf)
            self.rtf = None
            add_defects(self.defects, rtf.defects)
            self.damaged = self.damaged or bool(rtf.defects)
        if rtf.body_source == "rtf_html" and isinstance(rtf.html_body, str):
            yield "rtf_html", rtf.html_body
        for text in self.texts():
            yield "plain", text
        if rtf.body_source == "rtf_plain" and rtf.text_body:
            yield "rtf_plain", rtf.text_body


@dataclass(slots=True)
class _AttachmentRecord:
    """The attributes from one ``attAttachRendData`` to the next."""

    is_ole: bool = False
    title: memoryview | None = None
    data: memoryview | None = None
    properties: memoryview | None = None


@dataclass(slots=True)
class _Container:
    """One stream as read. ``nested`` holds the containers among its files, at every level."""

    message: MapiMessage
    damaged: bool = False  # The message properties, which can hold a body.
    legacy_text: str | None = None
    attachment: AttachmentRef | None = None
    nested: list[_Container] = field(default_factory=list)

    def bodies(self, budget: CompoundBudget) -> list[TnefBody]:
        """What can be the body: that of the container itself, then those of the containers in it."""
        return [
            TnefBody(
                html=message.html_body, text=message.text_body, legacy_text=each.legacy_text,
                rtf=message.rtf_compressed if isinstance(message.rtf_compressed, bytes) else None,
                codepage=message.codepage, internet_codepage=message.internet_codepage,
                budget=budget, damaged=each.damaged, attachment=each.attachment,
            )
            for each in (self, *self.nested) for message in (each.message,)
        ]


def _damaged_nested(file: MapiAttachment, data: bytes, content_type: str) -> _Container:
    """Placeholder body record for an unreadable nested TNEF container (T-R2-6)."""
    name = _sanitize_attachment_filename(file.filename or file.display_name)
    ref = AttachmentRef(content_type, name, hashlib.sha256(data).digest()) if name else None
    return _Container(MapiMessage(), damaged=True, attachment=ref)


def _first(current: memoryview | None, found: memoryview) -> memoryview:
    return found if current is None else current


class TnefReader:
    """Reads containers, and the messages and containers in them, within one budget."""

    def __init__(self, budget: CompoundBudget) -> None:
        self._budget = budget

    def read(self, data: memoryview, parent_codepage: int | None = None) -> _Container:
        """Read one stream. Raises ``TnefFormatError`` or ``CompoundBudgetError`` when it cannot be read whole."""
        singles: dict[tuple[int, int], memoryview] = {}
        records: list[_AttachmentRecord] = []
        for key, value in iter_attributes(data, self._budget):
            if key[0] == _MESSAGE:
                singles.setdefault(key, value)
                continue
            if key == _ATTACH_RENDER_DATA or not records:
                records.append(_AttachmentRecord())
            record = records[-1]
            if key == _ATTACH_RENDER_DATA:
                record.is_ole = len(value) >= 2 and struct.unpack_from("<H", value)[0] == _RENDER_AS_OLE
            elif key == _ATTACH_TITLE:
                record.title = _first(record.title, value)
            elif key == _ATTACH_DATA:
                record.data = _first(record.data, value)
            elif key == _ATTACH_PROPERTIES:
                record.properties = _first(record.properties, value)

        oem = singles.get(_OEM_CODEPAGE)
        codepage = struct.unpack_from("<I", oem)[0] if oem is not None and len(oem) >= 4 else None
        container = self._message(singles.get(_MESSAGE_PROPERTIES), codepage, parent_codepage)
        message = container.message

        def legacy(key: tuple[int, int]) -> str:
            return decode_codepage(bytes(singles.get(key, b"")).partition(b"\x00")[0], message.codepage)

        message.message_class = message.message_class or legacy(_MESSAGE_CLASS).strip()
        message.subject = message.subject or legacy(_SUBJECT)
        container.legacy_text = legacy(_BODY)
        for record in records:
            self._read_attachment(message, record)
        self._read_nested(container)
        return container

    def _message(self, data: memoryview | None, codepage: int | None, parent_codepage: int | None) -> _Container:
        damaged = False
        try:
            properties = PropertyStream(_NO_PROPERTIES if data is None else data, self._budget)
        except TnefFormatError:
            properties, damaged = PropertyStream(_NO_PROPERTIES, self._budget), True
        internet = properties.number(0x3FDE)
        # The attribute names the code page of all 8-bit text in the stream.
        properties.codepage = text_codepage(codepage, properties.number(0x3FFD), internet, parent_codepage)
        message = message_from_properties(properties, codepage=properties.codepage, internet_codepage=internet)
        html = properties.binary(0x1013)
        message.html_body = properties.text(0x1013) if html is None else html
        message.text_body = properties.text(0x1000)
        message.rtf_compressed = properties.binary(0x1009)
        if damaged:
            add_defects(message.defects, [mapi_defect("tnef_part_unreadable")])
        return _Container(message, damaged)

    def _read_attachment(self, message: MapiMessage, record: _AttachmentRecord) -> None:
        try:
            properties = PropertyStream(
                _NO_PROPERTIES if record.properties is None else record.properties, self._budget,
            )
        except TnefFormatError:
            # The name and bytes can still be in attributes of their own.
            properties = PropertyStream(_NO_PROPERTIES, self._budget)
            add_defects(message.defects, [mapi_defect("tnef_part_unreadable")])
        properties.codepage = message.codepage
        attachment = attachment_from_properties(properties)
        title = bytes(record.title or b"").partition(b"\x00")[0]
        attachment.filename = attachment.filename or decode_codepage(title, message.codepage)
        attachment.hidden = attachment.hidden or bool((properties.number(_ATTACH_FLAGS_ID) or 0) & _ATTACH_IN_HTML)
        object_data = properties.view(_ATTACH_DATA_ID, _OBJECT)
        data = record.data or properties.view(_ATTACH_DATA_ID, _BINARY)
        if data is None:
            data = record.data  # An empty file.
        is_message = object_data is not None and object_data[:_GUID_BYTES] == _IID_IMESSAGE
        if properties.number(_ATTACH_METHOD_ID) is None:
            attachment.method = (
                ATTACH_EMBEDDED_MESSAGE if is_message else ATTACH_BY_VALUE if object_data is None else ATTACH_STORAGE
            )
        is_other_object = (
            attachment.method not in ATTACH_BY_REFERENCE and object_data is not None and not is_message
        )
        if is_other_object or record.is_ole:
            # Either sign of an OLE object wins over a method that says otherwise (T-R2-3).
            attachment.method = ATTACH_STORAGE
        if attachment.method == ATTACH_EMBEDDED_MESSAGE:
            self._read_embedded(message, data if object_data is None else object_data[_GUID_BYTES:])
            return
        if attachment.method in (ATTACH_NONE, ATTACH_BY_VALUE) and data is not None:
            attachment.data, attachment.size = bytes(data), len(data)
        message.attachments.append(attachment)

    def _read_embedded(self, message: MapiMessage, data: memoryview | None) -> None:
        """Read an attached message: a stream of its own, a compound file or bare properties."""
        try:
            if data is None:
                raise TnefFormatError
            with self._budget.enter_depth():
                self._budget.consume_embedded()
                message.embedded_messages.append(self._embedded_message(data, message.codepage))
        except CompoundBudgetError as exc:
            add_defects(message.defects, [mapi_defect(_limit_code(exc))])
        except (TnefFormatError, MsgFormatError):
            add_defects(message.defects, [mapi_defect("tnef_part_unreadable")])

    def _embedded_message(self, data: memoryview, codepage: int | None) -> MapiMessage:
        if data[: len(CFB_SIGNATURE)] == CFB_SIGNATURE:
            from dead_letter.core._msg import read_msg_message  # Rare, and no other container needs it.

            message = read_msg_message(bytes(data), self._budget)
            self._read_compound(message)
            message.depth = self._budget.depth
            return message
        if data[: len(TNEF_SIGNATURE)] == TNEF_SIGNATURE:
            container = self.read(data, codepage)
        else:
            self._budget.consume_bytes(len(data))
            container = self._message(data, None, codepage)
            if container.damaged:
                raise TnefFormatError
        # Which body is shown depends on the conversion options, as for the outer container.
        message = container.message
        message.tnef_bodies = container.bodies(self._budget)
        message.html_body, message.text_body, message.rtf_compressed = "", "", None
        message.body_resolved = True
        message.depth = self._budget.depth
        return message

    def _read_compound(self, message: MapiMessage) -> None:
        """Read the containers among the files of a compound message and of the messages attached to it."""
        for child in message.embedded_messages:
            if child.depth is not None:
                with self._budget.at_depth(child.depth):
                    self._read_compound(child)
        container = _Container(message)
        self._read_nested(container)
        message.tnef_bodies = container.bodies(self._budget)[1:]  # Its own is settled.

    def _read_nested(self, container: _Container) -> None:
        """Put what the containers among the files hold beside them. Each one takes a level of depth."""
        message = container.message
        files = message.attachments
        message.attachments = []
        for file in files:
            message.attachments.append(file)
            content_type = file.content_type.partition(";")[0].strip().lower()
            if file.data is None or not may_be_tnef(
                content_type, _sanitize_attachment_filename(file.filename or file.display_name),
            ):
                continue
            try:
                file.data = data = file.read()
            except MsgFormatError:
                continue  # Found again, and reported, when the files are listed.
            is_tnef = data.startswith(TNEF_SIGNATURE)
            file.is_container = is_tnef or content_type in TNEF_TYPES
            if not is_tnef:
                if file.is_container:
                    add_defects(message.defects, [mapi_defect("tnef_part_unreadable")])
                    container.nested.append(_damaged_nested(file, data, content_type))
                continue
            try:
                with self._budget.enter_depth():
                    inner = self.read(memoryview(data), message.codepage)
            except CompoundBudgetError as exc:
                add_defects(message.defects, [mapi_defect(_limit_code(exc))])
                container.nested.append(_damaged_nested(file, data, content_type))
                continue
            except TnefFormatError:
                add_defects(message.defects, [mapi_defect("tnef_part_unreadable")])
                container.nested.append(_damaged_nested(file, data, content_type))
                continue
            message.attachments += inner.message.attachments
            message.embedded_messages += inner.message.embedded_messages
            add_defects(message.defects, inner.message.defects)
            container.nested += [inner, *inner.nested]
            inner.nested = []


def _limit_code(error: CompoundBudgetError) -> str:
    return "msg_embedded_limit_exceeded" if error.limit in ("depth", "embedded") else "tnef_budget_exceeded"


# --- Containers in a MIME message ---------------------------------------------


@dataclass(slots=True)
class TnefContent:
    """What one container adds to the message it is in. ``parsed`` is None when it could not be read."""

    defects: list[PartDefect]
    parsed: ParsedEmail | None = None
    bodies: list[TnefBody] = field(default_factory=list)


@dataclass(slots=True)
class TnefOccurrence:
    """One container of a message, for the message around that one to list its files too.

    Equal containers can give different files, as the limits depend on the place, so
    each one has its own. ``is_listed`` tells that the container is a part of the
    message itself, not of a message in it whose parts are not listed. ``depth`` is that
    of the message which has the container as a part, as in ``read_tnef``.
    """

    digest: bytes
    content: TnefContent
    is_listed: bool
    depth: int = 0


_TNEF_CODES = {"msg_part_unreadable": "tnef_part_unreadable", "msg_budget_exceeded": "tnef_budget_exceeded"}


def read_tnef(
    data: bytes, *, source: Path, budget: CompoundBudget, depth: int = 0,
    include_inline_data_uris: bool = False, include_calendar_parts: bool = False,
) -> TnefContent:
    """Read one container in a message that is ``depth`` attached messages deep.

    A stream that is damaged or over a limit gives nothing but a defect.
    """
    outer_depth = budget.depth
    budget.depth = depth
    try:
        container = TnefReader(budget).read(memoryview(data))
        bodies = container.bodies(budget)
        # The rest of the message is that of the MIME message around it: no body, and no
        # class, so that a signed or encrypted package in it is listed like any other file.
        message = replace(
            container.message, message_class="", html_body="", text_body="", rtf_compressed=None, body_resolved=True,
        )
        parsed = mapi_to_parsed_email(
            message, source=source, include_attachment_payloads=True,
            include_inline_data_uris=include_inline_data_uris, include_calendar_parts=include_calendar_parts,
            budget=budget,
        )
    except CompoundBudgetError:
        return TnefContent([mapi_defect("tnef_budget_exceeded")])
    except (ValueError, RuntimeError):
        return TnefContent([mapi_defect("tnef_unreadable")])
    finally:
        budget.depth = outer_depth
    defects: list[PartDefect] = []
    add_defects(defects, (
        mapi_defect(_TNEF_CODES[defect.code]) if defect.code in _TNEF_CODES else defect for defect in parsed.defects
    ))
    return TnefContent(defects, parsed, bodies)


def _container_ref(entry: Mapping[str, Any], data: bytes | None) -> AttachmentRef | None:
    name = _sanitize_attachment_filename(entry.get("filename"))
    if data is None or not name:
        return None
    return AttachmentRef(
        str(entry.get("mail_content_type") or "").strip().lower(), name, hashlib.sha256(data).digest(),
    )


def _content_ids(parsed: ParsedEmail) -> set[str]:
    return {
        *(part.content_id for part in parsed.attachment_parts if part.content_id and not part.from_attached_message),
        *parsed.inline_cid_to_filename, *parsed.inline_cid_to_data_uri, *parsed.inline_cid_skip_reasons,
        *parsed.ambiguous_inline_cids, *parsed.outer_body_cids,
    }


def _merge_content_ids(parsed: ParsedEmail, known: set[str], inner: ParsedEmail) -> None:
    """Let the body name the files of a container too; an ID used on both sides names neither."""
    clash = known & _content_ids(inner)
    for target, added in (
        (parsed.inline_cid_to_filename, inner.inline_cid_to_filename),
        (parsed.inline_cid_to_data_uri, inner.inline_cid_to_data_uri),
        (parsed.inline_cid_skip_reasons, inner.inline_cid_skip_reasons),
    ):
        target.update(added)
    for content_id in clash:
        parsed.inline_cid_to_filename.pop(content_id, None)
        skipped = parsed.inline_cid_skip_reasons.pop(content_id, None)
        if parsed.inline_cid_to_data_uri.pop(content_id, None) is not None or skipped is not None:
            parsed.inline_cid_skip_reasons[content_id] = "ambiguous_content_id"
    parsed.ambiguous_inline_cids |= inner.ambiguous_inline_cids | clash
    known |= _content_ids(inner)


def _name_container(message: ParsedEmail, ref: AttachmentRef | None) -> None:
    """Let the bodies of an attached message, and of those in it, name the container they came in."""
    for body in message.tnef_bodies:
        body.attachment = body.attachment or ref
    for inner in message.embedded_messages:
        _name_container(inner, ref)


class _AttachedContainers:
    """What the containers in attached messages gave, by the place of the entry that lists them.

    An attached message was read on its own, with the containers in it, so each entry
    gets what its own container gave there. The entries of an attached message follow
    it; what it has no entries for, as when it is encoded, goes after the last of them.
    """

    def __init__(self, entries: Sequence[dict[str, Any]], data: Mapping[int, bytes | None]) -> None:
        self.unlisted: dict[int, list[TnefOccurrence]] = {}
        self._found: dict[int, TnefOccurrence] = {}
        # By the place of the attached message; ``owners`` has the one of each entry.
        waiting: dict[int, list[TnefOccurrence]] = {}
        last: dict[int, int] = {}
        owners: dict[int, int | None] = {}
        owner: int | None = None
        for place, entry in enumerate(entries):
            if entry.get("_from_attached_message"):
                owners[place] = owner
                if owner is not None:
                    last[owner] = place
                continue
            owner = None
            if is_isolated_type(str(entry.get("mail_content_type") or "").strip().lower()):
                owner = last[place] = place
                embedded: ParsedEmail | None = entry.get("_embedded_message")
                if embedded is not None:
                    waiting[owner], embedded._tnef_occurrences = embedded._tnef_occurrences, []
                refused: list[TnefOccurrence] | None = entry.get("_refused_tnef_occurrences")
                if refused:
                    waiting.setdefault(owner, []).extend(refused)
                    entry["_refused_tnef_occurrences"] = []

        attached = [place for place in data if place in owners]
        digests = {place: hashlib.sha256(data[place] or b"").digest() for place in attached}

        def take(place: int, queue: list[TnefOccurrence]) -> bool:
            for index, occurrence in enumerate(queue):
                if occurrence.is_listed and occurrence.digest == digests[place]:
                    self._found[place] = queue.pop(index)
                    return True
            return False

        # An entry without a place among those of a message that was read is an artefact
        # of the reading around it: for that message only its own reading counts.
        self.ignored: set[int] = set()
        for place in attached:
            if (owner := owners[place]) in waiting and not take(place, waiting[owner]):
                self.ignored.add(place)
        for place in attached:
            if owners[place] is None:
                any(take(place, queue) for queue in waiting.values())
        for owner, queue in waiting.items():
            if queue:
                self.unlisted.setdefault(last[owner], []).extend(queue)

    def get(self, place: int) -> TnefContent | None:
        occurrence = self._found.get(place)
        return None if occurrence is None else occurrence.content


def add_tnef_content(
    parsed: ParsedEmail,
    entries: Sequence[dict[str, Any]],
    *,
    slot_kinds: Sequence[str] | None,
    read_bytes: Callable[[dict[str, Any]], bytes | None],
    state: _ContainerState,
    depth: int,
    include_inline_data_uris: bool,
    include_calendar_parts: bool,
) -> None:
    """Add what the TNEF containers among ``entries`` hold to the message they are in.

    The files of a container follow it in the attachment list, and it stays there
    itself. Its body is only kept aside in ``tnef_bodies``: whether the message
    shows one of its own depends on the conversion options. ``slot_kinds`` tells,
    when payloads are loaded, which of the named entries have a part. The
    ``_embedded_message`` of an entry is the attached message that was read from it.
    """
    names: list[str] = []
    kinds: list[str] = []
    parts: list[AttachmentPart] = []
    part_refs: list[AttachmentRef | None] = []
    containers: list[AttachmentRef | None] = []
    unreadable: list[AttachmentRef | None] = []
    files: list[TnefFile] = []
    occurrences: list[TnefOccurrence] = []
    own_kinds = iter(slot_kinds or ())
    own_parts = iter(parsed.attachment_parts)
    known_ids = _content_ids(parsed)
    data_by_place: dict[int, bytes | None] = {}
    for place, entry in enumerate(entries):
        if is_tnef_entry(entry):
            data = read_bytes(entry)
            if (data is not None and data.startswith(TNEF_SIGNATURE)) or (
                str(entry.get("mail_content_type") or "").strip().lower() in TNEF_TYPES
            ):  # Else some other file with this name.
                data_by_place[place] = data
    attached_containers = _AttachedContainers(entries, data_by_place)

    def read(data: bytes | None, *, attached: bool) -> TnefContent:
        budget = state.start_budget()
        if data is None or not data.startswith(TNEF_SIGNATURE):
            content = TnefContent([mapi_defect("tnef_unreadable")])
        else:
            content = read_tnef(
                # An attached message that was not read is over the limits, or damaged:
                # the files in its containers are listed, and nothing nested in them.
                data, source=parsed.source, budget=budget, depth=budget.max_depth if attached else depth,
                include_inline_data_uris=include_inline_data_uris and not attached,
                include_calendar_parts=include_calendar_parts and not attached,
            )
        add_defects(state.defects, content.defects)
        return content

    def add_files(inner: ParsedEmail, *, attached: bool, levels: int = 0) -> None:
        nonlocal names, kinds, parts, part_refs, files
        names += inner.attachments
        parsed.metadata_only_attachments += inner.metadata_only_attachments
        found = inner.attachment_parts
        refs: list[AttachmentRef | None] = [None] * len(found)
        if attached:
            found = [
                replace(part, from_attached_message=True, embedded_depth=part.embedded_depth + levels) for part in found
            ]
        else:
            for index, part in enumerate(found):
                ref = AttachmentRef(part.content_type, part.filename, hashlib.sha256(part.payload).digest())
                refs[index] = ref
                files.append(TnefFile(ref, None if part.from_attached_message else part.content_id))
        if slot_kinds is not None:
            kinds += inner._attachment_slot_kinds
            parts += found
            part_refs += refs

    def add_attached(occurrence: TnefOccurrence) -> None:
        occurrences.append(occurrence)
        if occurrence.content.parsed is not None:
            add_files(occurrence.content.parsed, attached=True, levels=occurrence.depth - depth)

    def add_own(entry: dict[str, Any], data: bytes | None, ref: AttachmentRef | None) -> None:
        content = read(data, attached=False)
        occurrences.append(TnefOccurrence(hashlib.sha256(data or b"").digest(), content, True, depth))
        add_defects(parsed.defects, content.defects)
        containers.append(ref)
        # A signature image that names the container, or one in it, never removes it.
        if content_id := str(entry.get("content-id") or "").strip().strip("<>"):
            parsed.protected_cids |= {content_id}
        inner = content.parsed
        if inner is None:
            unreadable.append(ref)
            return
        add_files(inner, attached=False)
        parsed.protected_cids |= inner.protected_cids
        parsed.calendar_parts += inner.calendar_parts
        parsed.oversized_calendar_parts += inner.oversized_calendar_parts
        for message in inner.embedded_messages:
            message.attachment_ref = ref
            _name_container(message, ref)
            parsed.embedded_messages.append(message)
        _merge_content_ids(parsed, known_ids, inner)
        # Bind nested damaged-container refs to the exact identity-tracked TnefFile ref
        # already recorded in part_refs so collision-safe naming resolves it cleanly (T-R2-6).
        by_key = {
            (item.attachment.content_type, item.attachment.filename, item.attachment.digest): item.attachment
            for item in files
        }
        for body in content.bodies:
            if body.attachment is not None:
                key = (body.attachment.content_type, body.attachment.filename, body.attachment.digest)
                body.attachment = by_key.get(key, body.attachment)
            else:
                body.attachment = ref
            parsed.tnef_bodies.append(body)

    for place, entry in enumerate(entries):
        attached = bool(entry.get("_from_attached_message"))
        is_container = place in data_by_place
        data = data_by_place.get(place)
        ref = _container_ref(entry, data) if is_container and not attached else None
        name = _sanitize_attachment_filename(entry.get("filename"))
        if name:
            names.append(name)
            if slot_kinds is not None:
                kinds.append(next(own_kinds))
                if kinds[-1] == "part":
                    parts.append(next(own_parts))
                    part_refs.append(ref)
        if is_container and not attached:
            add_own(entry, data, ref)
        elif is_container and place not in attached_containers.ignored:
            add_attached(TnefOccurrence(
                hashlib.sha256(data or b"").digest(),
                attached_containers.get(place) or read(data, attached=True),
                True,
                depth + entry.get("_embedded_depth", 1),
            ))
        for occurrence in attached_containers.unlisted.get(place, ()):
            add_attached(replace(occurrence, is_listed=False))

    parsed.attachments = names
    if slot_kinds is not None:
        parsed.attachment_parts = parts
        parsed._attachment_slot_kinds = kinds
        parsed._attachment_part_refs = part_refs
    parsed._tnef_occurrences = occurrences
    if containers:
        parsed.tnef_info = TnefInfo(tuple(containers), tuple(unreadable), tuple(files))
