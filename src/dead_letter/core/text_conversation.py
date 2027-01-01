"""Plain-text conversation segmentation fallback.

Portions of the reply-splitting primitives (``_QUOTED_MATCH_INCLUDE``,
``_GENERIC_MAIL_SEPARATOR``, ``EmailReply``, and line/divider normalization)
are derived from ``mail-parser-reply`` 1.36 (MIT License):

    Copyright (c) 2023 RAUSYS, Rau Systemberatung GmbH

    Permission is hereby granted, free of charge, to any person obtaining a
    copy of this software and associated documentation files (the "Software"),
    to deal in the Software without restriction, including without limitation
    the rights to use, copy, modify, merge, publish, distribute, sublicense,
    and/or sell copies of the Software, and to permit persons to whom the
    Software is furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in
    all copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
    FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
    DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
import re
import secrets

from dead_letter.core._flowed import MARKED_LINE_RE
from dead_letter.core.code_fences import may_contain_fence
from dead_letter.core.conversation import ConversationResult
from dead_letter.core.forwarding import (
    CHINESE_WROTE,
    CLOCK_TIME,
    EAST_ASIAN_CLOCK_TIME,
    FORWARD_MARKER_RE,
    JAPANESE_MESSAGE_SUFFIX,
    NUMERIC_OR_YEAR_DATE,
    OUTLOOK_HISTORY_LABELS,
    OUTLOOK_SEPARATOR_LABELS,
    RUSSIAN_DATE,
    RUSSIAN_WROTE,
    east_asian_timestamp,
    followed_by_header_line,
    normalize_marker_text,
)
from dead_letter.core.plain_fences import fenced_spans
from dead_letter.core.types import ConversationZone, ZoneKind

# Match inside multi-quoted lines (e.g. "> > On ... wrote:") and classic
# dashed Outlook separators. Historically derived from mail-parser-reply 1.36.
_QUOTED_MATCH_INCLUDE = r"(?:> ?)*"
_GENERIC_MAIL_SEPARATOR = r"^-{5,} ?Original Message ?-{5,}$"


@dataclass
class EmailReply:
    """A standalone message part split from a plain-text reply thread."""

    content: str
    headers: str = ""
    signatures: str = ""
    disclaimers: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.content = self.content.strip()
        self.headers = self.headers.strip()
        self.signatures = self.signatures.strip()
        self.disclaimers = [d.strip() for d in self.disclaimers]

    def __str__(self) -> str:
        return self.full_body

    @property
    def body(self) -> str:
        body = self.content
        for disclaimer in self.disclaimers:
            body = body.replace(disclaimer, "")
        if self.signatures:
            body = body.replace(self.signatures, "")
        return body.replace(self.headers, "").strip()

    @property
    def full_body(self) -> str:
        return self.content.replace(self.headers, "").strip()


# Match at least two non-newline characters, or two nonempty lines joined by
# one newline. Lazy branches keep the earliest end.
_WROTE_BODY = r"(?:[^\n]{2,}?|[^\n]+\n[^\n]+?)"
_WROTE_HEADER = (
    r"^(?!On[.\s]*On\s(" + _WROTE_BODY + r")\swrote[:：])("
    + _QUOTED_MATCH_INCLUDE + r"On\s" + _WROTE_BODY + r"\s?wrote[:：])$"
)
# Each header iteration must end at a line end, or at a line start with an
# empty .* branch. Atomic runs keep that order without retrying star suffixes.
_ENGLISH_FIELD_RUN = (
    r"(?:(?:^|\n|\n" + _QUOTED_MATCH_INCLUDE
    + r")[* ]*(?:From|Sent|To|Subject|Date|Cc|Organization):"
    r"(?>[ *]*)(?:\s{,2})(?:(?>.*)|)){2,}"
)


def _label_alternation(*fields: str) -> str:
    labels = {label for field in fields for label in OUTLOOK_HISTORY_LABELS[field]}
    return "|".join(re.escape(label) for label in sorted(labels, key=lambda label: (-len(label), label)))


def _field_label(alternation: str) -> str:
    """A quoted or bold header label, its colon, and no step to retry."""
    return r"(?:> ?)*+[* ]*+(?:" + alternation + r")\*{0,2}[ \t\u00a0]?[:：]"


# The same block under the localized Outlook labels. Short words such as "A",
# "An" and "De" are labels too, so two label lines prove nothing: the run must
# open with a From label and hold both a date and a To or Subject label. A
# field is one line, or an empty label line and the value line under it. It is
# atomic, and the lookaheads read at most 12 fields past the From line.
_ANY_LABEL = _field_label(_label_alternation(*OUTLOOK_HISTORY_LABELS) + r"|Organization")
_ANY_FIELD = (
    r"(?>" + _ANY_LABEL + r"(?:[ \t*]*+\n\n?+(?!" + _ANY_LABEL + r")[^\n]++|[^\n]*+))"
)


def _holds_field(*fields: str) -> str:
    return (
        r"(?=" + _ANY_FIELD + r"(?:\n" + _ANY_FIELD + r"){0,11}?\n"
        + _field_label(_label_alternation(*fields)) + r")"
    )


# The labels are also everyday words ("De: Paris / Date: 5 mars / À: Lyon"). A
# run that is not bold needs a value that only a mail header has: an address,
# a date with a clock time or a year, or a subject line beside the others.
_MAIL_ADDRESS = r"[^\s@]@[^\s@]"
_MAIL_DATE = r"(?:" + CLOCK_TIME + r"|(?<!\d)\d{4}(?!\d))"
_FIELD_VALUE = r"(?:[ \t*]*+\n\n?+(?!" + _ANY_LABEL + r"))?+[^\n]*?"
_MAIL_EVIDENCE = (
    r"(?=(?:> ?)*+ *+\*\*|(?:" + _ANY_FIELD + r"\n){0,11}?(?:"
    + _field_label(_label_alternation("from", "to", "cc")) + _FIELD_VALUE + _MAIL_ADDRESS
    + r"|" + _field_label(_label_alternation("date")) + _FIELD_VALUE + _MAIL_DATE
    + r"|" + _field_label(_label_alternation("subject")) + r"))"
)
_LOCALIZED_FIELD_RUN = (
    r"(?:^|\n)(?=" + _field_label(_label_alternation("from")) + r")"
    + _holds_field("date") + _holds_field("to", "subject") + _MAIL_EVIDENCE
    + _ANY_FIELD + r"(?:\n" + _ANY_FIELD + r"){2,}+"
)
_FROM_HEADER = r"((?:" + _ENGLISH_FIELD_RUN + r"|" + _LOCALIZED_FIELD_RUN + r")(?:\n.*){,1})"
# German, French and Spanish forms of "On ... wrote:" (#365). mail-parser-reply
# 1.36 ships patterns for them, but its German one took about 10 s on a
# 4,000-character line of repeated "schrieb", and its French and Spanish ones
# miss the headers Gmail writes or wraps, so these are written here. Each is
# tried once per line start and reads at most two lines: a lazy scan ends in a
# fixed suffix, an atomic group commits to the first keyword, and every
# lookahead stops at a line end. A header needs a digit on its first line (the date). One wrapped
# onto a second line also needs an "@", since mailers wrap the line only when
# an address makes it long. Prose such as "Le client a écrit :" stays authored.
_SP = r"[^\S\n]"
_WORD_START = r"(?<=[\s>])"
_DATED = r"(?=[^\n]*\d)"
_ADDRESSED = r"(?=[^\n]*(?:\n[^\n]*)?@)"
_REST_OF_LINE = r"(?>[^\n]*)"


def _on_either_line(end: str) -> str:
    """``end`` closing this line, or the next one when an address made it wrap."""
    return r"(?:" + end + r"|" + _ADDRESSED + _REST_OF_LINE + r"\n" + end + r")"


def _trailing_keyword_header(opener: str, keyword: str) -> str:
    """``OPENER date, sender KEYWORD`` on one line or wrapped onto a second."""
    return opener + _SP + _DATED + _on_either_line(r"[^\n]*?" + _WORD_START + keyword)


def _middle_keyword_header(opener: str, keyword: str) -> str:
    """``OPENER date KEYWORD sender:`` on one line or wrapped once.

    The sender follows the keyword, so the line ends in a bare colon: on one
    line, wrapped after the keyword (usually inside the sender's
    "<address>"), or wrapped before it.
    """
    until = r"(?>[^\n]*?" + _WORD_START + keyword
    return (
        opener + _SP + _DATED + r"(?:"
        + until + _SP + r")" + _REST_OF_LINE + r"(?<=[:：])"
        + r"|" + _ADDRESSED + until + r"(?=\s))" + _REST_OF_LINE + r"\n" + _REST_OF_LINE + r"(?<=[:：])"
        + r"|" + _ADDRESSED + _REST_OF_LINE + r"\n" + until + _SP + r")" + _REST_OF_LINE + r"(?<=[:：])"
        + r")"
    )


_LOCALIZED_WROTE_HEADER = (
    r"^(" + _QUOTED_MATCH_INCLUDE + r"(?:"
    + "|".join([
        _middle_keyword_header("Am", "schrieb"),
        _trailing_keyword_header("Le", r"a" + _SP + r"[ée]crit" + _SP + r"?[:：]"),
        _trailing_keyword_header("El", r"escribi[óo]" + _SP + r"?[:：]"),
    ])
    + r"))$"
)
_INDENT_SENTINEL_PREFIX = "\ue000dead-letter-indent-"
_INDENT_SENTINEL_SUFFIX = "\ue001"
# Mail.ru, Yandex and other webmail clients write a reply attribution with
# no keyword the patterns above know ("<date> от Name <address>:" or
# "<date>, <time>, \"Name\" <address>:"). Without a keyword, the line must not
# start with ``>`` after its indentation, must have a clock time (hour 0-23,
# minute and optional second 00-59, no digit on either side), end with an
# address in angle brackets and a colon, and be followed by a ``>``-quoted
# line, after blank lines at most. html-to-markdown doubles the brackets of a
# linked address. The reader matches indentation-protected text, so an
# indentation marker before the header is not captured and a line holding
# only one counts as blank. The marker and indentation are consumed once
# (atomic), every lookahead stops at a line end, and the address scan is
# bounded by whitespace and brackets, so each line costs linear time.
_INDENT_MARKER = re.escape(_INDENT_SENTINEL_PREFIX) + r"[0-9a-f]+" + re.escape(_INDENT_SENTINEL_SUFFIX)
_QUOTE_BELOW = (
    r"(?=\n(?:" + _SP + r"*(?:" + _INDENT_MARKER + _SP + r"*)?\n)*" + _SP + r"*>)"
)
_ADDRESSED_HEADER = (
    r"^(?>(?:" + _INDENT_MARKER + _SP + r"*)?)(?!>)"
    r"(?P<addressed>(?=[^\n]*" + CLOCK_TIME + r")"
    r"(?=[^\n]*<{1,2}[^\s<>@]+@[^\s<>]+>{1,2}" + _SP + r"?[:：]" + _SP + r"*$)"
    r"(?>[^\n]*))"
    + _QUOTE_BELOW
)
# Dutch, Italian, Japanese, Simplified Chinese and Russian forms. Their
# wording is closer to prose ("Il 5 marzo il cliente ha scritto:"), and some
# start with the bare date, so beyond the date and the keyword a header needs
# proof that a mailer wrote it: an "@" on its first line, a clock time and a
# full date there, or a ``>``-quoted line below. The quote markers, the proof
# and every opener are consumed once, so each line start reads two lines a
# fixed number of times.
_STAMP = east_asian_timestamp(_SP)
_COLON = _SP + r"?[:：]"
_WROTE_ZH = r"[^\n]*?" + CHINESE_WROTE + _COLON
# The line ends in "<address>:" or "<address>のメール:", or in the suffix alone.
_SENDER_JA = (
    r"(?:(?=[^\n]*>" + _SP + r"*" + JAPANESE_MESSAGE_SUFFIX + r"?" + _COLON + r"$)" + _REST_OF_LINE
    + r"|[^\n]*?" + JAPANESE_MESSAGE_SUFFIX + _COLON + r")"
)
_DATED_HEADER = (
    r"^(?P<dated>(?:> ?)*+(?P<proven>(?=[^\n]*@)|(?=[^\n]*" + EAST_ASIAN_CLOCK_TIME + r")(?=[^\n]*"
    + NUMERIC_OR_YEAR_DATE + r"))?+(?:"
    + "|".join([
        _middle_keyword_header("Op", "schreef"),
        r"(?=[^\n]*(?:\n[^\n]*)?\bheeft\s)" + _trailing_keyword_header("Op", r"geschreven" + _SP + r"?[:：]"),
        _trailing_keyword_header("Il", r"ha" + _SP + r"scritto" + _SP + r"?[:：]"),
        _STAMP + r"(?:(?=[^\n]*@)" + _SENDER_JA + r"|[^\n]*?" + JAPANESE_MESSAGE_SUFFIX + _COLON
        + r"|" + _ADDRESSED + _REST_OF_LINE + r"\n" + _SENDER_JA + r")",
        # "date time name:" has no keyword at all, so a quote must follow.
        east_asian_timestamp(_SP, timed=True) + r"[^\n。:：]{1,64}[:：]" + _QUOTE_BELOW,
        r"(?:在" + _SP + r"?)?" + _STAMP + _on_either_line(_WROTE_ZH),
        # Gmail: "sender 于date写道：", which can wrap on either side of the date.
        r"(?>[^\n]*?于" + _SP + r"?" + _STAMP + r")(?:" + _WROTE_ZH
        + r"|\n(?:上午|下午)?" + _SP + r"?" + EAST_ASIAN_CLOCK_TIME + _WROTE_ZH + r")",
        r"(?=[^\n]*@)(?>[^\n]*)(?<=>)\n于" + _SP + r"?" + _STAMP + _WROTE_ZH,
        r"(?:В" + _SP + r")?" + RUSSIAN_DATE
        + _on_either_line(r"[^\n]*?" + _WORD_START + RUSSIAN_WROTE + _COLON),
    ])
    + r"))$(?(proven)|" + _QUOTE_BELOW + r")"
)
_LINEAR_HEADER_RE = re.compile(
    "|".join([
        _WROTE_HEADER, _LOCALIZED_WROTE_HEADER, _DATED_HEADER, _ADDRESSED_HEADER, _FROM_HEADER,
        f"({_GENERIC_MAIL_SEPARATOR})",
    ]),
    re.MULTILINE | re.IGNORECASE,
)
# Headers whose match offset is used as is. An identical earlier line can lack
# the quote or the line start that made this one a header.
_EXACT_GROUPS = frozenset(
    _LINEAR_HEADER_RE.groupindex[name] for name in ("dated", "addressed")
)
_POSSIBLE_DIVIDER_RE = re.compile(r"[_-]{32}")
_DIVIDER_RE = re.compile(r"([^\n])\n{2,} ?[_-]{32,}")
_SOURCE_SPACING_RE = re.compile(r"[ \t]$|^[\u3000\u00a0]", re.MULTILINE)


class _BoundedEmailMessage:
    def __init__(
        self,
        text: str,
        *,
        header_regex: re.Pattern[str] = _LINEAR_HEADER_RE,
    ) -> None:
        self.text = text
        self.replies: list[EmailReply] = []
        self.header_regex = header_regex
        self._normalize_text()

    def _normalize_text(self) -> None:
        self.text = self.text.replace("\r\n", "\n")
        self.text = "\n".join(line.strip() for line in self.text.split("\n"))
        # Replace all Outlook underscore/dash dividers cleanly (matching _SourceOffsets).
        self.text = _DIVIDER_RE.sub(r"\1\n", self.text)

    def read(self) -> _BoundedEmailMessage:
        """Split ``self.text`` into reply parts by ``self.header_regex``.

        A dated or addressed attribution splits at its regex match start so an
        identical earlier line without a quote beneath it is never matched
        instead. Other headers keep sequential ``str.find`` lookup.
        """
        current_position = 0
        previous_header = ""
        for match in self.header_regex.finditer(self.text):
            for group, header in enumerate(match.groups(), start=1):
                if not header:
                    continue
                if group in _EXACT_GROUPS:
                    position = match.start(group)
                else:
                    position = self.text.find(
                        header, current_position + 1 if current_position > 0 else current_position
                    )
                reply = EmailReply(headers=previous_header, content=self.text[current_position:position])
                current_position = position if position >= 0 else 0
                previous_header = header
                if reply.content:
                    self.replies.append(reply)
        self.replies.append(
            EmailReply(headers=previous_header, content=self.text[current_position:])
        )
        return self


_HEADER_FLAGS = re.MULTILINE | re.IGNORECASE
_ATTRIBUTION_RE = re.compile(
    "|".join([
        _WROTE_HEADER, _LOCALIZED_WROTE_HEADER, _DATED_HEADER, _ADDRESSED_HEADER, _GENERIC_MAIL_SEPARATOR,
    ]),
    _HEADER_FLAGS,
)
_FIELD_RE = re.compile(
    _field_label("(" + _label_alternation(*OUTLOOK_HISTORY_LABELS) + r"|Organization)"), re.IGNORECASE,
)
_FIELD_BLOCK_RE = re.compile(_FROM_HEADER, _HEADER_FLAGS)
_MAIL_ADDRESS_RE = re.compile(_MAIL_ADDRESS)
_MAIL_DATE_RE = re.compile(_MAIL_DATE)
# English labels (#365) need no more than the fields themselves.
_ENGLISH_DATE_LABELS = frozenset({"sent", "date"})
_ENGLISH_ADDRESS_LABELS = frozenset({"to", "subject"})
_QUOTE_BELOW_RE = re.compile(
    r"\n(?:(?:" + _INDENT_MARKER + r")?" + _SP + r"*\n)*"
    r"(?:" + _INDENT_MARKER + r")?" + _SP + r"*>"
)


def _qualified_from_lines(lines: list[str]) -> set[int]:
    """Index From lines with both required fields later in the same run.

    An empty field may put its value on the following line. The base field
    pattern allows up to two whitespace characters before that value.
    Bold (``**Label:**``) and unbolded lines do not combine across styles.
    An unbolded run that needs a localized label for a required field also
    needs a value that only a mail header has, as in ``_MAIL_EVIDENCE``.
    Work backwards so even a long form with the same label costs one pass.
    """
    fields = [_FIELD_RE.match(line) for line in lines]
    bold = [_bold_header_field(line) is not None for line in lines]
    dated: set[int] = set()
    addressed: set[int] = set()
    english_dated: set[int] = set()
    english_addressed: set[int] = set()
    evident: set[int] = set()
    starts: set[int] = set()
    for i in reversed(range(len(lines))):
        field = fields[i]
        if field is None:
            continue
        following = i + 1
        value = lines[i][field.end():]
        if following < len(lines) and not fields[following] and not value.strip(" *"):
            if not lines[following] and following + 1 < len(lines) and not fields[following + 1]:
                following += 1
            value = lines[following]
            following += 1
        same_style = following < len(lines) and bold[following] == bold[i]
        name = field[1].casefold()
        label = _OUTLOOK_HEADER_FIELDS.get(name)
        for found, here in (
            (dated, label == "date"),
            (addressed, label in ("to", "subject")),
            (english_dated, name in _ENGLISH_DATE_LABELS),
            (english_addressed, name in _ENGLISH_ADDRESS_LABELS),
            (evident, bold[i] or label == "subject"
                or (label == "date" and _MAIL_DATE_RE.search(value) is not None)
                or (label in ("from", "to", "cc") and _MAIL_ADDRESS_RE.search(value) is not None)),
        ):
            if here or (same_style and following in found):
                found.add(i)
        english = name == "from" and i in english_dated and i in english_addressed
        if label == "from" and i in dated and i in addressed and (english or i in evident):
            starts.add(i)
    return starts


_INDENT_MARKER_RE = re.compile(r"^" + _INDENT_MARKER, re.MULTILINE)


class _FencedLines:
    """The closed code fences of a text in which indentation can be marked.

    ``spans`` are offsets in ``text``, from the start of the opening line to
    the end of the closing one.
    """

    __slots__ = ("spans", "_starts")

    def __init__(self, text: str) -> None:
        self.spans: list[tuple[int, int]] = []
        if may_contain_fence(text):
            plain = _INDENT_MARKER_RE.sub("", text)
            lines, plain_lines = text.split("\n"), plain.split("\n")
            starts = [0]
            plain_starts = [0]
            for line, plain_line in zip(lines, plain_lines, strict=True):
                starts.append(starts[-1] + len(line) + 1)
                plain_starts.append(plain_starts[-1] + len(plain_line) + 1)
            self.spans = [
                (starts[bisect_right(plain_starts, start) - 1], starts[bisect_right(plain_starts, end)] - 1)
                for start, end in fenced_spans(plain)
            ]
        self._starts = [start for start, _end in self.spans]

    def end_at(self, offset: int) -> int | None:
        """Where the fence that holds ``offset`` ends, or ``None`` outside one."""
        index = bisect_right(self._starts, offset) - 1
        return self.spans[index][1] if index >= 0 and offset < self.spans[index][1] else None


def _history_headers(text: str, start: int, fences: _FencedLines) -> Iterator[tuple[int, str, bool]]:
    """Every header from ``start`` on that does not begin inside a closed code fence."""
    while (match := _LINEAR_HEADER_RE.search(text, start)) is not None:
        # A field run can begin with the line break before its first line.
        line_start = match.start() + (text[match.start()] == "\n")
        if (end := fences.end_at(line_start)) is not None:
            start = end
            continue
        for group, header in enumerate(match.groups(), start=1):
            if header:
                yield match.start(group), header, bool(fences.spans) or group in _EXACT_GROUPS
        start = match.end()


def _plain_headers(text: str, *, in_history: bool = False) -> Iterator[tuple[int, str, bool]]:
    """Yield (offset, header, use matched offset) in base pattern priority.

    Only an accepted header consumes later line starts. A rejected attribution
    can wrap over another header; that line gets its own turn in the loop.
    When ``in_history`` is True, ``text`` is already inside reply history and
    retains base's reader boundaries from offset zero.

    A line inside a closed code fence never starts a header. In a text with a
    fence every offset is used as matched, since the same line can also stand
    inside the fence.
    """
    fences = _FencedLines(text)
    if in_history:
        yield from _history_headers(text, 0, fences)
        return
    lines = text.split("\n")
    if fences.spans:
        offset = 0
        for index, line in enumerate(lines):
            if fences.end_at(offset) is not None:
                lines[index] = "`" * len(line)  # Code: no field label, no attribution.
            offset += len(line) + 1
    starts = _qualified_from_lines(lines)
    offset = 0
    for index, line in enumerate(lines):
        start = offset
        offset += len(line) + 1
        if fences.spans and fences.end_at(start) is not None:
            continue
        match = None
        if index in starts:
            # The base field pattern can include the preceding newline, even
            # before a '>'-quoted field, unlike the attribution alternatives.
            field_start = max(0, start - 1)
            match = _FIELD_BLOCK_RE.match(text, field_start)
        if match is not None:
            yield match.start(), match[0], True
        else:
            match = _ATTRIBUTION_RE.match(text, start)
            if match is None:
                continue
            english = match[2] is not None
            if english and not (any(c.isdecimal() for c in line) or _QUOTE_BELOW_RE.match(text, match.end())):
                continue
            addressed = match["addressed"]
            yield (
                match.start("addressed") if addressed else start,
                addressed or match[0],
                bool(addressed or english or match["dated"] or fences.spans),
            )
        # The rest is already reply history. Preserve the base reader's
        # boundaries there (including headers embedded in quoted forwards).
        yield from _history_headers(text, match.end(), fences)
        return


class _SourceOffsets:
    """Map offsets in the reader's matching copy back to the body.

    Normalization strips individual lines, then replaces blank lines and
    a divider with a newline. Record both edits without changing what the
    header patterns see. The parser requests slice boundaries in source order.
    """

    def __init__(self, source: str) -> None:
        self.lines: list[tuple[int, int, int, int]] = []
        stripped = []
        raw = clean = 0
        for line in source.split("\n"):
            value = line.strip()
            stripped.append(value)
            self.lines.append((clean, raw, len(line) - len(line.lstrip()), len(line)))
            clean += len(value) + 1
            raw += len(line) + 1
        text = "\n".join(stripped)
        self.dividers: list[tuple[int, int]] = []
        removed = 0

        def remove_divider(match: re.Match[str]) -> str:
            nonlocal removed
            removed += len(match[0]) - 2
            self.dividers.append((match.end() - removed, removed))
            return match[1] + "\n"

        self.text = _DIVIDER_RE.sub(remove_divider, text)
        self.line = self.divider = 0
        self.removed = 0

    def original(self, offset: int) -> int:
        while self.divider < len(self.dividers) and self.dividers[self.divider][0] <= offset:
            self.removed = self.dividers[self.divider][1]
            self.divider += 1
        offset += self.removed
        while self.line + 1 < len(self.lines) and self.lines[self.line + 1][0] <= offset:
            self.line += 1
        start, raw, indent, length = self.lines[self.line]
        if offset == start:
            return raw
        if self.line + 1 == len(self.lines) or offset < self.lines[self.line + 1][0] - 1:
            return raw + indent + offset - start
        return raw + length


class _PlainEmailMessage(_BoundedEmailMessage):
    def __init__(self, text: str, *, in_history: bool = False) -> None:
        self._in_history = in_history
        self.source = ""
        self.offsets: _SourceOffsets | None = None
        super().__init__(text)

    def _normalize_text(self) -> None:
        self.source = self.text
        self.offsets = None
        spacing = _SOURCE_SPACING_RE.search(self.source)
        if spacing or _POSSIBLE_DIVIDER_RE.search(self.source):
            offsets = _SourceOffsets(self.source)
            self.text = offsets.text
            if spacing or offsets.dividers:
                self.offsets = offsets
            return
        super()._normalize_text()

    def read(self) -> _PlainEmailMessage:
        current = original = 0
        previous = ""
        for position, header, exact in _plain_headers(self.text, in_history=self._in_history):
            if not exact:
                position = self.text.find(header, current + bool(current))
            end = self.offsets.original(position) if self.offsets else position
            body = self.source[original:end] if self.offsets else self.text[current:position]
            reply = EmailReply(headers=previous, content=body)
            if self.text[current:position].strip():
                self.replies.append(reply)
            current = max(0, position)
            original = end
            previous = header
        body = self.source[original:] if self.offsets else self.text[current:]
        self.replies.append(EmailReply(headers=previous, content=body))
        return self


# Outlook-style reply separator line, which opens a From/Sent header block.
_OUTLOOK_SEPARATOR_RE = re.compile(
    r"^[ \t]*(?:_{20,}|-{3,}[ \t]*(?:" + "|".join(OUTLOOK_SEPARATOR_LABELS) + r")[ \t]*-{3,})[ \t\r]*$",
    re.IGNORECASE,
)
_OUTLOOK_HEADER_FIELDS = {
    label.casefold(): field
    for field, labels in OUTLOOK_HISTORY_LABELS.items()
    for label in labels
}
# Locale labels come from the shared table; Outlook headers accept both colon forms.
_OUTLOOK_HEADER_LABELS = _label_alternation(*OUTLOOK_HISTORY_LABELS)
_OUTLOOK_HEADER_RE = re.compile(
    r"^[ \t]*\*{0,2}(?P<label>" + _OUTLOOK_HEADER_LABELS + r")\*{0,2}[ \t\u00a0]?[:：]\*{0,2}",
    re.IGNORECASE,
)
# A fenced code delimiter: three or more backticks or tildes.
_FENCE_RE = re.compile(r"[ \t]*(`{3,}|~{3,})")
# A label in balanced bold at column zero, colon inside or outside: ``**From:**``
# or ``**From**:``.
_BOLD_HEADER_LABEL_RE = re.compile(
    r"\*\*(?P<label>" + _OUTLOOK_HEADER_LABELS + r")"
    r"(?:[ \t\u00a0]?[:：]\*\*|\*\*[ \t\u00a0]?[:：])",
    re.IGNORECASE,
)
# Defense-in-depth budget on long whitespace runs (retained from the
# mail-parser-reply 1.36 era, whose unanchored ``\s*^`` signature and
# ``\n{2,} ?[_-]{32,}`` patterns took quadratic time on repeated whitespace
# runs; see docs/reference/contracts-core.md). Budget squared lengths, not just
# the longest run. Runs up to 64 characters are cheap ordinary spacing.
# Check the indentation-protected input: sentinel-separated blank indented
# lines are fast, as are long prose lines with short runs between words.
_REPLY_PARSER_WHITESPACE_FLOOR = 64
_REPLY_PARSER_WHITESPACE_BUDGET = 1024 * 1024
_WHITESPACE_RUN_RE = re.compile(r"\s+")
# One ``>`` quote level, removed from the body of a quoted forward.
_QUOTE_LEVEL_RE = re.compile(r"(?m)^[ \t]*>[ \t]?")
# Upper bound on plain-text forward sections, matching the HTML segmenter.
_MAX_FORWARD_SECTIONS = 64
# Nested quoted forwards are found by searching each quoted body again; the
# characters searched across those searches stay within this multiple of the
# input length, or the floor when that is larger, so deep quoting costs linear
# time while ordinary chains still split fully.
_NESTED_SCAN_BUDGET_FACTOR = 4
_NESTED_SCAN_BUDGET_FLOOR = 1_000_000
_DEFAULT_INDENT_SENTINEL = f"{_INDENT_SENTINEL_PREFIX}0{_INDENT_SENTINEL_SUFFIX}"


def _indentation_sentinel(text: str) -> str:
    if _DEFAULT_INDENT_SENTINEL not in text:
        return _DEFAULT_INDENT_SENTINEL
    while True:
        sentinel = f"{_INDENT_SENTINEL_PREFIX}{secrets.token_hex(16)}{_INDENT_SENTINEL_SUFFIX}"
        if sentinel not in text:
            return sentinel


def _protect_leading_indentation(text: str, *, sentinel: str) -> str:
    """Keep Markdown indentation intact across reply-parser normalization."""
    return "\n".join(
        f"{sentinel}{line}" if line.startswith((" ", "\t")) else line
        for line in text.split("\n")
    )


def parse_email_replies(text: str) -> list[EmailReply]:
    """Read content/headers with the bounded reply parser.

    Recognizes English headers, plus the attribution lines in
    ``_LOCALIZED_WROTE_HEADER`` and ``_DATED_HEADER`` and the Outlook field
    labels of every locale in ``OUTLOOK_HISTORY_LABELS``.

    Plain-text callers also use ``_parse_text_replies`` with the existing
    whitespace-run guard as defense in depth.
    """
    return _read_email_replies(text, budget=None)


class _WhitespaceBudget:
    """Squared long-run whitespace work left for one message's parser calls."""

    def __init__(self) -> None:
        self.remaining = _REPLY_PARSER_WHITESPACE_BUDGET


