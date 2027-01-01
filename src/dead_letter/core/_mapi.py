"""MAPI messages, whatever container they came in, as the pipeline's ``ParsedEmail``.

A container reader fills a ``MapiMessage``; ``mapi_to_parsed_email`` turns it
into what the MIME parser gives for an ``.eml`` file, so everything downstream is
shared. Written from the Microsoft Open Specifications only. Every property is
untrusted, and no path, link or object that a message names is ever followed.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.parser import BytesParser
from email.policy import default as _DEFAULT_POLICY
from email.utils import format_datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, Protocol

from dead_letter.core._cfb import CompoundBudget, CompoundBudgetError, MsgFormatError
from dead_letter.core.attachments import (
    _ATTACHMENT_EXTENSIONS,
    CALENDAR_TYPES,
    EMBEDDABLE_INLINE_IMAGE_TYPES,
    MAX_INLINE_IMAGE_BYTES,
    _sanitize_attachment_filename,
    collect_ambiguous_inline_cids,
    collect_attachment_names,
    collect_inline_cid_data_uris_with_skips,
    collect_inline_cid_map,
    decode_calendar_bytes,
    generated_attachment_name,
)
from dead_letter.core.calendar import MAX_CALENDAR_PARSE_BYTES
from dead_letter.core.charset_labels import MAIL_POLICY, bounding, decode_labelled
from dead_letter.core.header_parser import parse_date, parse_subject
from dead_letter.core.mime import _header_metadata, _part_charset, _wire_octets, parse_eml_bytes
from dead_letter.core.mime_selection import build_mime_model, select_body_candidate
from dead_letter.core.types import AttachmentPart, ParsedEmail, PartDefect

if TYPE_CHECKING:
    from dead_letter.core._tnef import TnefBody

MAX_TRANSPORT_HEADER_CHARS = 1024 * 1024
MAX_MESSAGE_CLASS_CHARS = 128

# PidTagAttachMethod ([MS-OXCMSG] 2.2.2.9). These are values, never bit flags.
ATTACH_NONE = 0
ATTACH_BY_VALUE = 1
ATTACH_BY_REFERENCE = frozenset({2, 3, 4, 7})  # File paths, and web links (7).
ATTACH_EMBEDDED_MESSAGE = 5
ATTACH_STORAGE = 6

_WARNINGS = {
    "msg_rtf_unreadable": (
        "The compressed RTF body is damaged or exceeds its size limit; the body comes from the other properties"
    ),
    "msg_external_reference_attachment": (
        "One or more attachments are only references to files outside the message; they were not opened or included"
    ),
    "msg_ole_attachment_skipped": "One or more embedded OLE objects were not read or included",
    "msg_embedded_limit_exceeded": (
        "One or more attached messages exceed the limits on their number or nesting depth and were not rendered"
    ),
    "msg_part_unreadable": (
        "One or more recipients, attachments or attached messages are damaged and were not included"
    ),
    "msg_budget_exceeded": (
        "The message exceeds the limits on its total size or number of parts; the parts over them were not included"
    ),
    "tnef_unreadable": (
        "One or more Outlook TNEF (winmail.dat) parts are damaged or not TNEF and were not read; "
        "when recoverable, the original is kept as an attachment"
    ),
    "tnef_budget_exceeded": (
        "One or more Outlook TNEF (winmail.dat) parts, or messages in them, exceed the limits on their size or "
        "number of parts and were not read; when recoverable, the original is kept as an attachment"
    ),
    "tnef_part_unreadable": (
        "Some properties, attachments or attached messages in an Outlook TNEF (winmail.dat) part are damaged and were "
        "not included; the original is kept as an attachment"
    ),
}

# ``part_id`` of the defects that an attached message passes on to the message around it.
MAPI_PART_IDS = frozenset({"msg", "tnef"})

BodySource = Literal["html", "rtf_html", "plain", "rtf_plain", "smime", "none"]


def mapi_defect(code: str) -> PartDefect:
    """The warning with this code. Its text is fixed: it never quotes input."""
    return PartDefect(part_id="tnef" if code.startswith("tnef_") else "msg", code=code, message=_WARNINGS[code], severity="warning")


def add_defects(defects: list[PartDefect], added: Iterable[PartDefect]) -> None:
    """Append each defect whose code is not listed yet: one warning covers all parts."""
    codes = {defect.code for defect in defects}
    for defect in added:
        if defect.code not in codes:
            codes.add(defect.code)
            defects.append(defect)


# --- Code pages and time ------------------------------------------------------

# Windows code page identifiers to Python codecs. UTF-7 is left out on purpose.
_CODECS = {
    437: "cp437", 737: "cp737", 775: "cp775", 850: "cp850", 852: "cp852", 855: "cp855", 857: "cp857",
    858: "cp858", 860: "cp860", 861: "cp861", 862: "cp862", 863: "cp863", 864: "cp864", 865: "cp865",
    866: "cp866", 869: "cp869", 874: "cp874", 932: "cp932", 936: "gb18030", 949: "cp949", 950: "cp950",
    1200: "utf-16-le", 1201: "utf-16-be", **{page: f"cp{page}" for page in range(1250, 1259)},
    1361: "johab", 10000: "mac-roman", 10006: "mac-greek", 10007: "mac-cyrillic", 10029: "mac-latin2",
    10081: "mac-turkish", 20127: "ascii", 20866: "koi8-r", 20932: "euc_jp", 20936: "gb2312", 21866: "koi8-u",
    **{28590 + part: f"iso8859-{part}" for part in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16)},
    38598: "iso8859-8", 50220: "iso2022_jp_ext", 50221: "iso2022_jp_ext", 50222: "iso2022_jp_ext",
    50225: "iso2022_kr", 51932: "euc_jp", 51936: "gb18030", 51949: "euc_kr", 52936: "hz", 54936: "gb18030",
    65001: "utf-8",
}


def codepage_codec(codepage: int | None) -> str | None:
    """The Python codec of a Windows code page, or None when it is not known."""
    return None if codepage is None else _CODECS.get(codepage)


def decode_codepage(data: bytes, codepage: int | None) -> str:
    """Decode text in a Windows code page; an unknown one reads as Windows-1252."""
    return data.decode(codepage_codec(codepage) or "cp1252", "replace")


_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)
_TICKS_PER_SECOND = 10_000_000


def filetime_to_iso(value: int) -> str | None:
    """A FILETIME (100 ns ticks since 1601, UTC) in ISO 8601, or None outside years 1 to 9999."""
    moment = _filetime(value)
    return None if moment is None else moment.isoformat()


def _filetime(value: int) -> datetime | None:
    if not 0 <= value < 1 << 64:
        return None
    try:
        return _FILETIME_EPOCH + timedelta(microseconds=value // 10)
    except OverflowError:
        return None


# --- The message as read from its container -----------------------------------


@dataclass(slots=True)
class MapiRecipient:
    """One row of the recipient table. ``kind`` is 1 for To, 2 for Cc and 3 for Bcc."""

    kind: int = 1
    name: str = ""
    address_type: str = ""
    address: str = ""
    smtp_address: str = ""


@dataclass(slots=True)
class MapiAttachment:
    """One row of the attachment table.

    ``data`` can be a function that reads the bytes, so a container reader
    charges only what is used. It raises ``MsgFormatError``. ``is_container`` marks
    a TNEF container, whose file is never removed with an image that names it.
    """

    method: int = ATTACH_BY_VALUE
    filename: str = ""
    display_name: str = ""
    extension: str = ""
    content_type: str = ""
    content_id: str = ""
    hidden: bool = False
    size: int = 0
    data: bytes | Callable[[], bytes] | None = None
    is_container: bool = False

    def read(self) -> bytes:
        if self.data is None:
            raise MsgFormatError("msg_invalid_format")
        return self.data if isinstance(self.data, bytes) else self.data()


@dataclass(slots=True)
class MapiMessage:
    """Decoded properties of one message.

    ``embedded_messages`` holds the messages of its attachments, already read
    within the limits. ``rtf_compressed`` can be a function that reads the bytes,
    like the ``data`` of an attachment. ``resolve_body`` replaces the body fields
    with the text that is shown and sets ``body_source``.

    ``depth`` is how deep an attached message was found, with the TNEF containers
    around it, which are gone once their contents are put together. ``tnef_bodies``
    holds bodies among which only the conversion options can choose: they are used
    when the message shows none of its own.
    """

    message_class: str = ""
    codepage: int | None = None
    internet_codepage: int | None = None
    subject: str = ""
    sender_name: str = ""
    sender_address_type: str = ""
    sender_address: str = ""
    sender_smtp_address: str = ""
    representing_name: str = ""
    representing_address_type: str = ""
    representing_address: str = ""
    representing_smtp_address: str = ""
    submit_time: int | None = None
    delivery_time: int | None = None
    message_id: str = ""
    in_reply_to: str = ""
    references: str = ""
    display_to: str = ""
    display_cc: str = ""
    display_bcc: str = ""
    transport_headers: str = ""
    html_body: bytes | str | None = None
    text_body: str | None = None
    rtf_compressed: bytes | Callable[[], bytes] | None = None
    recipients: list[MapiRecipient] = field(default_factory=list)
    attachments: list[MapiAttachment] = field(default_factory=list)
    embedded_messages: list[MapiMessage] = field(default_factory=list)
    defects: list[PartDefect] = field(default_factory=list)
    body_source: BodySource = "none"
    body_resolved: bool = False
    depth: int | None = None
    tnef_bodies: list[TnefBody] = field(default_factory=list)


class MapiProperties(Protocol):
    """The properties of a message or an attachment, as its container reader gives them."""

    def text(self, identifier: int) -> str | None: ...

    def number(self, identifier: int) -> int | None: ...

    def time(self, identifier: int) -> int | None: ...


def text_codepage(*codepages: int | None) -> int | None:
    """The first code page that is known and can be that of 8-bit text."""
    return next((
        page for page in codepages if page not in (1200, 1201) and codepage_codec(page) is not None
    ), None)


def message_from_properties(
    properties: MapiProperties, *, codepage: int | None, internet_codepage: int | None,
) -> MapiMessage:
    """A message with the properties its headers come from; the rest is left to the container reader."""
    def text(identifier: int) -> str:
        return properties.text(identifier) or ""

    return MapiMessage(
        message_class=text(0x001A).strip()[:MAX_MESSAGE_CLASS_CHARS],
        codepage=codepage,
        internet_codepage=internet_codepage,
        subject=text(0x0037),
        sender_name=text(0x0C1A),
        sender_address_type=text(0x0C1E),
        sender_address=text(0x0C1F),
        sender_smtp_address=text(0x5D01),
        representing_name=text(0x0042),
        representing_address_type=text(0x0064),
        representing_address=text(0x0065),
        representing_smtp_address=text(0x5D02),
        submit_time=properties.time(0x0039),
        delivery_time=properties.time(0x0E06),
        message_id=text(0x1035),
        in_reply_to=text(0x1042),
        references=text(0x1039),
        display_to=text(0x0E04),
        display_cc=text(0x0E03),
        display_bcc=text(0x0E02),
        transport_headers=text(0x007D),
    )


def attachment_from_properties(properties: MapiProperties) -> MapiAttachment:
    """An attachment without its data, which the container reader adds."""
    def text(identifier: int) -> str:
        return properties.text(identifier) or ""

    method = properties.number(0x3705)
    return MapiAttachment(
        method=ATTACH_NONE if method is None else method,
        filename=text(0x3707) or text(0x3704),
        display_name=text(0x3001),
        extension=text(0x3703),
        content_type=text(0x370E),
        content_id=text(0x3712),
        hidden=bool(properties.number(0x7FFE)),
    )


# --- Headers ------------------------------------------------------------------

_LINE_RE = re.compile(r"[\x00\t-\r\x85\u2028\u2029]+")
_ADDRESS_RE = re.compile(r"[^\s@<>()\x00-\x1f]+@[^\s@<>()\x00-\x1f]+")
_NAME_SPECIALS_RE = re.compile(r'[()<>@,;:\\"\[\]]')
_HEADER_NAME_RE = re.compile(r"[!-9;-~]{1,100}")
# Outlook can put this line before the first header.
_TRANSPORT_PREAMBLE_RE = re.compile(r"Microsoft Mail Internet Headers[^\r\n]*[\r\n]+", re.IGNORECASE)
_SUBJECT_PREFIX_MARK = "\x01"


@dataclass(slots=True)
class _Headers:
    values: dict[str, str]
    sender: str
    subject: str
    date: str | None

    def wire(self) -> bytes:
        """The headers as an RFC 5322 block, with text beyond ASCII as UTF-8."""
        return b"".join(
            f"{name}: {value}\r\n".encode("utf-8", "replace") for name, value in self.values.items() if value
        )


def _one_line(text: str) -> str:
    """Header text without line breaks, so that no value can add a header."""
    return _LINE_RE.sub(" ", text).strip()


def _smtp_address(*candidates: tuple[str, str]) -> str:
    """The first ``(address type, address)`` that is an SMTP address; never an X.500 name."""
    for address_type, address in candidates:
        address = address.strip()
        if address[:5].upper() == "SMTP:":
            address = address[5:]
        if address_type.strip().upper() != "EX" and _ADDRESS_RE.fullmatch(address):
            return address
    return ""


def _mailbox(name: str, address: str) -> str:
    name = _one_line(name)
    if not address or not name or name == address:
        return address or name
    if _NAME_SPECIALS_RE.search(name):
        name = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{name} <{address}>"


def _transport_message(text: str) -> Message:
    text = text[:MAX_TRANSPORT_HEADER_CHARS].lstrip()
    if (preamble := _TRANSPORT_PREAMBLE_RE.match(text)) is not None:
        text = text[preamble.end():]
    return BytesParser(policy=MAIL_POLICY).parsebytes(text.encode("utf-8", "replace"), headersonly=True)


def _transport_values(message: Message) -> dict[str, str]:
    """Decoded transport headers, except those that describe the MIME body the message no longer has."""
    copies: dict[str, tuple[str, list[str]]] = {}
    for name, value in message.raw_items():
        key = name.lower()
        if _HEADER_NAME_RE.fullmatch(name) and not key.startswith("content-") and key != "mime-version":
            copies.setdefault(key, (name, []))[1].append(_one_line(parse_subject(_wire_octets(value))))
    return {name: ", ".join(value for value in values if value) for name, values in copies.values()}


def _sender(msg: MapiMessage, transport: Message) -> tuple[str, str]:
    """The sender's ``(name, address)``: MAPI SMTP address, transport ``From``, then any name."""
    identities = (
        (msg.sender_name, msg.sender_address_type, msg.sender_address, msg.sender_smtp_address),
        (
            msg.representing_name, msg.representing_address_type, msg.representing_address,
            msg.representing_smtp_address,
        ),
    )
    for name, _kind, _address, smtp in identities:
        if found := _smtp_address(("SMTP", smtp)):
            return name, found
    for name, kind, address, _smtp in identities:
        if found := _smtp_address((kind, address)):
            return name, found
    if msg.transport_headers:
        for entry in _header_metadata(transport, strip_hidden_text=False)["from"]:
            if entry["address"]:
                return entry["name"], entry["address"]
    for name, _kind, address, _smtp in identities:
        if text := _one_line(name) or _one_line(address):
            return text, ""
    return "", ""


