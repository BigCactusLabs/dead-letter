"""Charset labels a sender supplies: which are used, and how the others are read."""

from __future__ import annotations

import codecs
import re
from email import policy
from email.message import Message
from email.policy import Policy
from functools import cache, lru_cache

# Python lists these with its text codecs, but no mail text is in one: two encode
# domain names and one refuses all input. Decoding punycode, unlike every other
# text codec, takes time that grows with the square of the text.
_NOT_CHARSETS = frozenset({"idna", "punycode", "undefined"})

# The email package decodes header text with the sender's label, and its time also
# grows with the square of the number of parameters. A header field within these
# limits costs little and is read as sent. A long CJK file name in RFC 2231 form
# can exceed them; file names are therefore read from the value as written.
_MAX_HEADER = 2_000
_MAX_PARAMETERS = 50

_WORD_LABEL_RE = re.compile(r"=\?([^?]*)\?(?=[bBqQ]\?)")
_PARAMETER_HEADERS = frozenset({"content-type", "content-disposition"})
_CACHEABLE_FETCH_HEADERS = frozenset({"content-type", "content-disposition", "content-transfer-encoding"})
_MAX_CACHED_FETCH_LEN = 256
# One parameter with the ";" before it, split where Message.get_params() splits.
_PARAMETER_RE = re.compile(r"""(?:^|;)(?:[^;"\\]|\\"?|"(?:[^"\\]|\\"?)*+"?)*+""")
_COMMENT_MARK_RE = re.compile(r'\\.|["()]', re.DOTALL)
_FIRST_MARK_RE = re.compile(r'\\.|["();]', re.DOTALL)


def is_not_charset(label: str) -> bool:
    """Whether a label names a codec that Python has but no mail text uses.

    The codec registry decides, because it ignores case, white space,
    punctuation at both ends and non-ASCII characters in a label.
    """
    try:
        return codecs.lookup(label.encode("ascii", "ignore").decode("ascii")).name in _NOT_CHARSETS
    except (LookupError, ValueError):
        # No codec has this name, or it cannot be a codec name at all.
        return False


def decode_labelled(data: bytes, label: str) -> str:
    """Decode mail text; a label that cannot be used reads as UTF-8 with replacement."""
    if not is_not_charset(label):
        try:
            return data.decode(label, errors="replace")
        except (LookupError, ValueError):
            # Unknown, or a codec that does not decode to text.
            pass
    return data.decode("utf-8", errors="replace")


def encode_labelled(text: str, label: str) -> bytes:
    """Encode mail text; a label that cannot be used writes UTF-8."""
    if not is_not_charset(label):
        try:
            return text.encode(label, errors="replace")
        except (LookupError, ValueError):
            pass
    return text.encode("utf-8", errors="replace")


class _BoundedValue(str):
    """A header value the email package can read in little time, with the value as written."""

    original: str

    def __new__(cls, value: str, original: str) -> _BoundedValue:
        self = super().__new__(cls, value)
        self.original = original
        return self

    def __reduce__(self) -> tuple[type[_BoundedValue], tuple[str, str]]:
        # The email generator copies messages.
        return type(self), (str(self), self.original)


def as_sent(value: str) -> str:
    """The header value as the message has it, for readers that decode with ``decode_labelled``."""
    return value.original if isinstance(value, _BoundedValue) else value


def _without_comments(text: str) -> str:
    """The text without its RFC 2822 comments; one that is not closed ends with the text."""
    kept: list[str] = []
    start = depth = 0
    quoted = False
    for mark in _COMMENT_MARK_RE.finditer(text):
        if mark[0] == '"':
            quoted ^= not depth
        elif quoted:
            continue
        elif mark[0] == "(":
            if not depth:
                kept.append(text[start:mark.start()])
            depth += 1
        elif mark[0] == ")" and depth:
            depth -= 1
            start = mark.end()
    if not depth:
        kept.append(text[start:])
    return "".join(kept)


def _parameter_names(parameter: str) -> set[str]:
    """The name of a parameter without its section, as written and without comments."""
    return {
        name
        for text in (parameter, _without_comments(parameter))
        if (name := text[1:].partition("=")[0].partition("*")[0].strip().lower())
    }


def _is_section(parameter: str) -> bool:
    """Whether a parameter is one RFC 2231 section of a longer value, such as ``name*0=``."""
    return "*" in _without_comments(parameter).partition("=")[0].rstrip().removesuffix("*")


def _split_first_segment(value: str) -> tuple[str, list[str]]:
    """Split the leading type/disposition from parameters without cutting inside balanced comments."""
    depth = 0
    quoted = False
    for mark in _FIRST_MARK_RE.finditer(value):
        token = mark[0]
        if token == '"':
            quoted ^= not depth
        elif quoted:
            continue
        elif token == "(":
            depth += 1
        elif token == ")" and depth:
            depth -= 1
        elif token == ";" and not depth:
            return value[:mark.start()], _PARAMETER_RE.findall(value[mark.start():])
    if depth:
        first, *parameters = _PARAMETER_RE.findall(value)
        return first, parameters
    return value, []