def _read_email_replies(
    text: str, *, budget: _WhitespaceBudget | None, in_history: bool = False,
) -> list[EmailReply]:
    sentinel = _indentation_sentinel(text)
    protected_text = _protect_leading_indentation(text, sentinel=sentinel)
    if budget is not None:
        whitespace_work = 0
        for match in _WHITESPACE_RUN_RE.finditer(protected_text):
            length = match.end() - match.start()
            if length > _REPLY_PARSER_WHITESPACE_FLOOR:
                whitespace_work += length * length
                if whitespace_work > budget.remaining:
                    return []
        budget.remaining -= whitespace_work
    if budget is not None:
        message = _PlainEmailMessage(
            protected_text, in_history=in_history,
        ).read()
    else:
        message = _BoundedEmailMessage(
            protected_text, header_regex=_LINEAR_HEADER_RE,
        ).read()

    replies = list(message.replies)
    for reply in replies:
        reply.content = str(reply.content or "").replace(sentinel, "")
    return replies


def _parse_text_replies(
    text: str, budget: _WhitespaceBudget | None = None, *, in_history: bool = False,
) -> list[EmailReply]:
    """Bound the plain-text path, whose no-split fallback keeps the full body.

    Keep this policy separate from HTML's shared parser: its caller can try
    other splitters after no split, which need not retain an arbitrary prefix.
    Pass one budget to every call for a message so slices cannot each spend it.
    """
    return _read_email_replies(text, budget=budget or _WhitespaceBudget(), in_history=in_history)


