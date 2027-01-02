"""Attribution-line parsing for quoted reply blocks."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from dead_letter.core.forwarding import (
    CHINESE_WROTE,
    CLOCK_TIME,
    JAPANESE_MESSAGE_SUFFIX,
    NUMERIC_OR_YEAR_DATE,
    OUTLOOK_HISTORY_LABELS,
    RUSSIAN_DATE,
    RUSSIAN_WROTE,
    east_asian_timestamp,
    parse_forward_headers,
)
from dead_letter.core.types import ConversationZone, ConvertOptions, ThreadMode, ZoneKind

_LOGGER = logging.getLogger("dead_letter.core.attribution")


@dataclass(slots=True)
class AttributionMetadata:
    from_: str | None = None
    date: str | None = None
    subject: str | None = None


@dataclass(slots=True)
class AttributionMatch:
    metadata: AttributionMetadata
    consumed_end: int
    matched_text: str


_WHITESPACE_RE = re.compile(r"\s+")
# Some patterns backtrack on ambiguous whitespace. Bound their input centrally,
# including callers that pass an entire quoted body, not just an HTML line.
_MAX_ATTRIBUTION_CHARS = 1000
# The Outlook block is linear (possessive per-line fields), so it gets a wider
# window: long To:/Cc: recipient lists routinely exceed the 1000-char budget.
_MAX_OUTLOOK_BLOCK_CHARS = 64 * 1024


# Apple Mail: "On Mar 5, 2026, at 10:23 AM, Alice <alice@example.com> wrote:"
_APPLE_MAIL = re.compile(
    r"^On (?P<date>[A-Za-z]{3}\s+\d{1,2},?\s+\d{4},?\s+at\s+[\d:]+\s*(?:AM|PM)?),\s+"
    r"(?P<from_>[^\n]+?(?:<[^>]+>)?)\s+wrote[:：]\s*$",
    re.MULTILINE,
)

_LINKED_ADDRESS = r"<<([^<>\s@]+@[^<>\s@]+)>>"
_LINKED_ADDRESS_RE = re.compile(_LINKED_ADDRESS)

# Gmail short + line-wrapped:
# "On Thu, Mar 5, 2026 at 10:23 AM Alice <alice@example.com> wrote:"
# "On Wed, Mar 16, 2016 at 12:49 AM, Foo Bar <foo@bar.example> wrote:"
# Allows the sender to span a newline (Gmail line-wraps long names).
_GMAIL_SHORT = re.compile(
    r"^On (?P<date>[A-Za-z]{3},?\s++[A-Za-z]{3}\s++\d{1,2},?\s++\d{4}"
    r"(?:,?\s++at\s++[\d:]++(?:\s*+(?:AM|PM|am|pm)\b)?+)?+),?\s++"
    rf"(?P<from_>[^<]*?(?:{_LINKED_ADDRESS}|<[^>]+>)?)\s+wrote[:：]\s*$",
    re.MULTILINE,
)

# Outlook block — supports plain and markdown-bold projections. The label part
# of each line is wrapped in \*{0,2} so html_to_markdown's bold variant matches
# too. Allows up to 8 intermediate header lines (Cc:, Bcc:, Attachments:, etc.)
# between To: and Subject:. Field values are possessive and never cross a line,
# so matching is linear; _normalize_field trims the captured values. The labels
# are those of every locale in OUTLOOK_HISTORY_LABELS, with an ASCII or
# full-width colon and an optional space before it (French "De :").
_COLON = r"\*{0,2}[ \t\u00a0]?[:：]\*{0,2}[ \t\u00a0]*+"


def _outlook_label(field: str) -> str:
    labels = sorted(OUTLOOK_HISTORY_LABELS[field], key=len, reverse=True)
    return r"\*{0,2}(?:" + "|".join(map(re.escape, labels)) + r")" + _COLON


_OUTLOOK_BLOCK = re.compile(
    r"^" + _outlook_label("from") + r"(?P<from_>[^\n]*+)\s*\n"
    + _outlook_label("date") + r"(?P<date>[^\n]*+)\s*\n"
    + _outlook_label("to") + r"[^\n]*+\s*\n"
    r"(?:\*{0,2}[^\W\d_][\w-]*+(?: [\w-]++)?" + _COLON + r"[^\n]*+\s*\n){0,8}?"
    + _outlook_label("subject") + r"(?P<subject>[^\n]*+)\s*\n",
    re.MULTILINE,
)

# German: "Am <date> schrieb <sender>:"
# The sender may wrap once, as Gmail does inside a long "<address>".
_GERMAN = re.compile(
    r"^Am\s+(?P<date>[^\n]+?)\s+schrieb\s+(?P<from_>[^\n]+?(?:\n[^\n]+?)?)[:：]\s*$",
    re.MULTILINE,
)

# French: "Le <date>, <sender> a écrit :"
# Date can contain commas (e.g., "jeu., 5 mars 2026 à 10:23"); the sender group
# disallows commas to anchor the split unambiguously.
_FRENCH = re.compile(
    r"^Le\s+(?P<date>.+?),\s+(?P<from_>[^,\n]+?(?:<[^>]+>)?)\s+a\s+[ée]crit\s*[:：]\s*$",
    re.MULTILINE,
)

# Spanish: "El <date>, <sender> escribió:"
_SPANISH = re.compile(
    r"^El\s+(?P<date>.+?),\s+(?P<from_>[^,\n]+?(?:<[^>]+>)?)\s+escribi[óo]\s*[:：]\s*$",
    re.MULTILINE,
)

# Dutch, Italian, Japanese, Simplified Chinese and Russian. Each needs a digit
# or a date in a mailer's form, and the sender may wrap once. A captured field
# starts and ends at a non-space character and the white space between fields
# is possessive, so a long run of spaces is read once per pattern.
_HAS_DIGIT = r"(?=[^\n]*\d)"
_DATE_UNTIL_KEYWORD = r"(?P<date>\S[^\n]*?)(?<=\S)"
_SENDER = r"(?P<from_>\S[^\n]*?(?:\n[^\n]+?)?)(?<=\S)"

# "Op <date> schreef <sender>:"
_DUTCH = re.compile(
    r"^Op\s++" + _HAS_DIGIT + _DATE_UNTIL_KEYWORD + r"\s++schreef\s++" + _SENDER + r"\s?[:：]\s*$",
    re.MULTILINE,
)
# "Op <date> heeft <sender> (het volgende) geschreven:"
_DUTCH_PERFECT = re.compile(
    r"^Op\s++" + _HAS_DIGIT + _DATE_UNTIL_KEYWORD + r"\s++heeft\s++" + _SENDER
    + r"\s++(?:het\s++volgende\s++)?geschreven\s?[:：]\s*$",
    re.MULTILINE,
)
# "Il (giorno) <date>(,) <sender> ha scritto:". Gmail puts no comma between the
# two, so the date ends at its clock time, else at its year, else at a comma.
_ITALIAN = re.compile(
    r"^Il\s++(?:giorno\s++)?(?P<date>[^\n]{0,60}?" + CLOCK_TIME + r"(?:\s[+-]\d{4})?"
    r"|(?![^\n]*" + CLOCK_TIME + r")[^\n]{0,60}?" + NUMERIC_OR_YEAR_DATE
    + r"|[^\n,\d]*\d[^\n,]*(?=,)),?\s++" + _SENDER + r"\s++ha\s++scritto\s?[:：]\s*$",
    re.MULTILINE,
)
_EAST_ASIAN_DATE = r"(?P<date>" + east_asian_timestamp(r"\s") + r")"
# "<date> <sender><address>:" or "<date> <sender>のメッセージ：" (Gmail, Apple Mail)
_JAPANESE = re.compile(
    r"^" + _EAST_ASIAN_DATE + r"[,，、]?\s*+(?:"
    + _SENDER + r"\s*+" + JAPANESE_MESSAGE_SUFFIX
    + r"|(?P<address>[^\n]*?(?:\n[^\n]*?)?@[^\n]*>)(?:\s*+" + JAPANESE_MESSAGE_SUFFIX + r")?"
    r")\s*+[:：]\s*$",
    re.MULTILINE,
)
# "<date> <clock time> <name>:" has no keyword or address. The name holds no
# sentence or list punctuation; callers that remove text need a quote below.
_JAPANESE_BARE = re.compile(
    r"^(?P<date>" + east_asian_timestamp(r"[^\S\n]", timed=True)
    + r")[,，、]?[^\S\n]*+(?P<from_>[^\s。、，,:：][^\n。、，,:：]{0,63}?)[^\S\n]?[:：]\s*$",
    re.MULTILINE,
)
# "在 <date>，<sender> 写道：" and "<date>，<sender> 写道："
_CHINESE = re.compile(
    r"^(?:在\s*+)?" + _EAST_ASIAN_DATE + r"[,，]?\s*+" + _SENDER + r"\s*+" + CHINESE_WROTE + r"\s*+[:：]\s*$",
    re.MULTILINE,
)
# Gmail: "<sender> 于<date>写道："
_CHINESE_SENDER_FIRST = re.compile(
    r"^(?P<from_>\S[^\n]*?)(?<=\S)\s*+于\s*+" + _EAST_ASIAN_DATE + r"\s*+" + CHINESE_WROTE + r"\s*+[:：]\s*$",
    re.MULTILINE,
)
# "<date>, <sender> написал(а):"
_RUSSIAN = re.compile(
    r"^(?:[Вв]\s++)?(?P<date>(?i:" + RUSSIAN_DATE + r")(?:,?\s++(?:в\s++)?" + CLOCK_TIME
    + r"(?:\s[+-]\d{4})?)?),?\s++" + _SENDER + r"\s++" + RUSSIAN_WROTE + r"\s?[:：]\s*$",
    re.MULTILINE,
)
# Gmail: "чт, 5 мар. 2026 г. в 10:23, <sender> <address>:". The address stands
# for the keyword, so the date must be one written with "г." and "в".
_RUSSIAN_ADDRESSED = re.compile(
    r"^(?P<date>(?i:" + RUSSIAN_DATE + r")(?<=г\.),?\s++в\s++" + CLOCK_TIME
    + r"),?\s++(?P<from_>[^\n]*?(?:\n[^\n]*?)?@[^\n]*>)\s?[:：]\s*$",
    re.MULTILINE,
)


_PATTERNS: list[re.Pattern[str]] = [
    _OUTLOOK_BLOCK,
    _APPLE_MAIL,
    _GMAIL_SHORT,
    _GERMAN,
    _FRENCH,
    _SPANISH,
    _DUTCH,
    _DUTCH_PERFECT,
    _ITALIAN,
    _JAPANESE,
    _CHINESE,
    _CHINESE_SENDER_FIRST,
    _RUSSIAN,
    _RUSSIAN_ADDRESSED,
    _JAPANESE_BARE,
]


def _normalize_field(value: str | None) -> str | None:
    """Collapse internal whitespace and strip — used for parsed metadata fields.

    Multi-line patterns can capture newlines inside named groups, which would
    render as broken markdown headings downstream.
    """
    if value is None:
        return None
    collapsed = _WHITESPACE_RE.sub(" ", value).strip()
    return collapsed or None


def _normalize_sender(value: str | None) -> str | None:
    """Normalize a sender, closing the gap a line wrap leaves after ``<``."""
    sender = _normalize_field(value)
    return _LINKED_ADDRESS_RE.sub(r"<\1>", sender.replace("< ", "<")) if sender else None


def _complete_lines_within(text: str, limit: int) -> str:
    """Return ``text`` if it fits ``limit``, else its complete leading lines."""
    if len(text) <= limit:
        return text
    return text[: text.rfind("\n", 0, limit) + 1]


def parse_attribution_line(text: str) -> AttributionMatch | None:
    """Parse complete leading attribution lines within a bounded window.

    Single-line patterns see 1000 characters; the linear Outlook block sees
    64 KiB. Each budget includes line endings. A large following body does not
    disqualify a short header, but an incomplete line at the cutoff cannot
    become a false end-of-input match. Returned offsets address the original
    text; skipping following blank lines remains a separate linear scan.
    """
    if not text:
        return None
    windows = {
        limit: _complete_lines_within(text, limit)
        for limit in (_MAX_ATTRIBUTION_CHARS, _MAX_OUTLOOK_BLOCK_CHARS)
    }
    if not windows[_MAX_OUTLOOK_BLOCK_CHARS]:
        _LOGGER.debug("attribution: no complete leading line within character budget")
        return None
    for pattern in _PATTERNS:
        limit = _MAX_OUTLOOK_BLOCK_CHARS if pattern is _OUTLOOK_BLOCK else _MAX_ATTRIBUTION_CHARS
        candidate = windows[limit]
        if not candidate:
            continue
        match = pattern.match(candidate)
        if match is None:
            continue
        groups = match.groupdict()
        metadata = AttributionMetadata(
            from_=_normalize_sender(groups.get("from_") or groups.get("address")),
            date=_normalize_field(groups.get("date")),
            subject=_normalize_field(groups.get("subject")),
        )
        end = match.end()
        while end < len(text) and text[end] == "\n":
            end += 1
        return AttributionMatch(metadata=metadata, consumed_end=end, matched_text=text[:end])
    _LOGGER.debug("attribution: no pattern matched")
    return None


def attribution_lead_lines(lines: Sequence[str]) -> int:
    """How many leading lines hold one whole attribution line: 0, 1 or 2.

    For callers that delete those lines, so this is stricter than
    ``parse_attribution_line``: the lines must hold a digit (the date) and
    nothing but the attribution, a wrapped one must hold an ``@``, and the
    Japanese form with neither keyword nor address must have a ``>``-quoted
    line below. Outlook header blocks are not attribution lines.
    """
    if not lines:
        return 0
    for count in (1, 2):
        # HTML-derived lines can end in a Markdown hard break.
        text = "\n".join(line.rstrip("\\ \t") for line in lines[:count])
        if (
            len(lines) < count
            or len(text) > _MAX_ATTRIBUTION_CHARS
            or not text.endswith((":", "："))
            or not any(char.isdecimal() for char in text)
            or (count == 2 and "@" not in text)
        ):
            continue
        for pattern in _PATTERNS:
            if pattern is _OUTLOOK_BLOCK or pattern.fullmatch(text) is None:
                continue
            below = next((line for line in lines[count:] if line.strip()), "")
            if pattern is not _JAPANESE_BARE or below.lstrip().startswith(">"):
                return count
    return 0


# Horizontal whitespace here is tab or a Unicode space separator (Zs).
_QUOTE_PREFIX_RE = re.compile(r"^(?:>[\t \u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]?)+", re.MULTILINE)


def _strip_leading_quote_markers(text: str) -> str:
    """Remove all consecutive leading ``>`` markers from each line.

    Deeply nested chains can carry multiple ``> `` prefixes. Each marker may
    have one horizontal space after it. A marker on its own line keeps its
    newline.
    """
    return _QUOTE_PREFIX_RE.sub("", text)


def annotate_quoted_zones(
    zones: list[ConversationZone],
    options: ConvertOptions,
) -> list[ConversationZone]:
    """Parse attribution lines on QUOTED zones in STRUCTURED mode.

    Forwarded bodies get ``forward_*`` metadata from their header block.

    Two-part fallback safety:
    1. If no non-QUOTED content exists, skip annotation entirely so the
       render layer's QUOTED-fallback path returns byte-identical output.
    2. Where annotation does run, ``_quoted_original`` snapshots the input
       content so the render fallback can restore it later.
    """
    if options.thread_mode is not ThreadMode.STRUCTURED:
        return list(zones)

    has_non_quoted_content = any(
        zone.kind is not ZoneKind.QUOTED and zone.content.strip()
        for zone in zones
    )
    if not has_non_quoted_content:
        return list(zones)

    out: list[ConversationZone] = []
    for zone in zones:
        if zone.kind is ZoneKind.FORWARDED_BODY:
            out.append(_annotate_forwarded_zone(zone))
            continue
        if zone.kind is not ZoneKind.QUOTED:
            out.append(zone)
            continue
        if zone.metadata.get("inline_quote"):
            # Answered inline: the text stays in place under the attribution
            # line kept in the body, so only the author metadata is added.
            match = parse_attribution_line(f"{zone.metadata.get('inline_attribution', '')}\n")
            new_meta = dict(zone.metadata)
            if match is not None and match.metadata.from_:
                new_meta["attribution_from"] = match.metadata.from_
            if match is not None and match.metadata.date:
                new_meta["attribution_date"] = match.metadata.date
            out.append(replace(zone, metadata=new_meta))
            continue
        normalized = _strip_leading_quote_markers(zone.content)
        match = parse_attribution_line(normalized)
        if match is None:
            if normalized != zone.content:
                new_meta = dict(zone.metadata)
                new_meta["_quoted_original"] = zone.content
                out.append(replace(zone, content=normalized, metadata=new_meta))
            else:
                out.append(zone)
            continue
        new_meta = dict(zone.metadata)
        new_meta["_quoted_original"] = zone.content
        if match.metadata.from_:
            new_meta["attribution_from"] = match.metadata.from_
        if match.metadata.date:
            new_meta["attribution_date"] = match.metadata.date
        if match.metadata.subject:
            new_meta["attribution_subject"] = match.metadata.subject
        new_content = normalized[match.consumed_end:].lstrip("\n")
        out.append(replace(zone, content=new_content, metadata=new_meta))
    return out


def _annotate_forwarded_zone(zone: ConversationZone) -> ConversationZone:
    """Record a forward's From/Date/Subject as metadata.

    Content is left intact: the pipeline zone keeps the full forwarded header
    block, and the renderer removes the heading lines when it builds the
    structured section. Uses ``forward_*`` keys, not ``attribution_*``:
    those name the author of a QUOTED zone, and a forward is not one.
    """
    parsed = parse_forward_headers(zone.content, markdown=zone.source_kind == "html")
    if parsed is None:
        return zone
    fields, _rest = parsed
    new_meta = dict(zone.metadata)
    new_meta["forward_from"] = fields["from"]
    if fields.get("date"):
        new_meta["forward_date"] = fields["date"]
    if fields.get("subject"):
        new_meta["forward_subject"] = fields["subject"]
    return replace(zone, metadata=new_meta)