def _utc_seconds(date: str | None) -> datetime | None:
    """An ISO 8601 date with an offset as a time property gives it; None outside years 1 to 9999."""
    if date is None:
        return None
    try:
        return datetime.fromisoformat(date).astimezone(UTC).replace(microsecond=0)
    except (ValueError, OverflowError):
        return None


def _resolve_headers(msg: MapiMessage) -> _Headers:
    """Headers in which every MAPI property replaces the transport header of that name."""
    transport = _transport_message(msg.transport_headers)
    from_transport = _transport_values(transport)
    fallback = {name.lower(): value for name, value in from_transport.items()}
    sender_name, sender_address = _sender(msg, transport)

    subject = msg.subject
    if subject.startswith(_SUBJECT_PREFIX_MARK):
        subject = subject[2:]  # The mark and the length of the "RE: " prefix.
    subject = _one_line(subject) or fallback.get("subject", "")

    date: str | None = None
    date_header = ""
    for ticks in (msg.submit_time, msg.delivery_time):
        # Zero is how writers say "no time". Mail dates are in whole seconds.
        moment = _filetime(ticks - ticks % _TICKS_PER_SECOND) if ticks else None
        if moment is not None:
            date, date_header = moment.isoformat(), format_datetime(moment)
            break
    else:
        date_header = fallback.get("date", "")
        if (moment := _utc_seconds(parse_date(date_header))) is not None:
            date, date_header = moment.isoformat(), format_datetime(moment)

    values = {"From": _mailbox(sender_name, sender_address)}
    for kind, name, display in ((1, "To", msg.display_to), (2, "Cc", msg.display_cc), (3, "Bcc", msg.display_bcc)):
        listed = ", ".join(
            mailbox for recipient in msg.recipients
            # The high bits are delivery flags.
            if recipient.kind & 0xF == kind and (mailbox := _mailbox(
                recipient.name or recipient.address,
                _smtp_address(("SMTP", recipient.smtp_address), (recipient.address_type, recipient.address)),
            ))
        )
        values[name] = listed or fallback.get(name.lower(), "") or _one_line(display)
    values |= {
        "Subject": subject,
        "Date": date_header,
        "Message-ID": _one_line(msg.message_id) or fallback.get("message-id", ""),
        "In-Reply-To": _one_line(msg.in_reply_to) or fallback.get("in-reply-to", ""),
        "References": _one_line(msg.references) or fallback.get("references", ""),
    }
    values = {name: value for name, value in values.items() if value}
    resolved = {name.lower() for name in values}
    values |= {name: value for name, value in from_transport.items() if name.lower() not in resolved}
    return _Headers(values, sender_address or _one_line(sender_name) or "unknown", subject, date)