def _first_parameters(value: str) -> str:
    """The media type or disposition of a MIME header, and the parameters that fit the limits.

    The text before the first ";" is always kept, without the white space after
    it. A parameter with the name of a dropped one is dropped too: it would be
    read in place of the first one, or as a section of it. So are the sections
    before a dropped section, which are only the start of a value.
    """
    first, parameters = _split_first_segment(value)
    first = first.rstrip()
    if len(first) > _MAX_HEADER:
        first = _without_comments(first).strip()[:_MAX_HEADER]
    # It can hold a ";" in a quoted string. Text cut off here can leave the string
    # open, but then no parameter fits after it.
    first = ";".join(first.split(";", _MAX_PARAMETERS + 1)[:_MAX_PARAMETERS + 1])
    length = _MAX_HEADER - len(first)
    separators = _MAX_PARAMETERS - first.count(";")
    kept: list[tuple[str, set[str]]] = []  # Each with its names if it is a section.
    sections: set[str] = set()
    dropped: set[str] = set()

    def drop_sections(section: set[str]) -> None:
        nonlocal kept, length, separators
        if sections.isdisjoint(section):
            return
        remaining: list[tuple[str, set[str]]] = []
        for text, other in kept:
            if other.isdisjoint(section):
                remaining.append((text, other))
            else:
                length += len(text)
                separators += text.count(";")
        kept = remaining
        sections.difference_update(section)

    for parameter in parameters:
        if (length <= 0 or separators <= 0) and not sections:
            break  # Nothing else fits, and no section kept can turn out to be only a start.
        names = _parameter_names(parameter)
        section = names if _is_section(parameter) else set()
        if not dropped.isdisjoint(names):
            drop_sections(section)
            continue
        count = parameter.count(";")
        if len(parameter) <= length and count <= separators:
            kept.append((parameter, section))
            sections |= section
            length -= len(parameter)
            separators -= count
        else:
            dropped |= names
            drop_sections(section)
    return first + "".join(text for text, _ in kept)


def _relabel_words(value: str) -> str:
    """The value with "utf-8" for each encoded-word label that is not a charset."""
    # RFC 2231 lets "*" and a language follow the label.
    return _WORD_LABEL_RE.sub(
        lambda word: "=?utf-8?" if is_not_charset(word[1].partition("*")[0]) else word[0], value
    )


def bounded_header(name: str, value: str) -> str:
    """The header value the email package may read; ``value`` itself unless it is over the limits."""
    if name.lower() in _PARAMETER_HEADERS:
        if len(value) <= _MAX_HEADER and value.count(";") <= _MAX_PARAMETERS:
            return value
        bounded = _first_parameters(value)
    elif len(value) <= _MAX_HEADER:
        return value
    else:
        bounded = _relabel_words(value)
    return value if bounded == value else _BoundedValue(bounded, value)


def _unfolded(value: str) -> str:
    """The value on one line, with raw octets read as UTF-8 as the email package reads them."""
    text = value.replace("\r", "").replace("\n", "")
    return text if text.isascii() else text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


@lru_cache(maxsize=512)
def _cached_mail_policy_fetch(name: str, value: str) -> str:
    try:
        return policy.EmailPolicy.header_fetch_parse(MAIL_POLICY, name, value)  # pyright: ignore[reportArgumentType]  # MAIL_POLICY inherits EmailPolicy.
    except (LookupError, ValueError):
        return _unfolded(value)


class _BoundingPolicy(Policy):
    """Mixin: bound header values as they are parsed, and write them back as they were.

    The parser gives a policy only header fields, so body text is never changed.
    """

    def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
        name, value = super().header_source_parse(sourcelines)  # pyright: ignore[reportAbstractUsage]  # From the base beside the mixin.
        return name, bounded_header(name, value)

    def header_fetch_parse(self, name: str, value: str) -> str:
        if (
            self is MAIL_POLICY
            and type(value) is str
            and len(value) <= _MAX_CACHED_FETCH_LEN
            and name.lower() in _CACHEABLE_FETCH_HEADERS
        ):
            return _cached_mail_policy_fetch(name, value)
        if isinstance(self, policy.EmailPolicy) and len(value) > _MAX_HEADER and not hasattr(value, "name"):
            # The header parser of these policies copies the rest of the value for each word.
            return _unfolded(value)
        try:
            return super().header_fetch_parse(name, value)  # pyright: ignore[reportAbstractUsage]  # From the base beside the mixin.
        except (LookupError, ValueError):
            # The parser of the email package lets a codec's refusal through.
            return _unfolded(value)

    def fold(self, name: str, value: str) -> str:
        return super().fold(name, getattr(value, "original", value))  # pyright: ignore[reportAbstractUsage]  # From the base beside the mixin.

    def fold_binary(self, name: str, value: str) -> bytes:
        return super().fold_binary(name, getattr(value, "original", value))  # pyright: ignore[reportAbstractUsage]  # From the base beside the mixin.


@cache
def _bounding_class(base: type[Policy]) -> type[Policy]:
    return type(f"Bounding{base.__name__}", (_BoundingPolicy, base), {})


def bounding(base: Policy) -> Policy:
    """``base``, with header values the email package can read in little time."""
    if isinstance(base, _BoundingPolicy):
        return base
    return _bounding_class(type(base))(**vars(base))


# The default policy of the email package, for every parse in this package.
MAIL_POLICY = bounding(policy.default)


def has_bounded_parameters(part: Message) -> bool:
    """Whether the Content-Type or Content-Disposition of a part was shortened."""
    return any(
        isinstance(value, _BoundedValue) and name.lower() in _PARAMETER_HEADERS for name, value in part.raw_items()
    )


def bounded_header_count(message: Message) -> int:
    """Number of header fields in the message and its parts that were shortened or changed.

    A field over the limits that is read as sent is not counted.
    """
    return sum(isinstance(value, _BoundedValue) for part in message.walk() for _, value in part.raw_items())
