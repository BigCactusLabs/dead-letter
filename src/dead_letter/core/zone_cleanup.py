"""Cleanup helpers for typed conversation zones."""

from __future__ import annotations

import re

from dead_letter.core.forwarding import (
    FORWARD_MARKER_RE,
    followed_by_header_line,
    normalize_marker_text,
)
from dead_letter.core.plain_fences import fenced_spans
from dead_letter.core.types import ConversationZone, ConvertOptions, ZoneKind

# html-to-markdown 3.17+ escapes a leading "--" as "\--", and a <br> after the
# delimiter renders as a Markdown hard break (two trailing spaces).
_SIGNATURE_RE = re.compile(r"\n\\?--[ \t]*\n.*$", re.DOTALL)
# A disclaimer block opens with its label alone on a line or followed by a
# colon; a sentence that starts with the word is not one.
_DISCLAIMER_RE = re.compile(
    r"\n(?:confidentiality notice|disclaimer)[ \t]*(?::|(?=\n)|\Z).*$", re.DOTALL | re.IGNORECASE
)


def _forward_segments(content: str) -> list[str]:
    """Split ``content`` before each forward separator, ``>``-quoted or not,
    whose next non-blank line is a header line.

    Only the header check applies. The reply-boundary rules of segmentation
    (``text_conversation``) decide whether a forward starts a new zone; here
    the content is already one zone, and a separator after a line ending in
    ``:`` (such as a signature's ``Contact:``) still opens a forward.
    """
    normalized = normalize_marker_text(content)
    starts = [
        match.start()
        for match in FORWARD_MARKER_RE.finditer(normalized)
        if followed_by_header_line(normalized, match.end(), quoted=bool(match.group("quote")))
    ]
    bounds = [0, *[start for start in starts if start > 0], len(content)]
    return [content[begin:end] for begin, end in zip(bounds, bounds[1:])]


def _strip_from(pattern: re.Pattern[str], value: str) -> str:
    """Cut ``value`` at the first match of ``pattern`` outside fenced code."""
    match = pattern.search(value)
    if match is None:
        return value
    for start, end in fenced_spans(value):
        # A match starts at the line break before the line it recognizes.
        if match.start() + 1 < start:
            break
        if match.start() + 1 < end:
            match = pattern.search(value, end)
            if match is None:
                return value
    return value[:match.start()]


def _strip_content(content: str, options: ConvertOptions) -> str:
    """Strip signatures and disclaimers within each forwarded section.

    The patterns run to the end of their input, so each section between
    forward separators is stripped on its own; a ``-- `` line in one forward
    never removes a later forward. A line inside a closed code fence of its
    section is code, never a delimiter or label.
    """
    if not (options.strip_signatures or options.strip_disclaimers):
        return content.strip()
    segments = _forward_segments(content)
    for index, segment in enumerate(segments):
        value = segment
        if options.strip_signatures:
            value = _strip_from(_SIGNATURE_RE, value)
        if options.strip_disclaimers:
            value = _strip_from(_DISCLAIMER_RE, value)
        if value != segment and index + 1 < len(segments):
            value = value.rstrip() + "\n\n"
        segments[index] = value
    return "".join(segments).strip()


def cleanup_zones(zones: list[ConversationZone], options: ConvertOptions) -> list[ConversationZone]:
    """Apply configured cleanup rules to typed zones."""
    cleaned: list[ConversationZone] = []

    for zone in zones:
        content = zone.content
        if zone.kind is ZoneKind.QUOTED and options.strip_quoted_headers:
            # HTML-derived Markdown breaks lines only at CR and LF; splitlines()
            # would also break at FF, U+2028 and others inside a code line.
            lines = content.split("\n") if zone.source_kind == "html" else content.splitlines()
            if lines and lines[0].lower().startswith("on ") and lines[0].lower().endswith("wrote:"):
                content = "\n".join(lines[1:])

        content = _strip_content(content, options)
        if not content:
            continue

        cleaned.append(
            ConversationZone(
                kind=zone.kind,
                content=content,
                source_kind=zone.source_kind,
                client_hint=zone.client_hint,
                confidence=zone.confidence,
                metadata=zone.metadata,
            )
        )

    return cleaned