# --- Body ---------------------------------------------------------------------

_META_CHARSET_RE = re.compile(rb"<meta\b[^>]{0,512}?\bcharset\s{0,8}=\s{0,8}[\"']?\s{0,8}([A-Za-z0-9_.:-]{1,40})", re.IGNORECASE)
_META_SCAN_BYTES = 4_096


def _decode_html(data: bytes, codepage: int | None, string_codepage: int | None) -> str:
    """Decode ``PidTagHtml``: byte order mark, its code page, ``<meta>`` charset, UTF-8, code page of other text."""
    for mark, codec in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if data.startswith(mark):
            payload = data[len(mark):]
            return "" if not payload.strip(b"\x00") else payload.decode(codec, "replace")
    if not data.strip(b"\x00"):
        return ""
    # Writers declare US-ASCII for anything, so it says nothing about other bytes.
    if codepage_codec(codepage) is not None and (codepage != 20127 or data.isascii()):
        return decode_codepage(data, codepage)
    declared = _META_CHARSET_RE.search(data, 0, _META_SCAN_BYTES)
    if declared is not None:
        return decode_labelled(data, declared[1].decode("ascii"))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return decode_codepage(data, string_codepage)


def _unix_lines(text: str) -> str:
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


# White space, a no-break space included, control characters and the marks that show nothing.
_VISIBLE_RE = re.compile("[^\\s\x00-\x1f\x7f-\x9f\u200b\u2060\ufeff]")


