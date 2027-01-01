r"""Bounded compressed-RTF decompression and RTF body extraction.

Written from [MS-OXRTFCP], [MS-OXRTFEX] and the RTF 1.9.1 specification only.
Bytes in, text out. The input is untrusted: output is charged to a
``CompoundBudget``, group nesting is bounded, and both passes read each input
byte once.
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from typing import Literal

from dead_letter.core._cfb import CompoundBudget
from dead_letter.core._mapi import codepage_codec, decode_codepage

MAX_RTF_GROUP_DEPTH = 256

_HEADER_BYTES = 16
_UNCOMPRESSED = 0x414C454D  # b"MELA"
_COMPRESSED = 0x75465A4C  # b"LZFu"
_DICTIONARY_MASK = 0xFFF
# [MS-OXRTFCP] 2.1.2.1: what the 4096-byte dictionary holds before the first byte.
RTF_DICTIONARY = (
    rb"{\rtf1\ansi\mac\deff0\deftab720{\fonttbl;}{\f0\fnil \froman \fswiss \fmodern \fscript \fdecor "
    rb"MS Sans SerifSymbolArialTimes New RomanCourier{\colortbl\red0\green0\blue0"
    b"\r\n"
    rb"\par \pard\plain\f0\fs20\b\i\u\tab\tx"
)
# A run of 17 bytes takes one flag bit and two bytes, so output is under 8 times its input.
_MAX_EXPANSION = 8


class RtfFormatError(ValueError):
    """RTF that cannot be decompressed or read. The text is fixed: it never quotes input."""

    def __init__(self) -> None:
        super().__init__("The compressed RTF body is damaged or uses an unknown format")


def rtf_crc32(data: bytes | memoryview) -> int:
    """The checksum of [MS-OXRTFCP] 2.1.3.2: CRC-32 that starts at 0 and is not inverted."""
    # zlib inverts the register before and after; undo both.
    return zlib.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF


def decompress_rtf(data: bytes, *, budget: CompoundBudget) -> bytes:
    """The RTF held by a ``PidTagRtfCompressed`` value.

    Raises ``RtfFormatError`` for damaged input and ``CompoundBudgetError``
    for output over the limits; the declared size is checked before any output
    exists, and the output is never allowed to grow past it.
    """
    if len(data) < _HEADER_BYTES:
        raise RtfFormatError
    compressed_size, raw_size, kind, checksum = struct.unpack_from("<4I", data)
    end = compressed_size + 4  # The size does not count its own field.
    if end < _HEADER_BYTES or end > len(data):
        raise RtfFormatError
    if kind == _UNCOMPRESSED:
        if raw_size > end - _HEADER_BYTES:
            raise RtfFormatError
        budget.consume_rtf(raw_size)
        return data[_HEADER_BYTES : _HEADER_BYTES + raw_size]
    if kind != _COMPRESSED:
        raise RtfFormatError
    contents = data[_HEADER_BYTES:end]
    if raw_size > len(contents) * _MAX_EXPANSION or rtf_crc32(contents) != checksum:
        raise RtfFormatError
    budget.consume_rtf(raw_size)
    return _decompress(contents, raw_size)


def _decompress(contents: bytes, raw_size: int) -> bytes:
    # The output with the preset dictionary before it. A dictionary offset names
    # the latest position with that value modulo 4096, so no ring buffer is needed.
    output = bytearray(RTF_DICTIONARY)
    limit = len(RTF_DICTIONARY) + raw_size
    size = len(contents)
    position = 0
    while position < size:
        flags = contents[position]
        position += 1
        if not flags and position + 8 <= size:
            output += contents[position : position + 8]
            position += 8
            if len(output) > limit:
                raise RtfFormatError
            continue
        for _ in range(8):
            if flags & 1:
                if position + 2 > size:
                    raise RtfFormatError
                reference = contents[position] << 8 | contents[position + 1]
                position += 2
                written = len(output)
                distance = (written - (reference >> 4)) & _DICTIONARY_MASK
                if not distance:
                    if written != limit:  # Cut short, with a checksum made to match.
                        raise RtfFormatError
                    return bytes(output[len(RTF_DICTIONARY):])
                length = (reference & 0xF) + 2
                start = written - distance
                # A start before the preset text was never written.
                if start < 0 or written + length > limit:
                    raise RtfFormatError
                if length <= distance:
                    output += output[start : start + length]
                else:  # The run repeats bytes it has just written.
                    output += (output[start:written] * (length // distance + 1))[:length]
            else:
                if position >= size or len(output) >= limit:
                    raise RtfFormatError
                output.append(contents[position])
                position += 1
            flags >>= 1
    # [MS-OXRTFCP] 2.2.3.2: input that ends before the closing reference is corrupt.
    raise RtfFormatError


@dataclass(frozen=True, slots=True)
class RtfBodyResult:
    """The body held by an RTF document: its original HTML, or else its text."""

    html: str | None
    text: str | None
    encapsulated: Literal["html", "text", "plain_rtf"]


_TOKEN_RE = re.compile(
    rb"\\(?:(?P<word>[A-Za-z]+)(?P<number>-?[0-9]+)?[ ]?|'(?P<hex>[0-9A-Fa-f]{2})|(?P<symbol>[^A-Za-z']))"
    rb"|(?P<brace>[{}])"
    rb"|(?P<text>[^\\{}\r\n\x00]+)"
    rb"|[\r\n\x00]+"
    rb"|\\'?",
    re.DOTALL,
)
_SURROGATE_RE = re.compile("[\ud800-\udfff]")

# Destinations that hold no body text, besides every one marked ignorable with "\*".
_SKIPPED_DESTINATIONS = frozenset({
    b"colortbl", b"stylesheet", b"info", b"pict", b"object", b"header", b"headerl", b"headerr", b"headerf",
    b"footer", b"footerl", b"footerr", b"footerf", b"listtable", b"listoverridetable", b"revtbl", b"rsidtbl",
    b"generator", b"xmlnstbl", b"themedata", b"colorschememapping", b"latentstyles", b"datastore", b"fldinst",
    b"filetbl", b"ftnsep", b"ftnsepc", b"aftnsep", b"aftnsepc", b"nonshppict", b"bkmkstart", b"bkmkend",
    b"template", b"private", b"xe", b"tc", b"rxe", b"mhtmltag", b"htmltag",
})
_CHARACTER_WORDS = {
    b"par": "\n", b"line": "\n", b"tab": "\t", b"lquote": "\u2018", b"rquote": "\u2019", b"ldblquote": "\u201c",
    b"rdblquote": "\u201d", b"bullet": "\u2022", b"endash": "\u2013", b"emdash": "\u2014",
}
# Layout that only matters once there is no HTML to carry it.
_LAYOUT_WORDS = {
    b"sect": "\n", b"page": "\n", b"column": "\n", b"row": "\n", b"nestrow": "\n", b"cell": "\t",
    b"nestcell": "\t", b"emspace": "\u2003", b"enspace": "\u2002", b"qmspace": "\u2005",
}
_SYMBOLS = {b"~": "\u00a0", b"\r": "\n", b"\n": "\n", b"\t": "\t"}
_CHARACTER_SETS = {b"mac": 10000, b"pc": 437, b"pca": 850}
# \fcharsetN to code page (RTF 1.9.1, "Font Table"). 0, 1 and 2 name no code page.
_FONT_CODEPAGES = {
    77: 10000, 128: 932, 129: 949, 130: 1361, 134: 936, 136: 950, 161: 1253, 162: 1254, 163: 1258, 177: 1255,
    178: 1256, 186: 1257, 204: 1251, 222: 874, 238: 1250, 254: 437, 255: 850,
}
_RECOGNITION_TOKENS = 10

_BODY, _TAG, _FONTS, _SKIP = range(4)


def extract_rtf_body(rtf_bytes: bytes, *, default_codepage: int = 1252, budget: CompoundBudget) -> RtfBodyResult:
    r"""The HTML an RTF document encapsulates ([MS-OXRTFEX] 2.2.3.2), or else its text.

    ``default_codepage`` applies until the document declares one with
    ``\ansicpg``. Text formatted as hidden (``\v``) is not part of the result,
    as it is never displayed; encapsulated HTML tags inside it are. Raises ``RtfFormatError`` for input that is not
    RTF or nests too deep; a document that ends early gives the text before it.
    """
    start = re.match(rb"[\s\x00]*", rtf_bytes)
    offset = start.end() if start is not None else 0
    if not rtf_bytes.startswith(b"{\\rtf", offset):
        raise RtfFormatError
    encapsulated = _recognize(rtf_bytes, offset)
    text = _read_document(rtf_bytes, offset, is_html=encapsulated == "html", codepage=default_codepage)
    budget.consume_bytes(len(text))
    if encapsulated == "html":
        return RtfBodyResult(text, None, encapsulated)
    return RtfBodyResult(None, text, encapsulated)


def _recognize(rtf: bytes, offset: int) -> Literal["html", "text", "plain_rtf"]:
    """[MS-OXRTFEX] 2.2.3.1: the encapsulation that one of the first ten tokens declares."""
    for _ in range(_RECOGNITION_TOKENS):
        token = _TOKEN_RE.match(rtf, offset)
        while token is not None and token.lastgroup is None:  # Line breaks are not tokens.
            token = _TOKEN_RE.match(rtf, token.end())
        if token is None or not (token["word"] or token["brace"] == b"{"):
            break
        if token["word"] == b"fromhtml" and token["number"] == b"1":
            return "html"
        if token["word"] == b"fromtext":
            return "text"
        offset = token.end()
    return "plain_rtf"


def _text_codepage(codepage: int) -> int:
    """``codepage`` where it can encode RTF, whose syntax is ASCII, else Windows-1252."""
    codec = codepage_codec(codepage)
    return 1252 if codec is None or codec.startswith("utf-16") else codepage


def _read_document(rtf: bytes, position: int, *, is_html: bool, codepage: int) -> str:
    parts: list[str] = []
    # Bytes of consecutive escapes and literals: one character can span several.
    pending = bytearray()
    codepage = _text_codepage(codepage)
    fonts: dict[int, int] = {}
    defined_font = default_font = 0
    words = _CHARACTER_WORDS if is_html else _CHARACTER_WORDS | _LAYOUT_WORDS
    symbols = _SYMBOLS | {b"_": "\u00ad" if is_html else "-"}
    # State that a group inherits and its end restores.
    stack: list[tuple[int, bool, bool, int, int]] = []
    destination = _BODY
    suppressed = hidden = False  # By \htmlrtf and by \v. The second never applies to an HTML tag.
    fallback_length = 1  # \ucN.
    font = 0
    fallback = 0  # Characters still to skip after \uN.
    ignorable = False  # "\*" was the last token.

    def flush() -> None:
        active = codepage if destination == _TAG else fonts.get(font, codepage)
        parts.append(decode_codepage(bytes(pending), active))
        pending.clear()

    match = _TOKEN_RE.match
    size = len(rtf)
    while position < size:
        token = match(rtf, position)
        assert token is not None  # Every byte starts some alternative.
        position = token.end()
        kind = token.lastgroup
        shown = not suppressed and (destination == _TAG or destination == _BODY and not hidden)

        if kind == "text":
            if not fallback:
                if shown:
                    pending += token["text"]
                continue
            text = token["text"]
            if shown:
                pending += text[fallback:]
            fallback = max(0, fallback - len(text))
        elif kind == "hex":
            if fallback:
                fallback -= 1
            elif shown:
                pending.append(int(token["hex"], 16))
        elif kind == "brace":
            if pending:
                flush()
            fallback = 0
            ignorable = False
            if token["brace"] == b"{":
                if len(stack) >= MAX_RTF_GROUP_DEPTH:
                    raise RtfFormatError
                stack.append((destination, suppressed, hidden, fallback_length, font))
            else:
                if not stack:
                    break
                destination, suppressed, hidden, fallback_length, font = stack.pop()
                if not stack:
                    break  # The document group is closed; what follows is not RTF.
        elif kind == "symbol":
            symbol = token["symbol"]
            if symbol == b"*":
                ignorable = True
                continue
            if fallback:
                fallback -= 1
            elif not shown:
                pass
            elif symbol in b"\\{}":
                pending += symbol
            elif symbol in symbols:
                if pending:
                    flush()
                parts.append(symbols[symbol])
        elif kind in {"word", "number"}:
            word = token["word"]
            digits = token["number"]
            # A longer number is out of range for every control word.
            number = None if digits is None else int(digits) if len(digits) <= 11 else 0
            if word == b"bin":
                position += max(0, number or 0)
                fallback = max(0, fallback - 1)
                continue
            if destination == _SKIP:
                continue
            if ignorable:
                ignorable = False
                if pending:
                    flush()
                destination = _TAG if is_html and word == b"htmltag" and destination == _BODY else _SKIP
                continue
            if destination == _FONTS:
                if word == b"f":
                    defined_font = number or 0
                elif word == b"fcharset" and number in _FONT_CODEPAGES:
                    fonts[defined_font] = _FONT_CODEPAGES[number]
                continue
            if word == b"u" and number is not None:
                fallback = fallback_length
                if shown:
                    if pending:
                        flush()
                    unit = number + 0x10000 if number < 0 else number
                    if 0 < unit <= 0xFFFF:
                        parts.append(chr(unit))
            elif word == b"uc":
                fallback_length = max(0, number or 0)
            elif destination == _TAG:
                # Any other word in a tag is ignored ([MS-OXRTFEX] 2.2.3.2).
                if word in _CHARACTER_WORDS:
                    if fallback:
                        fallback -= 1
                    elif shown:
                        if pending:
                            flush()
                        parts.append(_CHARACTER_WORDS[word])
            elif word in words:
                if fallback:
                    fallback -= 1
                elif shown:
                    if pending:
                        flush()
                    parts.append(words[word])
            else:
                if pending:
                    flush()
                if word == b"htmlrtf":
                    suppressed = is_html and number != 0
                elif word == b"f":
                    font = number or 0
                elif word == b"v":
                    hidden = number != 0
                elif word == b"plain":
                    font, hidden = default_font, False
                elif word == b"fonttbl":
                    destination = _FONTS
                elif word in _SKIPPED_DESTINATIONS or is_html and word == b"pntext":
                    destination = _SKIP
                elif word == b"ansicpg":
                    codepage = _text_codepage(number or 0)
                elif word == b"deff":
                    font = default_font = number or 0
                elif word in _CHARACTER_SETS:
                    codepage = _CHARACTER_SETS[word]
    if pending:
        flush()
    text = "".join(parts)
    if _SURROGATE_RE.search(text):
        # Two \uN words give the halves of one character; a half alone is unreadable.
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text
