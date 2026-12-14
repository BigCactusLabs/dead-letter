"""Compatibility wrapper around conversation segmentation utilities."""

from __future__ import annotations

import re
from dataclasses import replace

from dead_letter.core.attribution import annotate_quoted_zones, parse_attribution_line
from dead_letter.core.text_conversation import segment_text_conversation
from dead_letter.core.types import (
    ConversationZone,
    ConvertOptions,
    ThreadedContent,
    ThreadMode,
    Zone,
    ZoneKind,
)
from dead_letter.core.zone_cleanup import cleanup_zones


def _inline_replies(zone: ConversationZone) -> list[ConversationZone]:
    """Recognize unambiguous quote/answer/quote paragraphs in an attributed reply."""
    if zone.kind not in (ZoneKind.BODY, ZoneKind.QUOTED) or zone.content[:3].lower() != "on ":
        return [zone]
    attribution = parse_attribution_line(zone.content)
    if attribution is None:
        return [zone]
    groups: list[tuple[bool, list[str]]] = []
    for paragraph in re.split(r"\n[ \t]*\n", zone.content[attribution.consumed_end:]):
        if not paragraph.strip():
            continue
        roles = {line.lstrip(" \t").startswith(">") for line in paragraph.splitlines() if line.strip()}
        if len(roles) != 1:
            return [zone]
        quoted = roles.pop()
        if groups and groups[-1][0] == quoted:
            groups[-1][1].append(paragraph)
        else:
            groups.append((quoted, [paragraph]))
    # One quote block plus trailing text is ambiguous (e.g. a wrapped old reply).
    if len(groups) < 3 or not groups[0][0]:
        return [zone]

    result: list[ConversationZone] = []
    for index, (quoted, paragraphs) in enumerate(groups):
        metadata = {**zone.metadata, "inline_thread": "start" if index == 0 else "part"}
        if quoted:
            if attribution.metadata.from_:
                metadata["attribution_from"] = attribution.metadata.from_
            if attribution.metadata.date:
                metadata["attribution_date"] = attribution.metadata.date
        result.append(replace(
            zone, kind=ZoneKind.QUOTED if quoted else ZoneKind.BODY,
            content="\n\n".join(paragraphs).strip(), metadata=metadata,
        ))
    return result


def build_zones(
    plain_text: str,
    *,
    quote_patterns: set[str] | None = None,
    options: ConvertOptions | None = None,
    source_kind: str = "plain",
) -> ThreadedContent:
    """Split message text into body and quoted zones."""
    opts = options or ConvertOptions()
    # Latest mode keeps a ``>``-quoted forward only from text/plain bodies:
    # HTML-derived Apple Mail forwards already pass through the reply parser
    # intact, and their latest-mode output is fixed.
    result = segment_text_conversation(
        plain_text,
        split_forwards=opts.thread_mode is ThreadMode.STRUCTURED,
        quoted_forwards=source_kind == "plain",
    )
    # Label zones with the real source before annotation: forward headings
    # unwrap Markdown emphasis only in HTML-derived text.
    zones_in = [replace(zone, source_kind=source_kind) for zone in result.zones]
    if source_kind == "plain":
        zones_in = [piece for zone in zones_in for piece in _inline_replies(zone)]
    annotated = annotate_quoted_zones(zones_in, opts)
    cleaned = cleanup_zones(annotated, opts)

    zones: list[Zone] = []
    for zone in cleaned:
        metadata = dict(zone.metadata)
        if zone.kind.value == "body" and quote_patterns:
            metadata["quote_patterns"] = ",".join(sorted(quote_patterns))
        zones.append(
            Zone(
                kind=zone.kind,
                content=zone.content,
                source_kind=source_kind,
                metadata=metadata,
            )
        )

    return ThreadedContent(zones=zones)