def _visible(body: str | None) -> str:
    """``body``, or "" if nothing in it shows: the one test for whether a message has that body."""
    return body if body and _VISIBLE_RE.search(body) else ""


def resolve_body(msg: MapiMessage, budget: CompoundBudget) -> None:
    """Decode the bodies and choose one, reading the RTF only when there is no HTML.

    Sets ``html_body`` and ``text_body`` to text, "" for one the message does not
    have, and ``body_source``. A second call does nothing, so a container reader
    can settle the body before it spends the limits on other parts.
    """
    if msg.body_resolved:
        return
    msg.body_resolved = True
    text = _visible(_unix_lines(msg.text_body or ""))
    html = msg.html_body or ""
    if isinstance(html, bytes):
        html = _decode_html(html, msg.internet_codepage, msg.codepage)
    html = _visible(_unix_lines(html))
    msg.body_source = "html" if html else "plain" if text else "none"
    if not html and msg.rtf_compressed:
        from dead_letter.core._rtf import RtfFormatError, decompress_rtf, extract_rtf_body  # It imports this module.

        try:
            packet = msg.rtf_compressed if isinstance(msg.rtf_compressed, bytes) else msg.rtf_compressed()
            if packet:  # An empty property is none.
                result = extract_rtf_body(
                    decompress_rtf(packet, budget=budget),
                    default_codepage=msg.codepage or msg.internet_codepage or 1252, budget=budget,
                )
                if rtf_html := _visible(result.html):
                    html, msg.body_source = rtf_html, "rtf_html"
                elif not text and (rtf_text := _visible(result.text)):
                    text, msg.body_source = rtf_text, "rtf_plain"
        except (RtfFormatError, MsgFormatError):
            add_defects(msg.defects, [mapi_defect("msg_rtf_unreadable")])
    msg.rtf_compressed = None
    msg.text_body, msg.html_body = text, html