def _outlook_block_ends_at(lines: list[str], last: int) -> bool:
    """True when ``lines[last]`` closes a separator + From/Sent header block."""
    first = last
    labels: set[str] = set()
    while first >= 0:
        match = _OUTLOOK_HEADER_RE.match(lines[first])
        if match is None:
            break
        field = _OUTLOOK_HEADER_FIELDS.get(match.group("label").casefold())
        if field is None:
            return False
        labels.add(field)
        first -= 1
    if not {"from", "date"} <= labels:
        return False
    while first >= 0 and not lines[first].strip():
        first -= 1
    return first >= 0 and _OUTLOOK_SEPARATOR_RE.match(lines[first]) is not None


def is_outlook_separator_line(line: str) -> bool:
    """True for an underscore or localized dashed ``Original Message`` line."""
    return _OUTLOOK_SEPARATOR_RE.match(line) is not None


def _outlook_history_boundaries(
    source: str, *, column_zero: bool = False
) -> Iterator[tuple[int, int]]:
    """Offsets of each separator and qualified From/Date block.

    Structural splitting requires column zero; the older forward-history
    guard retains its existing indentation tolerance. Lines inside a closed
    code fence are not read.
    """
    lines = source.split("\n")
    fences = _FencedLines(source)
    offset = 0
    for index, line in enumerate(lines):
        if _OUTLOOK_SEPARATOR_RE.match(line) and fences.end_at(offset) is None and not (
            column_zero and line.startswith((" ", "\t"))
        ):
            block_start = index + 1
            while block_start < len(lines) and not lines[block_start].strip():
                block_start += 1
            block_end = block_start
            while block_end < len(lines) and _OUTLOOK_HEADER_RE.match(lines[block_end]):
                block_end += 1
            if (
                block_end > block_start
                and _outlook_block_ends_at(lines, block_end - 1)
                and not (
                    column_zero
                    and any(part.startswith((" ", "\t")) for part in lines[block_start:block_end])
                )
            ):
                header_offset = offset + sum(len(part) + 1 for part in lines[index:block_start])
                yield offset, header_offset
        offset += len(line) + 1


