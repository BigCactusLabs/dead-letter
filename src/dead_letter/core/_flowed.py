"""RFC 3676 ``format=flowed`` decoding for text/plain parts.

Only a part whose own Content-Type declares the format is decoded: in any
other text a space at a line end means nothing.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Sequence
from email.message import Message
from email.utils import collapse_rfc2231_value

_SIGNATURE_SEPARATOR = "-- "
# The quote markers of one line. RFC 3676 writes them without spaces between
# them (">> text"); many senders put one after each ("> > text"). Both count
# as depth, so a line of a deeper quote never joins one of a shallower quote.
_QUOTE_MARKS_RE = re.compile(r"(?:>(?: (?=>))?)*+")
# Mail line ends. A lone CR ends a line too; U+2028, U+2029 and others do not.
_LINE_END_RE = re.compile(r"(\r\n|\r|\n)")
_LITERAL_QUOTE_RE = re.compile(r"[ \t]*>")
_TOKEN_PREFIX = "\ue000dead-letter-literal-"
_TOKEN_SUFFIX = "\ue001"
# A line that starts with a token from ``mark_literal_quotes``.
MARKED_LINE_RE = re.compile(r"[ \t]*" + _TOKEN_PREFIX + r"[0-9a-f]*+" + _TOKEN_SUFFIX + ">")


class FlowedText(str):
    """Unwrapped text that knows which ``>`` at a line start are the sender's own text.

    RFC 3676 writes an unquoted line that starts with ``>`` with a space before
    it. Unwrapping removes that space, and the line then reads like a quote.
    ``literal_quotes`` holds the offset of each such ``>``. Any ordinary string
    operation returns a plain ``str`` without them; ``keep_literal_quotes``
    carries them through one.
    """

    literal_quotes: tuple[int, ...]

    def __new__(cls, value: str, literal_quotes: tuple[int, ...] = ()) -> FlowedText:
        self = super().__new__(cls, value)
        self.literal_quotes = literal_quotes
        return self


def _unused_token(texts: Sequence[str]) -> str:
    token = _TOKEN_PREFIX + _TOKEN_SUFFIX
    while any(token in text for text in texts):
        token = _TOKEN_PREFIX + secrets.token_hex(16) + _TOKEN_SUFFIX
    return token


def _with_token(text: str, token: str) -> str:
    offsets = text.literal_quotes if isinstance(text, FlowedText) else ()
    bounds = [0, *offsets, len(text)]
    return token.join(text[start:end] for start, end in zip(bounds, bounds[1:]))


def mark_literal_quotes(text: str) -> tuple[str, str]:
    """``text`` with a token before each literal ``>``, and that token.

    The token does not occur in ``text``, so removing it restores the text
    exactly. It is "" when there is nothing to mark.
    """
    if not (isinstance(text, FlowedText) and text.literal_quotes):
        return text, ""
    token = _unused_token([text])
    return _with_token(text, token), token


def keep_literal_quotes(edit: Callable[[Sequence[str]], str], texts: Sequence[str]) -> str:
    """``edit(texts)``, which knows the literal ``>`` of ``texts`` that are left in it."""
    edited = edit(texts)
    if not any(isinstance(text, FlowedText) and text.literal_quotes for text in texts):
        return edited
    token = _unused_token(texts)
    pieces = edit([_with_token(text, token) for text in texts]).split(token)
    if "".join(pieces) != edited:
        return edited
    offsets: list[int] = []
    end = 0
    for piece in pieces[:-1]:
        end += len(piece)
        offsets.append(end)
    return FlowedText(edited, tuple(offsets))


def _parameter(part: Message, name: str) -> str:
    """A Content-Type parameter in lower case, "" when absent or unreadable."""
    try:
        value = part.get_param(name)
        return collapse_rfc2231_value(value).strip().lower() if value else ""
    except (LookupError, ValueError):
        # The charset label of an RFC 2231 value can name no usable codec.
        return ""


def is_flowed(part: Message) -> bool:
    """Whether a part is text/plain and declares ``format=flowed``."""
    return part.get_content_type() == "text/plain" and _parameter(part, "format") == "flowed"


def decode_flowed_part(part: Message, text: str) -> str:
    """The decoded text of a part, unwrapped when the part declares ``format=flowed``."""
    return decode_flowed(text, delsp=_parameter(part, "delsp") == "yes") if is_flowed(part) else text


def decode_flowed(text: str, *, delsp: bool = False) -> str:
    """Join the flowed lines of each paragraph, in one pass over ``text``.

    A line that ends in a space continues on the next line of the same quote
    depth; ``delsp`` removes that space. One stuffed space is removed after the
    quote markers before a line is read. The signature separator ``"-- "`` is a
    fixed line that no line joins, and a blank line is never joined, so both
    stay lines of their own. A paragraph keeps the quote markers of its first
    line as written. A flowed line with nothing to join is kept as sent. A line
    ends at CRLF, LF or a lone CR, and a paragraph keeps its last line end.

    The result is a ``FlowedText`` when an unquoted paragraph starts with ``>``.
    """
    joined: list[str] = []
    length = 0
    literal: list[int] = []
    pending: list[str] = []
    pending_depth = -1  # No open paragraph.
    line_end = ""
    parts = _LINE_END_RE.split(text)
    for line, next_end in zip(parts[0::2], [*parts[1::2], ""], strict=True):
        marks = _QUOTE_MARKS_RE.match(line)
        prefix = marks[0] if marks is not None else ""
        depth = prefix.count(">")
        content = line[len(prefix):]
        stuffing = content[:1] if content.startswith(" ") else ""
        content = content[len(stuffing):]
        fixed = content == _SIGNATURE_SEPARATOR or not content.strip()
        if pending_depth == depth and not fixed:
            if delsp:
                pending[-1] = pending[-1][:-1]
            pending.append(content)
        else:
            paragraph = "".join(pending) + line_end
            joined.append(paragraph)
            length += len(paragraph)
            # Stuffing in a quote is the usual space after its markers.
            pending = [prefix + stuffing + content if depth else content]
            if not depth and (quote := _LITERAL_QUOTE_RE.match(content)) is not None:
                literal.append(length + quote.end() - 1)
        line_end = next_end
        pending_depth = depth if content.endswith(" ") and not fixed else -1
    joined.append("".join(pending) + line_end)
    decoded = "".join(joined)
    return FlowedText(decoded, tuple(literal)) if literal else decoded
