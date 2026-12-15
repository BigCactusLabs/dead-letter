"""Attribution-line parsing for quoted reply blocks."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace

from dead_letter.core.forwarding import parse_forward_headers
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
    r"(?P<from_>[^\n]+?(?:<[^>]+>)?)\s+wrote:\s*$",
    re.MULTILINE,
)

_LINKED_ADDRESS = r"<<([^<>\s@]+@[^<>\s@]+)>>"
_LINKED_ADDRESS_RE = re.compile(_LINKED_ADDRESS)

# Gmail short + line-wrapped:
# "On Thu, Mar 5, 2026 at 10:23 AM Alice <alice@example.com> wrote:"
# Allows the sender to span a newline (Gmail line-wraps long names).
_GMAIL_SHORT = re.compile(
    r"^On (?P<date>[A-Za-z]{3},?\s+[A-Za-z]{3}\s+\d{1,2},?\s+\d{4}(?:\s+at\s+[\d:]+\s*(?:AM|PM)?)?)\s+"
    rf"(?P<from_>[^<]*?(?:{_LINKED_ADDRESS}|<[^>]+>)?)\s+wrote:\s*$",
    re.MULTILINE,
)

# Outlook block — supports plain and markdown-bold projections. The label part
# of each line is wrapped in \*{0,2} so html_to_markdown's bold variant matches
# too. Allows up to 8 intermediate header lines (Cc:, Bcc:, Attachments:, etc.)
# between To: and Subject:. Field values are possessive and never cross a line,
# so matching is linear; _normalize_field trims the captured values.
_OUTLOOK_BLOCK = re.compile(
    r"^\*{0,2}From:\*{0,2}[ \t]*+(?P<from_>[^\n]*+)\s*\n"
    r"\*{0,2}Sent:\*{0,2}[ \t]*+(?P<date>[^\n]*+)\s*\n"
    r"\*{0,2}To:\*{0,2}[^\n]*+\s*\n"
    r"(?:\*{0,2}[A-Z][A-Za-z-]++:\*{0,2}[^\n]*+\s*\n){0,8}?"
    r"\*{0,2}Subject:\*{0,2}[ \t]*+(?P<subject>[^\n]*+)\s*\n",
    re.MULTILINE,
)

# German: "Am <date> schrieb <sender>:"
# The sender may wrap once, as Gmail does inside a long "<address>".
_GERMAN = re.compile(
    r"^Am\s+(?P<date>[^\n]+?)\s+schrieb\s+(?P<from_>[^\n]+?(?:\n[^\n]+?)?):\s*$",
    re.MULTILINE,
)

# French: "Le <date>, <sender> a écrit :"
# Date can contain commas (e.g., "jeu., 5 mars 2026 à 10:23"); the sender group
# disallows commas to anchor the split unambiguously.
_FRENCH = re.compile(
    r"^Le\s+(?P<date>.+?),\s+(?P<from_>[^,\n]+?(?:<[^>]+>)?)\s+a\s+[ée]crit\s*:\s*$",
    re.MULTILINE,
)

# Spanish: "El <date>, <sender> escribió:"
_SPANISH = re.compile(
    r"^El\s+(?P<date>.+?),\s+(?P<from_>[^,\n]+?(?:<[^>]+>)?)\s+escribi[óo]\s*:\s*$",
    re.MULTILINE,
)


_PATTERNS: list[re.Pattern[str]] = [
    _OUTLOOK_BLOCK,
    _APPLE_MAIL,
    _GMAIL_SHORT,
    _GERMAN,
    _FRENCH,
    _SPANISH,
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
            from_=_normalize_sender(groups.get("from_")),
            date=_normalize_field(groups.get("date")),
            subject=_normalize_field(groups.get("subject")),
        )
        end = match.end()
        while end < len(text) and text[end] == "\n":
            end += 1
        return AttributionMatch(metadata=metadata, consumed_end=end, matched_text=text[:end])
    _LOGGER.debug("attribution: no pattern matched")
    return None


_QUOTE_PREFIX_RE = re.compile(r"^(?:>[^\S\r\n\v\f\x1c-\x1e\x85\u2028\u2029]?)+", re.MULTILINE)


def _strip_leading_quote_markers(text: str) -> str:
    """Remove all consecutive leading ``>`` markers from each line.

    mailparser_reply dedents one level per reply, but deeply nested chains
    still come back with multiple ``> `` prefixes. The horizontal spacing after a marker is optional. The group
    consumes every consecutive marker in one pass, so a single ``sub`` handles
    any nesting depth without a fixpoint loop.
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

    Content is left intact: snapshot readers see the full forwarded header
    block, and the renderer removes the heading lines when it builds the
    structured section. Uses ``forward_*`` keys, not ``attribution_*``:
    snapshot readers take ``attribution_from`` as a segment author, and
    forwarded authors stay unknown there.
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