def _bold_header_field(line: str) -> str | None:
    """The Outlook field of a bold label line at column zero (``**From:**``)."""
    match = _BOLD_HEADER_LABEL_RE.match(line)
    return _OUTLOOK_HEADER_FIELDS.get(match.group("label").casefold()) if match else None


def _bold_header_blocks(source: str, *, require_recipient: bool = True) -> Iterator[int]:
    """Offsets of bold From + Sent/Date blocks with a To or Subject field.

    Outlook and Windows Mail HTML replies set the header block apart with a
    border, not a separator line; the Markdown projection keeps only the bold
    labels. Plain-text Outlook history still needs its separator line. Lines
    inside fenced code are not scanned.
    """
    lines = source.split("\n")
    offset = 0
    fence = ""
    # Index each contiguous bold block once, including very long label runs.
    recipient = False
    qualified = set()
    for index in reversed(range(len(lines))):
        field = _bold_header_field(lines[index])
        if field is None:
            recipient = False
        elif field in {"to", "subject"}:
            recipient = True
        elif field == "date" and (recipient or not require_recipient):
            qualified.add(index)
    for index, line in enumerate(lines[:-1]):
        opener = _FENCE_RE.match(line)
        if fence:
            # Only a run of the opening character, at least as long, with
            # nothing after it closes the block.
            if (
                opener
                and opener.group(1).startswith(fence[0])
                and len(opener.group(1)) >= len(fence)
                and not line[opener.end():].strip()
            ):
                fence = ""
        elif opener:
            fence = opener.group(1)
        elif (
            _bold_header_field(line) == "from"
            and index + 1 in qualified
        ):
            yield offset
        offset += len(line) + 1