# --- Attachments --------------------------------------------------------------

_CONTENT_TYPE_RE = re.compile(r"[a-z0-9!#$&^_.+-]{1,100}/[a-z0-9!#$&^_.+-]{1,100}")
_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9]{1,10}")
_MAX_CONTENT_ID_CHARS = 2_000
_TYPES_BY_EXTENSION = {
    ".jpeg": "image/jpeg", ".tiff": "image/tiff", ".htm": "text/html", ".eml": "message/rfc822",
    ".p7m": "application/pkcs7-mime", ".p7s": "application/pkcs7-signature",
    **{extension: kind for kind, extension in _ATTACHMENT_EXTENSIONS.items()},
    ".ics": "text/calendar", ".rtf": "application/rtf", ".vcf": "text/vcard",
}


@dataclass(slots=True)
class _Attachments:
    """The attachment lists of one message, in the shape the MIME helpers read and give."""

    names: list[str] = field(default_factory=list)
    metadata_only: list[str] = field(default_factory=list)  # Those of ``names`` that never had bytes.
    slot_kinds: list[str] = field(default_factory=list)  # Parallel to ``names`` when payloads are loaded: part/meta/damaged.
    parts: list[AttachmentPart] = field(default_factory=list)
    calendars: list[str] = field(default_factory=list)
    oversized_calendars: int = 0
    cid_files: dict[str, str] = field(default_factory=dict)
    cid_data_uris: dict[str, str] = field(default_factory=dict)
    cid_skips: dict[str, str] = field(default_factory=dict)
    ambiguous_cids: frozenset[str] = frozenset()
    protected_cids: set[str] = field(default_factory=set)


def _declared_type(attachment: MapiAttachment) -> str:
    declared = attachment.content_type.partition(";")[0].strip().lower()
    return declared if _CONTENT_TYPE_RE.fullmatch(declared) else ""


def _declared_charset(attachment: MapiAttachment) -> str:
    """The ``charset`` of the whole ``PidTagAttachMimeTag``, read as in a MIME part; UTF-8 without one."""
    header = f"Content-Type: {_one_line(attachment.content_type)}\r\n\r\n".encode("utf-8", "replace")
    return _part_charset(BytesParser(policy=MAIL_POLICY).parsebytes(header, headersonly=True)) or "utf-8"


def _content_type(attachment: MapiAttachment) -> str:
    if declared := _declared_type(attachment):
        return declared
    suffix = PurePosixPath(attachment.filename).suffix.lower() or attachment.extension.strip().lower()
    return _TYPES_BY_EXTENSION.get(suffix, "application/octet-stream")


