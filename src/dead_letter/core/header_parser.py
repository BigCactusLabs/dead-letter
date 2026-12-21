"""Header parsing helpers shared across MIME and rendering stages."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timezone
from email.errors import HeaderParseError
from email.header import decode_header
from email.utils import parsedate_to_datetime


# Encoded words as decode_header finds them. A "q" word is matched only to skip
# it. A "b" word ends at its first "?", so an unterminated one cannot take in the
# valid word after it.
_ENCODED_WORD_RE = re.compile(r"=\?[^?]*\?(?:[qQ]\?.*?\?=|[bB]\?(?P<base64>[^?]*)(?P<end>\?=)?)")
_BASE64_WORD_RE = re.compile(r"[A-Za-z0-9+/]*=*")


def _is_malformed_word(word: re.Match[str]) -> bool:
    encoded = word["base64"]
    if encoded is None:
        return False
    # The permissive base64 decoder silently drops non-alphabet characters and
    # anything after the padding.
    if word["end"] is None or _BASE64_WORD_RE.fullmatch(encoded) is None:
        return True
    try:
        decode_header(word.group())
    except HeaderParseError:
        return True
    return False


def parse_subject(raw_subject: str | bytes | None) -> str:
    """Decode the encoded words of a header value, keeping malformed "b" words as written."""
    if not raw_subject:
        return ""

    # Keep wire octets intact: decode_header converts unencoded spans next
    # to encoded words to bytes using raw-unicode-escape.
    wire = isinstance(raw_subject, bytes)
    text = raw_subject.decode("latin-1") if isinstance(raw_subject, bytes) else raw_subject

    parts: list[str] = []
    start = 0
    for literal_start, literal_end in _literal_spans(text):
        parts.append(_decode_span(text[start:literal_start], wire=wire, after_literal=start > 0))
        parts.append(_literal_text(text[literal_start:literal_end], wire=wire))
        start = literal_end
    parts.append(_decode_span(text[start:], wire=wire, after_literal=start > 0))
    return "".join(parts).strip()


def _literal_spans(text: str) -> Iterator[tuple[int, int]]:
    """The spans of malformed "b" words and of unterminated words, in order."""
    line_start = 0
    # decode_header also reads each line on its own.
    for line in text.splitlines(keepends=True):
        line_end = line_start + len(line)
        # No word ends after the last "?=" of a line, so an opening "=?" from
        # there on is literal. Without this cut, each of many unterminated words
        # is scanned to the end of the line.
        last_end = text.rfind("?=", line_start, line_end)
        opening = text.find("=?", line_start if last_end < 0 else last_end + 2, line_end)
        for word in _ENCODED_WORD_RE.finditer(text, line_start, line_end if opening < 0 else opening):
            if _is_malformed_word(word):
                yield word.span()
        if opening >= 0:
            yield opening, line_end
        line_start = line_end


def _literal_text(text: str, *, wire: bool) -> str:
    return text.encode("latin-1").decode("utf-8", "replace") if wire else text


def _decode_span(text: str, *, wire: bool, after_literal: bool) -> str:
    """Decode a span of a header value that holds no malformed "b" word."""
    parts: list[str] = []
    if after_literal:
        # decode_header drops leading white space, which separates this span
        # from the literal word before it.
        span = text.lstrip()
        parts.append(_literal_text(text[:len(text) - len(span)], wire=wire))
        text = span
    for value, encoding in decode_header(text):
        if isinstance(value, bytes):
            codec = encoding or "utf-8"
            try:
                decoded = value.decode(codec, errors="replace")
            except (LookupError, UnicodeError):
                # Email-supplied charset names can be unknown or name codecs
                # that do not support text decoding with replacement.
                decoded = value.decode("utf-8", errors="replace")
            parts.append(decoded)
        else:
            parts.append(_literal_text(value, wire=wire))
    return "".join(parts)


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