def _history_bold_blocks(
    source: str, *, first_structural: int | None = None,
) -> Iterator[int]:
    """Offsets of bold header blocks that open reply history.

    A 3+-field bold block (From + Sent/Date + To/Subject) always opens history.
    A 2-field bold From + Sent/Date pair opens history only once an earlier
    accepted boundary has already started reply history.
    """
    qualified = set(_bold_header_blocks(source))
    earliest = min(qualified, default=len(source))
    if first_structural is not None:
        earliest = min(earliest, first_structural)
    checked = 0
    in_history = False
    for start in _bold_header_blocks(source, require_recipient=False):
        if start in qualified:
            yield start
            continue
        if start > earliest:
            in_history = True
        if not in_history:
            in_history = _has_reply_header(source[checked:start])
            checked = start
        if in_history:
            yield start


def _separator_in_reply_history(prefix: str) -> bool:
    """True when a plain-text separator sits inside reply history.

    ``prefix`` is the text before the separator line. Walking back over blank
    and ``>``-quoted lines, the separator is reply history only when the
    line reached is a reply attribution the reply parser recognizes
    ("On ... wrote:" or its localized form) or closes an Outlook ``____`` /
    ``-----Original Message-----`` + From/Sent header block, or when a bold
    From/Sent block without a separator comes before it. A ``>`` line or
    attribution-like line in the forwarder's own note, followed by ordinary
    text, does not count.
    """
    lines = prefix.split("\n")
    last = len(lines) - 1
    while last >= 0 and (not lines[last].strip() or lines[last].lstrip().startswith(">")):
        last -= 1
    if last < 0:
        return False
    # Outlook history is unquoted, so everything after its separator +
    # From/Sent block, or after its bold block without a separator, is reply
    # history.
    if (
        next(_outlook_history_boundaries(prefix), None) is not None
        or next(_history_bold_blocks(prefix), None) is not None
    ):
        return True
    if _OUTLOOK_HEADER_RE.match(lines[last]):
        return _outlook_block_ends_at(lines, last)
    tail = lines[last].strip()
    if not tail.endswith((":", "：")):
        return False
    for reply in _parse_text_replies(prefix)[1:]:
        header_lines = [line.strip() for line in str(reply.headers or "").splitlines() if line.strip()]
        if (
            header_lines
            and header_lines[-1] == tail
            and not _OUTLOOK_HEADER_RE.match(header_lines[0])
        ):
            return True
    return False