def _collect_attachments(
    msg: MapiMessage, *, include_payloads: bool, include_data_uris: bool, include_calendars: bool,
    defects: list[PartDefect],
) -> _Attachments:
    """List the attachments, and read only those whose bytes the caller uses."""
    entries: list[dict[str, str]] = []
    payloads: dict[int, bytes] = {}  # By id() of the entry, as the data URI helper reads them.
    sizes: dict[int, tuple[MapiAttachment, int]] = {}
    found = _Attachments()

    def read(entry: dict[str, str], attachment: MapiAttachment) -> bytes | None:
        known = payloads.get(id(entry))
        if known is not None:
            return known
        try:
            payloads[id(entry)] = data = attachment.read()
            return data
        except CompoundBudgetError:
            add_defects(defects, [mapi_defect("msg_budget_exceeded")])
        except MsgFormatError:
            add_defects(defects, [mapi_defect("msg_part_unreadable")])
        return None

    for index, attachment in enumerate(msg.attachments, start=1):
        method = attachment.method
        if method == ATTACH_EMBEDDED_MESSAGE:
            continue  # In ``msg.embedded_messages``.
        filename = _sanitize_attachment_filename(attachment.filename)
        if method in ATTACH_BY_REFERENCE or method == ATTACH_STORAGE:
            # Only the name is used: the path, link or object it stands for is never touched.
            code = "msg_ole_attachment_skipped" if method == ATTACH_STORAGE else "msg_external_reference_attachment"
            add_defects(defects, [mapi_defect(code)])
            filename = filename or _sanitize_attachment_filename(attachment.display_name)
            entries.append({"filename": filename})
            if filename:
                found.metadata_only.append(filename)
                if include_payloads:
                    found.slot_kinds.append("meta")
            continue
        if method not in (ATTACH_NONE, ATTACH_BY_VALUE) or attachment.data is None:
            add_defects(defects, [mapi_defect("msg_part_unreadable")])
            entries.append({"filename": filename})
            if filename and include_payloads:
                found.slot_kinds.append("damaged")
            continue
        content_type = _content_type(attachment)
        content_id = _one_line(attachment.content_id).strip("<> ")
        if len(content_id) > _MAX_CONTENT_ID_CHARS:
            content_id = ""
        disposition = "inline" if content_id and attachment.hidden else "attachment"
        filename = filename or _sanitize_attachment_filename(attachment.display_name)
        if not filename:
            filename = generated_attachment_name(index, content_type, disposition, content_id)
            if filename.endswith(".bin") and _EXTENSION_RE.fullmatch(attachment.extension):
                filename = filename.removesuffix(".bin") + attachment.extension
        entry = {
            "filename": filename, "mail_content_type": content_type, "content-id": content_id,
            "content-disposition": disposition, "content_transfer_encoding": "base64",
        }
        entries.append(entry)
        sizes[id(entry)] = attachment, attachment.size
        if attachment.is_container and content_id:
            found.protected_cids.add(content_id)

        if include_payloads:
            if (data := read(entry, attachment)) is not None:
                found.parts.append(AttachmentPart(
                    filename=filename, content_type=content_type, payload=data, content_id=content_id or None,
                    disposition=disposition,
                ))
                found.slot_kinds.append("part")
            else:
                found.slot_kinds.append("damaged")
        # A file that is a calendar only by its name must also look like one.
        is_calendar = _declared_type(attachment) in CALENDAR_TYPES
        if include_calendars and (is_calendar or filename.lower().endswith(".ics")):
            if attachment.size > MAX_CALENDAR_PARSE_BYTES:
                found.oversized_calendars += 1
            elif (data := read(entry, attachment)) is not None and (
                is_calendar or b"BEGIN:VCALENDAR" in data.upper()
            ):
                if len(data) > MAX_CALENDAR_PARSE_BYTES:
                    found.oversized_calendars += 1
                elif data:
                    found.calendars.append(decode_calendar_bytes(data, _declared_charset(attachment)))

    found.names = collect_attachment_names(entries)
    found.cid_files = collect_inline_cid_map(entries)
    found.ambiguous_cids = collect_ambiguous_inline_cids(entries)
    if include_data_uris:
        oversized: list[str] = []
        embeddable: list[dict[str, str]] = []
        for entry in entries:
            content_id = entry.get("content-id")
            if not content_id or id(entry) not in sizes:
                continue
            embeddable.append(entry)
            if entry["mail_content_type"] not in EMBEDDABLE_INLINE_IMAGE_TYPES or content_id in found.ambiguous_cids:
                continue
            attachment, size = sizes[id(entry)]
            if size > MAX_INLINE_IMAGE_BYTES:
                oversized.append(content_id)
            else:
                read(entry, attachment)
        found.cid_data_uris, found.cid_skips = collect_inline_cid_data_uris_with_skips(
            embeddable, decoded_payloads=payloads,
        )
        for content_id in oversized:
            if content_id not in found.cid_data_uris:
                found.cid_skips[content_id] = "size_limit_exceeded"
    return found


# --- S/MIME -------------------------------------------------------------------

