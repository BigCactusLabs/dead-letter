"""Outlook ``.msg`` files: the [MS-OXMSG] property storages of a compound file.

Pure bytes in, a ``ParsedEmail`` out: nothing here opens a file. Written from the
Microsoft Open Specifications only. Everything in the input is untrusted.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path
from typing import Any

from dead_letter.core._cfb import (
    MAX_COMPOUND_BYTES,
    CfbEntry,
    CfbReader,
    CompoundBudget,
    CompoundBudgetError,
    MsgFormatError,
    is_msg_path as is_msg_path,
)
from dead_letter.core._mapi import (
    ATTACH_BY_VALUE,
    ATTACH_EMBEDDED_MESSAGE,
    ATTACH_NONE,
    MapiAttachment,
    MapiMessage,
    MapiRecipient,
    _content_type,
    _smime_candidate,
    add_defects,
    attachment_from_properties,
    decode_codepage,
    mapi_defect,
    mapi_to_parsed_email,
    message_from_properties,
    resolve_body,
    text_codepage,
)
from dead_letter.core.attachments import CALENDAR_TYPES, EMBEDDABLE_INLINE_IMAGE_TYPES
from dead_letter.core.types import ParsedEmail

_PROPERTIES = "__PROPERTIES_VERSION1.0"
_VALUE_PREFIX = "__SUBSTG1.0_"
_RECIPIENT_RE = re.compile(r"__RECIP_VERSION1\.0_#([0-9A-F]{8})")
_ATTACHMENT_RE = re.compile(r"__ATTACH_VERSION1\.0_#([0-9A-F]{8})")
# Bytes before the first property record ([MS-OXMSG] 2.4.1).
_ROOT_HEADER, _EMBEDDED_HEADER, _ROW_HEADER = 32, 24, 8
_RECORD = struct.Struct("<HHI8s")
_RECORDS_PER_NODE = 64

# Property types ([MS-OXCDATA] 2.11.1).
_STRING8, _UNICODE, _TIME, _OBJECT, _BINARY, _MULTIPLE = 0x001E, 0x001F, 0x0040, 0x000D, 0x0102, 0x1000
_INTEGERS = {0x0002: "<h", 0x0003: "<i", 0x000B: "<H", 0x0014: "<q"}
_NUMBERS = {**_INTEGERS, 0x0004: "<f", 0x0005: "<d", _TIME: "<Q"}


class PropertyStorage:
    """The properties of one message, recipient or attachment storage.

    Numbers are stored in the property stream itself. A string, a binary value or
    an object is a stream or storage named after its property; it is read from there
    whether or not the property stream lists it, which some writers forget.
    """

    def __init__(self, reader: CfbReader, storage: CfbEntry, header_bytes: int, budget: CompoundBudget) -> None:
        self._reader = reader
        self.entries = reader.children(storage)
        self.codepage: int | None = None
        self._numbers: dict[int, tuple[int, int | float]] = {}
        stream = self.entries.get(_PROPERTIES)
        if stream is None:
            return
        data = reader.read_stream(stream)
        if len(data) < header_bytes:
            raise MsgFormatError("msg_truncated")
        records = (len(data) - header_bytes) // _RECORD.size
        budget.consume_node(1 + records // _RECORDS_PER_NODE)
        for kind, identifier, _flags, value in _RECORD.iter_unpack(
            data[header_bytes : header_bytes + records * _RECORD.size]
        ):
            if (layout := _NUMBERS.get(kind)) is not None:
                self._numbers.setdefault(identifier, (kind, struct.unpack_from(layout, value)[0]))

    def number(self, identifier: int) -> int | None:
        """An integer or Boolean property."""
        kind, value = self._numbers.get(identifier, (0, 0))
        return value if kind in _INTEGERS and isinstance(value, int) else None

    def time(self, identifier: int) -> int | None:
        """A time property as FILETIME ticks."""
        kind, value = self._numbers.get(identifier, (0, 0))
        return value if kind == _TIME and isinstance(value, int) else None

    def _stream(self, identifier: int, kind: int, suffix: str = "") -> CfbEntry | None:
        entry = self.entries.get(f"{_VALUE_PREFIX}{identifier:04X}{kind:04X}{suffix}")
        return entry if entry is not None and entry.kind == "stream" else None

    def object(self, identifier: int) -> CfbEntry | None:
        """The storage that holds an object property."""
        entry = self.entries.get(f"{_VALUE_PREFIX}{identifier:04X}{_OBJECT:04X}")
        return entry if entry is not None and entry.kind == "storage" else None

    def binary_entry(self, identifier: int) -> CfbEntry | None:
        return self._stream(identifier, _BINARY)

    def binary(self, identifier: int) -> bytes | None:
        entry = self.binary_entry(identifier)
        return None if entry is None else self._reader.read_stream(entry)

    def _decode(self, data: bytes, kind: int) -> str:
        text = data[: len(data) & ~1].decode("utf-16-le", "replace") if kind == _UNICODE else decode_codepage(
            data, self.codepage,
        )
        return text.replace("\x00", "")

    def text(self, identifier: int) -> str | None:
        """A string property, Unicode if there is one; the values of a multiple one joined."""
        for kind in (_UNICODE, _STRING8):
            entry = self._stream(identifier, kind)
            if entry is not None:
                return self._decode(self._reader.read_stream(entry), kind)
        values = self.texts(identifier)
        return "; ".join(values) if values else None

    def texts(self, identifier: int) -> list[str]:
        """The values of a multiple-valued string property."""
        for kind in (_UNICODE, _STRING8):
            if values := self._values(identifier, kind, 4):
                return [self._decode(value, kind) for value in values]
        return []

    def binaries(self, identifier: int) -> list[bytes]:
        """The values of a multiple-valued binary property."""
        return self._values(identifier, _BINARY, 8)

    def _values(self, identifier: int, kind: int, length_bytes: int) -> list[bytes]:
        # A stream of lengths, and one stream for each value ([MS-OXMSG] 2.1.4.2).
        lengths = self._stream(identifier, _MULTIPLE | kind)
        if lengths is None:
            return []
        values: list[bytes] = []
        for index in range(len(self._reader.read_stream(lengths)) // length_bytes):
            entry = self._stream(identifier, _MULTIPLE | kind, f"-{index:08X}")
            if entry is None:
                break  # So the entries that exist bound the loop, not the declared count.
            values.append(self._reader.read_stream(entry))
        return values

    def rows(self, pattern: re.Pattern[str]) -> list[CfbEntry]:
        """The recipient or attachment storages in the order of their numbers."""
        found = [
            (int(match[1], 16), entry) for name, entry in self.entries.items()
            if entry.kind == "storage" and (match := pattern.fullmatch(name)) is not None
        ]
        return [entry for _number, entry in sorted(found, key=lambda row: row[0])]


class _MessageReader:
    def __init__(self, raw: bytes, budget: CompoundBudget) -> None:
        self._budget = budget
        self._reader = CfbReader(raw, budget=budget)

    def read_root(self) -> MapiMessage:
        storage = PropertyStorage(self._reader, self._reader.root, _ROOT_HEADER, self._budget)
        if _PROPERTIES not in storage.entries and not any(name.startswith(_VALUE_PREFIX) for name in storage.entries):
            raise MsgFormatError("msg_invalid_format")  # A compound file of some other program.
        return self._message(storage, None)

    def _message(self, storage: PropertyStorage, parent_codepage: int | None) -> MapiMessage:
        """Read one message and its body, then its attachments, the messages in them, and its recipients.

        The body comes before every part that can be left out, so none of them
        can use up the limits it needs. The recipients come last because the
        limits can end a list of them without losing content: their names are
        also in the message itself.
        """
        internet = storage.number(0x3FDE)
        storage.codepage = text_codepage(storage.number(0x3FFD), internet, parent_codepage)
        message = message_from_properties(storage, codepage=storage.codepage, internet_codepage=internet)
        html = storage.binary(0x1013)
        message.html_body = storage.text(0x1013) if html is None else html
        message.text_body = storage.text(0x1000)
        if (rtf := storage.binary_entry(0x1009)) is not None:
            message.rtf_compressed = partial(self._reader.read_stream, rtf)
        resolve_body(message, self._budget)

        embedded: list[CfbEntry] = []
        for entry in storage.rows(_ATTACHMENT_RE):
            try:
                row = PropertyStorage(self._reader, entry, _ROW_HEADER, self._budget)
                row.codepage = storage.codepage
                attachment = self._attachment(row)
            except CompoundBudgetError:
                add_defects(message.defects, [mapi_defect("msg_budget_exceeded")])
                break
            except MsgFormatError:
                add_defects(message.defects, [mapi_defect("msg_part_unreadable")])
                continue
            if attachment.method != ATTACH_EMBEDDED_MESSAGE:
                message.attachments.append(attachment)
            elif (inner := row.object(0x3701)) is not None:
                embedded.append(inner)
            else:
                add_defects(message.defects, [mapi_defect("msg_part_unreadable")])
        for entry in embedded:
            self._read_embedded(message, entry, storage.codepage)
        self._read_recipients(message, storage)
        return message

    def _attachment(self, row: PropertyStorage) -> MapiAttachment:
        attachment = attachment_from_properties(row)
        data = row.binary_entry(0x3701)
        if data is not None and attachment.method in (ATTACH_NONE, ATTACH_BY_VALUE):
            attachment.size = data.size
            attachment.data = partial(self._reader.read_stream, data)
        return attachment

    def _read_embedded(self, message: MapiMessage, entry: CfbEntry, codepage: int | None) -> None:
        try:
            with self._budget.enter_depth():
                self._budget.consume_embedded()
                storage = PropertyStorage(self._reader, entry, _EMBEDDED_HEADER, self._budget)
                inner = self._message(storage, codepage)
                inner.depth = self._budget.depth
                message.embedded_messages.append(inner)
        except CompoundBudgetError as exc:
            code = "msg_embedded_limit_exceeded" if exc.limit in ("depth", "embedded") else "msg_budget_exceeded"
            add_defects(message.defects, [mapi_defect(code)])
        except MsgFormatError:
            add_defects(message.defects, [mapi_defect("msg_part_unreadable")])

    def _read_recipients(self, message: MapiMessage, storage: PropertyStorage) -> None:
        for entry in storage.rows(_RECIPIENT_RE):
            try:
                row = PropertyStorage(self._reader, entry, _ROW_HEADER, self._budget)
                row.codepage = storage.codepage
                text = _text_reader(row)
                message.recipients.append(MapiRecipient(
                    kind=row.number(0x0C15) or 0,
                    name=text(0x3001),
                    address_type=text(0x3002),
                    address=text(0x3003),
                    smtp_address=text(0x39FE),
                ))
            except CompoundBudgetError:
                # Part of a list would pass for all of it; the headers and display names are complete.
                message.recipients.clear()
                add_defects(message.defects, [mapi_defect("msg_budget_exceeded")])
                break
            except MsgFormatError:
                add_defects(message.defects, [mapi_defect("msg_part_unreadable")])


def _text_reader(storage: PropertyStorage) -> Callable[[int], str]:
    return lambda identifier: storage.text(identifier) or ""


def _embedded_count(parsed: ParsedEmail) -> int:
    return sum(1 + _embedded_count(inner) for inner in parsed.embedded_messages)


def read_msg_message(raw: bytes, budget: CompoundBudget) -> MapiMessage:
    """The message of a compound file, with every byte and part of it charged to ``budget``."""
    return _MessageReader(raw, budget).read_root()


def _leave_unread(
    message: MapiMessage, content_types: Collection[str], *, include_inline_data_uris: bool, include_calendar_parts: bool,
) -> None:
    """Empty each file that only a caller of all payloads would read, so that damage in it is not reported."""
    smime = _smime_candidate(message)
    for attachment in message.attachments:
        kind = _content_type(attachment)
        is_used = (
            kind in content_types or attachment is smime
            or (include_inline_data_uris and kind in EMBEDDABLE_INLINE_IMAGE_TYPES)
            or (include_calendar_parts and (
                kind in CALENDAR_TYPES or (attachment.filename or attachment.display_name).lower().endswith(".ics")
            ))
        )
        if not is_used and attachment.data is not None:
            attachment.data = b""
    for inner in message.embedded_messages:  # Their images and calendars are not read.
        _leave_unread(inner, content_types, include_inline_data_uris=False, include_calendar_parts=False)


def parse_msg_bytes(
    raw: bytes,
    *,
    source: str | Path,
    include_attachment_payloads: bool = True,
    include_inline_data_uris: bool = True,
    include_calendar_parts: bool = True,
    include_header_metadata: bool = False,
    clean_header_metadata: bool = False,
    attachment_payload_types: Collection[str] | None = None,
    _source_resolved: bool = False,
) -> ParsedEmail:
    """Parse the bytes of a ``.msg`` file into what ``parse_eml_bytes`` gives for an ``.eml`` file.

    ``source`` is provenance only: its contents are never read here. Raises
    ``MsgFormatError`` when the file or its outer message cannot be read or is
    over the limits. A damaged or refused attachment, attached message or
    recipient is left out with a warning. ``attachment_payload_types`` is that of
    ``parse_eml_bytes``.
    """
    if type(raw) is not bytes:
        raise TypeError("expected_msg_bytes")
    if len(raw) > MAX_COMPOUND_BYTES:
        raise CompoundBudgetError("bytes")
    source = Path(source)
    budget = CompoundBudget()
    message = read_msg_message(raw, budget)
    payload_types = None if include_attachment_payloads else attachment_payload_types
    if payload_types is not None:
        _leave_unread(
            message, payload_types, include_inline_data_uris=include_inline_data_uris,
            include_calendar_parts=include_calendar_parts,
        )
    parsed = mapi_to_parsed_email(
        message,
        source=source if _source_resolved else source.resolve(),
        include_attachment_payloads=include_attachment_payloads or payload_types is not None,
        include_inline_data_uris=include_inline_data_uris,
        include_calendar_parts=include_calendar_parts,
        include_header_metadata=include_header_metadata,
        clean_header_metadata=clean_header_metadata,
        budget=budget,
    )
    if payload_types is not None:
        # As in parse_eml_bytes: only these have a file, and nothing tells of the others.
        parsed.attachment_parts = [part for part in parsed.attachment_parts if part.content_type in payload_types]
        parsed._attachment_slot_kinds = []
    metadata: dict[str, Any] = {}
    if message.message_class:
        metadata["message_class"] = message.message_class
    if message.codepage is not None:
        metadata["codepage"] = message.codepage
    metadata["body_source"] = message.body_source
    if count := _embedded_count(parsed):
        metadata["embedded_message_count"] = count
    parsed.source_metadata = {"source_msg": metadata}
    return parsed