def _previous_nonblank_line(source: str, start: int) -> str:
    end = start
    while end > 0:
        line_start = source.rfind("\n", 0, end - 1) + 1
        stripped = source[line_start:end].strip()
        if stripped:
            return stripped
        end = line_start
    return ""


def _has_reply_header(source: str) -> bool:
    """Classify a candidate region without spending the reply reader's budget."""
    if next(_bold_header_blocks(source), None) is not None or next(_outlook_history_boundaries(source), None):
        return True
    sentinel = _indentation_sentinel(source)
    protected = _protect_leading_indentation(source, sentinel=sentinel)
    text = _DIVIDER_RE.sub(r"\1\n", "\n".join(line.strip() for line in protected.split("\n")))
    return next(_plain_headers(text), None) is not None


def _forward_markers(source: str, normalized: str) -> Iterator[re.Match[str]]:
    """Forward markers in ``normalized`` text that are not inside a closed code fence."""
    fences = _FencedLines(source)
    for match in FORWARD_MARKER_RE.finditer(normalized):
        if fences.end_at(match.start()) is None:
            yield match


def _forward_matches(
    source: str, *, quoted_forwards: bool, authored_notes: bool = False,
) -> list[re.Match[str]]:
    """Header-backed forward markers, excluding markers inside quoted history."""
    normalized = normalize_marker_text(source)
    matches = []
    checked = 0
    in_history = False
    for match in _forward_markers(source, normalized):
        quoted = bool(match.group("quote"))
        if quoted and not quoted_forwards:
            continue
        if not followed_by_header_line(normalized, match.end(), quoted=quoted):
            continue
        if quoted:
            previous = _previous_nonblank_line(source, match.start())
            if previous.startswith(">"):
                continue
            if previous.endswith(":"):
                if not authored_notes or not match[0].rstrip().endswith((":", "：")) or in_history:
                    continue
                # Include the marker as quote evidence for an undated or
                # addressed attribution. Each prefix ends at the next marker,
                # so a message with many colon-ending notes is scanned once.
                in_history = _has_reply_header(source[checked:match.end()])
                checked = match.start()
                if in_history:
                    continue
        matches.append(match)
    return matches