_SMIME_TYPES = frozenset({"application/pkcs7-mime", "application/x-pkcs7-mime"})
_ENTITY_HEADER_BYTES = 65_536
_BLANK_LINE_RE = re.compile(rb"\r?\n\r?\n")
_ENTITY_FIELD_RE = re.compile(rb"^([!-9;-~]{1,70}):([^\n]*(?:\n[ \t][^\n]*)*)", re.MULTILINE)
_BARE_CR_RE = re.compile(rb"\r(?!\n)")


def _smime_candidate(msg: MapiMessage) -> MapiAttachment | None:
    """The single S/MIME attachment of a message without an eagerly resolved MAPI body."""
    if not msg.message_class.strip().upper().startswith("IPM.NOTE.SMIME") or msg.body_source != "none":
        return None
    if len(msg.attachments) != 1 or msg.embedded_messages:
        return None
    attachment = msg.attachments[0]
    content_type = _content_type(attachment)
    is_smime = content_type in _SMIME_TYPES or content_type == "multipart/signed"
    is_smime = is_smime or attachment.filename.strip().lower().endswith(".p7m")
    if attachment.method != ATTACH_BY_VALUE or attachment.data is None or not is_smime:
        return None
    return attachment


def _smime_attachment(msg: MapiMessage) -> MapiAttachment | None:
    """The only attachment of a signed or encrypted message that has no readable MAPI body."""
    attachment = _smime_candidate(msg)
    if attachment is None:
        return None
    return None if any(True for body in msg.tnef_bodies for _candidate in body.candidates()) else attachment


def _smime_entity(data: bytes, content_type: str) -> bytes:
    """The MIME entity of an S/MIME attachment: itself for clear-signed mail, else the CMS object in base64."""
    return _mime_entity(data) or _cms_entity(data, content_type)


def _mime_entity(data: bytes) -> bytes | None:
    """``data`` if it is a multipart or CMS entity that starts with its MIME fields, else None.

    Only its ``Content-*`` fields are kept: the message headers are those of the
    MAPI properties, whatever other fields the sender put among them.
    """
    head = data[:_ENTITY_HEADER_BYTES].lstrip()
    start = min(len(data), _ENTITY_HEADER_BYTES) - len(head)
    blank = _BLANK_LINE_RE.search(head)
    first = _ENTITY_FIELD_RE.match(head)
    if blank is None or first is None or not _is_mime_field(first[1]):
        return None
    fields = [
        # The parser would end the field at a bare CR, and read a header of the message after it.
        (name, _BARE_CR_RE.sub(b" ", value.rstrip(b"\r")))
        for name, value in _ENTITY_FIELD_RE.findall(head[:blank.start()]) if name.lower().startswith(b"content-")
    ]
    sanitized_headers = b"".join(b"%s:%s\r\n" % field_ for field_ in fields)
    header = BytesParser(policy=bounding(_DEFAULT_POLICY)).parsebytes(
        sanitized_headers + b"\r\n", headersonly=True,
    ).get("Content-Type")
    media_type = str(getattr(header, "content_type", "") or "").lower()
    if not media_type.startswith("multipart/") and media_type not in _SMIME_TYPES:
        return None
    return sanitized_headers + b"\r\n" + data[start + blank.end():]


def _is_mime_field(name: bytes) -> bool:
    return name.lower() == b"mime-version" or name.lower().startswith(b"content-")


def _cms_entity(data: bytes, content_type: str) -> bytes:
    """A MIME entity that holds ``data`` as an attachment in base64."""
    if content_type not in _SMIME_TYPES:
        content_type = "application/pkcs7-mime"
    return (
        f'Content-Type: {content_type}; name="smime.p7m"\r\nContent-Transfer-Encoding: base64\r\n'
        'Content-Disposition: attachment; filename="smime.p7m"\r\n\r\n'
    ).encode("ascii") + base64.encodebytes(data)


# --- Conversion ---------------------------------------------------------------


