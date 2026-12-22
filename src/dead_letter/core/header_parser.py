"""Header parsing helpers shared across MIME and rendering stages."""

from __future__ import annotations

import re
from datetime import timezone
from email.errors import HeaderParseError
from email.header import decode_header
from email.utils import parsedate_to_datetime
from itertools import groupby
from operator import itemgetter

from dead_letter.core.charset_labels import decode_labelled, is_not_charset

# A complete encoded word. A "q" word ends before the next word's opener and a
# "b" word at its first "?", so an unterminated word is plain text that cannot
# take in the valid word after it.
_ENCODED_WORD_RE = re.compile(
    r"=\?[ ->@-~]*\?(?:[qQ]\?(?P<q>(?:(?!=\?[ ->@-~]*\?[bBqQ]\?).)*?)\?=|[bB]\?(?P<base64>[^?]*)\?=)"
)
_BASE64_WORD_RE = re.compile(r"(?:[A-Za-z0-9+/]+=*)?")
_RAW_OCTET_RE = re.compile(r"[\x00-\x1f\x7f-\xff]")
_HEADER_SPACE = " \t\r\n\x0b\x0c"


def _is_malformed_word(word: re.Match[str]) -> bool:
    encoded = word["base64"]
    if encoded is None:
        return False
    # The permissive base64 decoder silently drops non-alphabet characters and
    # anything after the padding, and reads padding alone as no text.
    if _BASE64_WORD_RE.fullmatch(encoded) is None:
        return True
    try:
        decode_header(word.group())
    except HeaderParseError:
        return True
    return False


def parse_subject(raw_subject: str | bytes | None) -> str:
    """Decode the encoded words of a header value, keeping all other text as written."""
    if not raw_subject:
        return ""

    # One character per wire octet, so octets keep their positions and values.
    wire = isinstance(raw_subject, bytes)
    text = raw_subject.decode("latin-1") if isinstance(raw_subject, bytes) else raw_subject

    parts: list[str] = []
    words: list[str] = []
    end = 0
    for word in _ENCODED_WORD_RE.finditer(text):
        if _is_malformed_word(word):
            continue
        between = text[end:word.start()]
        # White space between two encoded words is not part of the text.
        if not words or between.strip(_HEADER_SPACE):
            parts.append(_decode_words(words))
            parts.append(_plain_text(between, wire=wire))
            words = []
        words.append(_ascii_word(word))
        end = word.end()
    parts.append(_decode_words(words))
    parts.append(_plain_text(text[end:], wire=wire))
    return "".join(parts).strip()


def _plain_text(text: str, *, wire: bool) -> str:
    return text.encode("latin-1").decode("utf-8", "replace") if wire else text


def _ascii_word(word: re.Match[str]) -> str:
    """The word as decode_header can read it and _decode_words can join it with its neighbours.

    decode_header splits at some raw octets, so those of a "q" word are escaped,
    and only words with the same label are joined, so an unusable one reads "utf-8".
    """
    kind = "base64" if word["q"] is None else "q"
    start, encoded = word.string[word.start():word.start(kind)], word[kind]
    if is_not_charset(start[2:-3].partition("*")[0]):
        start = f"=?utf-8{start[-3:]}"
    if kind == "q":
        encoded = _RAW_OCTET_RE.sub(lambda octet: f"={ord(octet.group()):02X}", encoded)
    return f"{start}{encoded}?="


def _decode_words(words: list[str]) -> str:
    """Decode adjacent encoded words, which can split a character between them.

    decode_header takes time that grows with the square of the number of words,
    so it gets one word at a time.
    """
    chunks = (chunk for word in words for chunk in decode_header(word))
    return "".join(
        decode_labelled(b"".join(data for data, _ in run), label or "utf-8")
        for label, run in groupby(chunks, key=itemgetter(1))
    )


def parse_date(raw_date: str | None) -> str | None:
    """Parse RFC-2822 Date header into ISO-8601 string."""
    if not raw_date:
        return None

    try:
        dt = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        return None

    if dt is None:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.isoformat()