def _forward_sections(source: str, matches: list[re.Match[str]]) -> list[tuple[str, str, bool]]:
    """``(marker, body, quoted)`` per match; a quoted body loses one ``>`` level."""
    sections: list[tuple[str, str, bool]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
        forwarded = source[match.end() : end]
        marker = match.group(0).strip()
        quote = match.group("quote")
        if quote:
            forwarded = _QUOTE_LEVEL_RE.sub("", forwarded)
            marker = marker[len(quote) :].strip()
        sections.append((marker, forwarded.strip(), bool(quote)))
    return sections


def _split_nested_quoted_forwards(
    sections: list[tuple[str, str, bool]], *, scan_budget: int
) -> list[tuple[str, str, bool]]:
    """Split forwards nested inside ``>``-quoted forwards into their own sections.

    Apple Mail quotes each nested plain-text forward one level deeper, so a
    nested marker only opens a quote block once the outer level is removed.
    Each quoted body is searched again until no nested forward remains,
    ``_MAX_FORWARD_SECTIONS`` is reached, or the next search would take the
    characters searched past ``scan_budget``. Once the budget would be
    exceeded no further body is searched; anything not split stays in the
    enclosing section's body.
    """
    result: list[tuple[str, str, bool]] = []
    pending = list(reversed(sections))
    scanned = 0
    exhausted = False
    while pending:
        marker, body, quoted = pending.pop()
        remaining = _MAX_FORWARD_SECTIONS - (len(result) + len(pending) + 1)
        if quoted and remaining > 0 and not exhausted:
            if scanned + len(body) > scan_budget:
                # Budget spent: this and every later section keep their text.
                exhausted = True
            else:
                scanned += len(body)
                # Admit only as many nested forwards as the section cap allows;
                # the rest stay in the last admitted section's body, in order.
                nested = _forward_matches(body, quoted_forwards=True)[:remaining]
                if nested and not _separator_in_reply_history(body[: nested[0].start()]):
                    result.append((marker, body[: nested[0].start()].strip(), quoted))
                    pending.extend(reversed(_forward_sections(body, nested)))
                    continue
        result.append((marker, body, quoted))
    return result


def _authored_forward_suffix(source: str, marker: re.Match[str]) -> int | None:
    """Start of the sender's postscript to a single quoted Apple Mail forward.

    Include its preceding newline so cleanup sees a signature or disclaimer
    on the first line. Any evidence of another quote or forward leaves the
    original forward section intact, including its nested-section limits.
    """
    if not marker.group("quote") or not marker[0].rstrip().endswith((":", "：")):
        return None
    normalized = normalize_marker_text(source)
    markers = _forward_markers(source, normalized)
    if next(markers).start() != marker.start() or next(markers, None) is not None:
        return None
    start = marker.end()
    lines_after = source[start:].split("\n")
    idx = 0
    if lines_after and not lines_after[0].strip():
        start += len(lines_after[0]) + 1
        idx = 1
    while idx < len(lines_after) and lines_after[idx].startswith(">"):
        start += len(lines_after[idx]) + 1
        idx += 1
    while idx < len(lines_after) and not lines_after[idx].strip():
        start += len(lines_after[idx]) + 1
        idx += 1
    if idx >= len(lines_after):
        return None
    # A quoted marker can qualify at base through an *unquoted* header.
    # Keep that marker with its header and payload.
    if not followed_by_header_line(normalized[:start], marker.end(), quoted=True):
        return None
    suffix = source[start:]
    if any(
        line.lstrip().startswith(">") or is_outlook_separator_line(line)
        for line in suffix.split("\n")
    ) or next(_bold_header_blocks(suffix, require_recipient=False), None) is not None:
        return None
    if _has_reply_header(suffix) or _has_reply_header(source[:marker.start()]):
        return None
    return start - 1


def _segment_forwarded_message(
    source: str, *, split_forwards: bool = False, quoted_forwards: bool = False
) -> ConversationResult | None:
    # Quoted (Apple Mail) markers are always split out for structured output;
    # latest mode takes them only when the caller asks (text/plain sources).
    matches = _forward_matches(source, quoted_forwards=quoted_forwards or split_forwards, authored_notes=True)
    if not matches or _separator_in_reply_history(source[: matches[0].start()]):
        return None
    suffix = _authored_forward_suffix(source, matches[0]) if len(matches) == 1 else None
    if not split_forwards:
        # One header/body pair holding everything after the first marker keeps
        # latest-mode output byte-identical to the pre-split renderer.
        matches = matches[:1]

    before = source[: matches[0].start()].strip()

    zones: list[ConversationZone] = []
    if before:
        zones.append(
            ConversationZone(
                kind=ZoneKind.BODY,
                content=before,
                source_kind="plain",
                confidence=0.8,
            )
        )

    if suffix is not None:
        zones.append(ConversationZone(
            kind=ZoneKind.BODY, content=source[suffix:], source_kind="plain", confidence=0.8,
        ))
        source = source[:suffix]
    sections = _forward_sections(source, matches)
    if split_forwards:
        sections = _split_nested_quoted_forwards(
            sections,
            scan_budget=max(_NESTED_SCAN_BUDGET_FACTOR * len(source), _NESTED_SCAN_BUDGET_FLOOR),
        )
    for marker, forwarded, _quoted in sections:
        zones.append(
            ConversationZone(
                kind=ZoneKind.FORWARD_HEADER,
                content=marker,
                source_kind="plain",
                confidence=0.9,
            )
        )

        if forwarded:
            zones.append(
                ConversationZone(
                    kind=ZoneKind.FORWARDED_BODY,
                    content=forwarded,
                    source_kind="plain",
                    confidence=0.85,
                )
            )

    return ConversationResult(zones=zones, client_hint="generic")


# A line that starts a signature or footer rather than a reply paragraph.
# HTML-derived text has its leading marker Markdown-escaped (``\--``, ``\___``).
_TRAILER_START_RE = re.compile(r"^\\?(?:--[ \t]*|[_\-=*~]{3,}[ \t]*)$")
_ONE_QUOTE_LEVEL_RE = re.compile(r"^>[ \t]?")
_LINE_QUOTE_LEVEL_RE = re.compile(r"(?m)^>[ \t]?")


def _interleaved_runs(
    source: str, replies: list[EmailReply]
) -> tuple[str, str, list[tuple[bool, str]], bool] | None:
    """Split an inline-answered reply into quoted and authored runs.

    Returns ``(before, attribution, runs, attribution_quoted)`` when the text
    under the first "On ... wrote:" line (or its localized form) is
    ``>``-quoted and the sender wrote unquoted paragraphs between or below
    the quoted ones. Each run is ``(quoted, text)`` in source order; quoted
    text has one ``>`` level removed. Apple Mail puts the attribution inside
    the quote, as its first quoted line; then ``attribution_quoted`` is True,
    the attribution opens the first quoted run and is returned without its
    ``>`` marker.

    Returns ``None``, leaving the reply parser's split in place, when the
    history is not ``>``-quoted (Outlook blocks, a second unquoted
    attribution) or when the only unquoted text under the quote is a
    signature or footer.
    """
    # The attribution opens the second reply, or the first when the message
    # starts with it (a reply written entirely below the quote).
    first = next((index for index, reply in enumerate(replies[:2]) if reply.headers), None)
    if first is None:
        return None
    attribution = str(replies[first].headers).strip()
    # A quoted attribution counts only one quote level deep and only as the
    # first line of its quote (checked once the line is found below).
    attribution_quoted = attribution.startswith(">") and not _ONE_QUOTE_LEVEL_RE.sub(
        "", attribution
    ).startswith(">")
    if (
        not attribution
        or (attribution.startswith(">") and not attribution_quoted)
        or _OUTLOOK_HEADER_RE.match(attribution)
        or any(
            not str(reply.headers or "").lstrip().startswith(">")
            for reply in replies[first + 1:]
        )
    ):
        return None
    # The attribution line the quote follows, which may be indented; an
    # earlier line with the same text and no quote under it is not the one.
    # Nor is a copy inside a code fence.
    fences = _FencedLines(source)
    found = next((
        match
        for match in re.finditer(
            r"^[^\S\n]*(" + re.escape(attribution) + r")(?=[^\S\n]*(?:\n[^\S\n]*)*\n>)",
            source,
            re.MULTILINE,
        )
        if fences.end_at(match.start(1)) is None
    ), None)
    if found is None:
        return None
    start = found.start(1)
    if attribution_quoted and _previous_nonblank_line(source, start).startswith(">"):
        return None
    lines = source[start if attribution_quoted else found.end(1):].split("\n")

    def quoted(index: int) -> bool:
        return 0 <= index < len(lines) and lines[index].startswith(">")

    runs: list[tuple[bool, list[str]]] = []
    for index, line in enumerate(lines):
        if not line.strip():
            if runs:
                runs[-1][1].append("")
            continue
        is_quoted = quoted(index)
        if (
            not is_quoted and quoted(index - 1) and quoted(index + 1)
            and MARKED_LINE_RE.match(line) is None
        ):
            # No blank line on either side: a mailer wrapped a long quoted
            # line and left the remainder bare, or a quoted marker lost its
            # prefix. An answer is set off by a blank line or ends the text.
            is_quoted = True
            line = f"> {line}"
        if not runs:
            if not is_quoted:
                return None
            runs.append((True, []))
        elif runs[-1][0] != is_quoted:
            runs.append((is_quoted, []))
        runs[-1][1].append(_ONE_QUOTE_LEVEL_RE.sub("", line) if is_quoted else line)

    if not any(
        not is_quoted and not _TRAILER_START_RE.match(run[0]) for is_quoted, run in runs
    ):
        return None
    before = source[:start].strip()
    if attribution_quoted:
        attribution = _LINE_QUOTE_LEVEL_RE.sub("", attribution)
    runs_text = [(is_quoted, "\n".join(run).strip()) for is_quoted, run in runs]
    return before, attribution, runs_text, attribution_quoted


def _interleaved_zones(
    source: str, replies: list[EmailReply], budget: _WhitespaceBudget
) -> list[ConversationZone] | None:
    """Zones for a reply answered inline, or ``None`` when it is not one.

    Authored paragraphs become BODY zones. A quoted run that the sender
    answered becomes a QUOTED zone marked ``inline_quote``, which the renderer
    keeps in place as a blockquote in every thread mode. Quoted text below the
    last authored paragraph is ordinary history and goes through the reply
    parser as before.
    """
    found = _interleaved_runs(source, replies)
    if found is None:
        return None
    before, attribution, runs, attribution_quoted = found
    last_authored = max(index for index, (is_quoted, _text) in enumerate(runs) if not is_quoted)

    def zone(kind: ZoneKind, content: str, **metadata: str) -> ConversationZone:
        return ConversationZone(
            kind=kind, content=content, source_kind="plain", confidence=0.8, metadata=metadata,
        )

    head = before if attribution_quoted else f"{before}\n\n{attribution}".strip()
    zones = [zone(ZoneKind.BODY, head)] if head else []
    for is_quoted, text in runs[:last_authored + 1]:
        if not text:
            continue
        if is_quoted:
            zones.append(
                zone(ZoneKind.QUOTED, text, inline_quote="true", inline_attribution=attribution)
            )
        else:
            zones.append(zone(ZoneKind.BODY, text))
    trailing = "\n\n".join(text for _quoted, text in runs[last_authored + 1:] if text)
    if trailing:
        history = "\n".join([attribution, *(f"> {line}" if line else ">" for line in trailing.split("\n"))])
        for reply in _parse_text_replies(history, budget) or [EmailReply(content=history)]:
            content = str(reply.content or "").strip()
            if content:
                zones.append(zone(ZoneKind.QUOTED, content))
    return zones


def segment_text_conversation(
    text: str, *, split_forwards: bool = False, quoted_forwards: bool = False
) -> ConversationResult:
    """Split plain text into body and quoted conversation zones.

    With ``split_forwards`` each forward marker starts its own header/body
    zone pair; otherwise everything after the first marker is one pair.
    ``quoted_forwards`` also keeps a ``>``-quoted (Apple Mail) forward that
    opens a quote block when ``split_forwards`` is off.
    """
    # Normalize before either forward segmentation or reply parsing sees the body.
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    source = normalized.strip()
    if not source:
        return ConversationResult(zones=[])

    forwarded = _segment_forwarded_message(
        source, split_forwards=split_forwards, quoted_forwards=quoted_forwards
    )
    if forwarded is not None:
        return forwarded

    history: list[EmailReply] = []
    # Check columns before outer whitespace trimming can erase indentation
    # from a separator at the very beginning of the message.
    leading = len(normalized) - len(normalized.lstrip())
    outlook_raw = list(_outlook_history_boundaries(normalized, column_zero=True))
    boundaries = [
        (separator - leading, header - leading)
        for separator, header in outlook_raw
    ]
    # A bold block right under a separator already starts that boundary.
    headers = {header for _separator, header in boundaries}
    first_outlook = min((sep for sep, _hdr in outlook_raw), default=len(normalized))
    for start in _history_bold_blocks(normalized, first_structural=first_outlook):
        rel = start - leading
        if rel not in headers:
            boundaries.append((rel, rel))
    boundaries.sort()
    authored = source[:boundaries[0][0]].strip() if boundaries else source
    # The latest message spends the shared budget first; history slices that
    # would exceed what remains stay raw QUOTED zones.
    budget = _WhitespaceBudget()
    replies = _parse_text_replies(authored, budget) if authored else []
    for index, (_separator_start, header_start) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else len(source)
        # Consume each structural separator, then retain base reply splitting
        # within its block (already inside reply history).
        quoted = source[header_start:end]
        history.extend(
            _parse_text_replies(quoted, budget, in_history=True) or [EmailReply(content=quoted)]
        )
    source = authored

    zones: list[ConversationZone] = _interleaved_zones(source, replies, budget) or []

    if zones:
        pass
    elif replies:
        body = str(replies[0].content or "").strip()
        if body:
            zones.append(
                ConversationZone(
                    kind=ZoneKind.BODY,
                    content=body,
                    source_kind="plain",
                    confidence=0.8,
                )
            )

        for reply in replies[1:]:
            quoted = str(reply.content or "").strip()
            if quoted:
                zones.append(
                    ConversationZone(
                        kind=ZoneKind.QUOTED,
                        content=quoted,
                        source_kind="plain",
                        confidence=0.8,
                    )
                )
    elif source:
        zones.append(
            ConversationZone(
                kind=ZoneKind.BODY,
                content=source,
                source_kind="plain",
                confidence=0.7,
            )
        )

    for reply in history:
        quoted = str(reply.content or "").strip()
        if quoted:
            zones.append(
                ConversationZone(
                    kind=ZoneKind.QUOTED,
                    content=quoted,
                    source_kind="plain",
                    confidence=0.8,
                )
            )

    return ConversationResult(
        zones=zones,
        client_hint="generic",
        fallback_used="plain_text_reply_parser",
    )