def mapi_to_parsed_email(
    msg: MapiMessage,
    *,
    source: Path,
    include_attachment_payloads: bool,
    include_inline_data_uris: bool,
    include_calendar_parts: bool,
    include_header_metadata: bool = False,
    clean_header_metadata: bool = False,
    budget: CompoundBudget,
) -> ParsedEmail:
    """Build the ``ParsedEmail`` of a message and of the messages embedded in it.

    ``source`` is a label: it is kept as given and never looked up. A part that
    is damaged or over a limit of ``budget`` is left out with a warning.
    Files of an embedded message become attachments of the outer one, as they
    do for a forwarded message in an ``.eml`` file.
    """
    resolve_body(msg, budget)
    text, html = msg.text_body or "", msg.html_body or ""
    assert isinstance(html, str)  # Decoded above.
    defects: list[PartDefect] = []
    add_defects(defects, msg.defects)
    headers = _resolve_headers(msg)

    def admit_embedded(depth: int) -> bool:
        """Count a message attached to the MIME message of an S/MIME attachment like one of the container."""
        try:
            if depth > budget.max_depth:
                raise CompoundBudgetError("depth")
            budget.consume_embedded()
        except CompoundBudgetError:
            add_defects(defects, [mapi_defect("msg_embedded_limit_exceeded")])
            return False
        return True

    def parse_smime_attachment(target: MapiAttachment, *, at_depth: int) -> ParsedEmail | None:
        try:
            entity = _smime_entity(target.read(), _content_type(target))
        except MsgFormatError:
            return None
        prev_depth = budget.depth
        budget.depth = at_depth
        try:
            parsed = parse_eml_bytes(
                headers.wire() + b"MIME-Version: 1.0\r\n" + entity,
                source=source,
                include_attachment_payloads=include_attachment_payloads,
                include_inline_data_uris=include_inline_data_uris,
                include_calendar_parts=include_calendar_parts,
                include_header_metadata=include_header_metadata,
                clean_header_metadata=clean_header_metadata,
                _embedded_depth=at_depth,
                _admit_embedded=admit_embedded,
                _container_budget=budget,
                _source_resolved=True,
            )
        finally:
            budget.depth = prev_depth
        msg.body_source = "smime"
        for body in msg.tnef_bodies:  # Read above, and not passed on.
            add_defects(defects, body.defects)
        parsed.subject, parsed.sender, parsed.date = headers.subject, headers.sender, headers.date
        parsed.headers = headers.values
        parsed.defects = [*defects, *parsed.defects]
        return parsed

    smime = _smime_attachment(msg)
    if smime is not None and (smime_parsed := parse_smime_attachment(smime, at_depth=budget.depth)) is not None:
        return smime_parsed

    deferred_smime_attachment = _smime_candidate(msg) if smime is None and msg.tnef_bodies else None
    deferred_smime_depth = budget.depth
    deferred_smime_fallback = (
        (lambda att=deferred_smime_attachment, depth=deferred_smime_depth: parse_smime_attachment(att, at_depth=depth))
        if deferred_smime_attachment is not None
        else None
    )

    found = _collect_attachments(
        msg,
        include_payloads=include_attachment_payloads,
        include_data_uris=include_inline_data_uris,
        include_calendars=include_calendar_parts,
        defects=defects,
    )
    embedded: list[ParsedEmail] = []
    for child in msg.embedded_messages:
        try:
            with budget.enter_depth() if child.depth is None else budget.at_depth(child.depth):
                inner = mapi_to_parsed_email(
                    child,
                    source=source,
                    include_attachment_payloads=include_attachment_payloads,
                    include_inline_data_uris=False,
                    include_calendar_parts=False,
                    budget=budget,
                )
        except CompoundBudgetError:  # Only from the depth: each message deals with its own parts.
            add_defects(defects, [mapi_defect("msg_embedded_limit_exceeded")])
            continue
        except (ValueError, RuntimeError):
            add_defects(defects, [mapi_defect("msg_part_unreadable")])
            continue
        add_defects(defects, (defect for defect in inner.defects if defect.part_id in MAPI_PART_IDS))
        for part in inner.attachment_parts:
            part.from_attached_message = True
            part.embedded_depth += 1
        found.names += inner.attachments
        found.metadata_only += inner.metadata_only_attachments
        found.slot_kinds += inner._attachment_slot_kinds
        found.parts += inner.attachment_parts
        inner.attachment_parts = []
        embedded.append(inner)

    model = build_mime_model(text_body=text, html_bodies=[html] if html else [], defects=defects)
    selected = select_body_candidate(model) if model.body_candidates else None
    return ParsedEmail(
        source=source,
        subject=headers.subject,
        sender=headers.sender,
        date=headers.date,
        text_body=text,
        html_body=selected.content if selected is not None and selected.kind == "html" else None,
        headers=headers.values,
        attachments=found.names,
        attachment_parts=found.parts,
        metadata_only_attachments=found.metadata_only,
        _attachment_slot_kinds=found.slot_kinds,
        inline_cid_to_filename=found.cid_files,
        inline_cid_to_data_uri=found.cid_data_uris,
        calendar_parts=found.calendars,
        oversized_calendar_parts=found.oversized_calendars,
        body_candidates=model.body_candidates,
        selected_body_kind=None if selected is None else selected.kind,
        defects=defects,
        embedded_messages=embedded,
        inline_cid_skip_reasons=found.cid_skips,
        ambiguous_inline_cids=found.ambiguous_cids,
        protected_cids=frozenset(found.protected_cids),
        tnef_bodies=msg.tnef_bodies,
        _tnef_smime_fallback=deferred_smime_fallback,
        raw_header_metadata=(
            _header_metadata(
                BytesParser(policy=MAIL_POLICY).parsebytes(headers.wire(), headersonly=True),
                strip_hidden_text=clean_header_metadata,
            )
            if include_header_metadata else None
        ),
        _source_resolved=True,
    )
