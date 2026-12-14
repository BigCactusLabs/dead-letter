"""Markdown rendering helpers for the final pipeline stage."""

from __future__ import annotations

import html
import re

import yaml

from dead_letter.core.forwarding import parse_forward_headers
from dead_letter.core.types import (
    ConvertOptions,
    ParsedEmail,
    RenderedMarkdown,
    ThreadedContent,
    ThreadMode,
    ThreadOrder,
    Zone,
    ZoneKind,
)

# Email autolinks pass through unescaped. The ASCII-only local part leaves no
# room for `/`, `=`, quotes, `%`, `?` or `#`, so even a renderer that read one
# as a tag would get an attribute-less element, and the mailto target matches
# the displayed address. URI autolinks stay escaped: outside autolink parsing
# they tokenize as a tag with attributes.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_SAFE_AUTOLINK_RE = re.compile(rf"<[A-Za-z0-9._+-]+@{_LABEL}(?:\.{_LABEL})*>")
_FORWARD_KINDS = frozenset({ZoneKind.FORWARD_HEADER, ZoneKind.FORWARDED_BODY})
_SECTION_KINDS = _FORWARD_KINDS | {ZoneKind.QUOTED}
# A reply zone holding only Outlook's separator line, which mail-parser-reply
# splits off ahead of the From/Sent block it introduces.
_SEPARATOR_ONLY_RE = re.compile(r"\\?-{3,}[ \t]*Original Message[ \t]*-{3,}", re.IGNORECASE)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
# LibYAML and the pure-Python emitter have different printable-character tables
# (LibYAML escapes everything above U+FFFF, NEL and CR differently), so the C
# output is used only when it holds nothing but characters both emit verbatim
# and no escaped double-quoted scalar.
_YAML_C_UNSAFE_RE = re.compile(r'[\\"]|[^\x20-\x7e\n\u00a0-\ud7ff\ue000-\ufefe\uff00-\ufffd]')


def render_markdown(
    parsed: ParsedEmail,
    threaded: ThreadedContent,
    *,
    attachment_files: list[str] | None = None,
    calendar_summaries: list[str] | None = None,
    include_all_headers: bool = False,
    include_raw_html: bool = False,
    raw_html: str | None = None,
    options: ConvertOptions | None = None,
) -> RenderedMarkdown:
    """Build front matter and markdown body from normalized pipeline outputs."""
    opts = options or ConvertOptions()
    front_matter: dict[str, object] = {
        # Basename only: the source .eml lives alongside the .md (sibling convert
        # or bundle/cabinet), so "which file" is all the provenance needed. The
        # absolute path was machine-specific dead weight (~28-31 tokens/email).
        "source": parsed.source.name,
        "subject": parsed.subject,
        "sender": parsed.sender,
        "date": parsed.date,
        "attachments": list(parsed.attachments),
    }

    if attachment_files:
        front_matter["attachment_files"] = list(attachment_files)

    if calendar_summaries:
        front_matter["calendar"] = list(calendar_summaries)

    if include_all_headers:
        front_matter["headers"] = dict(parsed.headers)

    if include_raw_html and raw_html is not None:
        front_matter["raw_html"] = raw_html

    structured = opts.thread_mode is ThreadMode.STRUCTURED
    head_lines = []
    for zone in threaded.zones:
        if zone.kind is ZoneKind.QUOTED or not zone.content.strip():
            continue
        if structured and "inline_thread" in zone.metadata:
            continue
        head_lines.append(_render_zone_content(zone, zone.content))
    used_quoted_fallback = False
    if not head_lines and not (structured and any("inline_thread" in z.metadata for z in threaded.zones)):
        used_quoted_fallback = True
        # In STRUCTURED mode, restore the original (un-stripped) content from
        # the _quoted_original snapshot so output stays byte-identical to LATEST.
        head_lines = []
        for zone in threaded.zones:
            if zone.kind is not ZoneKind.QUOTED:
                continue
            content = zone.metadata.get("_quoted_original") or zone.content
            if content.strip():
                head_lines.append(_render_zone_content(zone, content))

    body = "\n\n".join(head_lines).strip()

    if structured and not used_quoted_fallback:
        forward_sections = _build_forward_sections(threaded)
        if forward_sections:
            body = "\n\n".join(
                _render_zone_content(zone, zone.content)
                for zone in threaded.zones
                if zone.kind not in _SECTION_KINDS
                and "inline_thread" not in zone.metadata
                and zone.content.strip()
            ).strip()
        # thread_order reorders reply sections only; forwards keep document order.
        sections = [*forward_sections, *_build_thread_sections(threaded, opts)]
        if sections:
            front_matter["thread_messages"] = len(sections)
            body = "\n\n".join([body, *sections]).strip()

    return RenderedMarkdown(front_matter=front_matter, body=body)


def _build_thread_sections(threaded: ThreadedContent, opts: ConvertOptions) -> list[str]:
    sections: list[str] = []
    inline_parts: list[str] = []

    def flush_inline() -> None:
        if inline_parts:
            sections.append("\n\n".join(["## Inline replies", *inline_parts]))
            inline_parts.clear()

    for zone in threaded.zones:
        inline = zone.metadata.get("inline_thread")
        if inline:
            if inline == "start":
                flush_inline()
                author = _attribution_header(zone, lead="From", key="attribution")
                if author:
                    inline_parts.append(f"> {author.removeprefix('## ')}")
            inline_parts.append(
                _render_inline_quote(zone.content) if zone.kind is ZoneKind.QUOTED
                else _render_zone_content(zone, zone.content)
            )
            continue
        flush_inline()
        if zone.kind is not ZoneKind.QUOTED:
            continue
        content = zone.content.strip()
        if content and not _SEPARATOR_ONLY_RE.fullmatch(content):
            sections.append(_render_thread_section(zone))
    flush_inline()
    if opts.thread_order is ThreadOrder.OLDEST_FIRST:
        sections = list(reversed(sections))
    return sections


def _build_forward_sections(threaded: ThreadedContent) -> list[str]:
    """One section per forwarded message, in document order.

    The marker (FORWARD_HEADER) is replaced by the section heading; a marker
    with no following body still yields a heading-only section.
    """
    sections: list[str] = []
    pending_marker = False
    for zone in threaded.zones:
        if zone.kind is ZoneKind.FORWARDED_BODY:
            sections.append(_render_forward_section(zone))
            pending_marker = False
            continue
        if pending_marker:
            sections.append(_FORWARD_FALLBACK_HEADER)
        pending_marker = zone.kind is ZoneKind.FORWARD_HEADER
    if pending_marker:
        sections.append(_FORWARD_FALLBACK_HEADER)
    return sections


def _render_forward_section(zone: Zone) -> str:
    header = _attribution_header(zone, lead="Forwarded from", key="forward")
    content = zone.content
    if header is None:
        header = _FORWARD_FALLBACK_HEADER
    else:
        # The heading carries From/Date/Subject; drop those lines only here so
        # zone content (and snapshot text) keeps the full header block.
        parsed = parse_forward_headers(content)
        if parsed is not None:
            content = parsed[1]
    body = _render_zone_content(zone, content)
    if body:
        return f"{header}\n\n{body}"
    return header


_INLINE_QUOTE_PREFIX = re.compile(r"^[ \t]*(?:>[ \t]?)+").match


def _render_inline_quote(content: str) -> str:
    """Keep quote depth while escaping the plain-text content as elsewhere."""
    lines = []
    for line in content.splitlines():
        prefix = _INLINE_QUOTE_PREFIX(line)
        if not prefix:
            lines.append(">")
            continue
        markers = ">" * prefix.group().count(">")
        body = _escape_plain_text_markdown_html(line[prefix.end():])
        lines.append(f"{markers} {body}" if body else markers)
    return "\n".join(lines)


def _render_thread_section(zone: Zone) -> str:
    header = _section_header(zone)
    body = _render_zone_content(zone, zone.content)
    if body:
        return f"{header}\n\n{body}"
    return header


def _render_zone_content(zone: Zone, content: str) -> str:
    body = content.strip()
    if getattr(zone, "source_kind", "plain") == "plain":
        return _escape_plain_text_markdown_html(body)
    return body


def _escape_plain_text_markdown_html(value: str) -> str:
    # Plain text is not authored as Markdown, and which regions a renderer
    # treats as code depends on fences, containers, tables, line-break
    # characters and joined heading fields. Escape everything instead of
    # guessing; only attribute-free email autolinks pass through.
    rendered: list[str] = []
    start = 0
    for match in _SAFE_AUTOLINK_RE.finditer(value):
        rendered.append(html.escape(value[start:match.start()], quote=False))
        rendered.append(match.group(0))
        start = match.end()
    rendered.append(html.escape(value[start:], quote=False))
    return "".join(rendered)


def _section_header(zone: Zone) -> str:
    if zone.metadata.get("thread_render") == "degenerate":
        return "## Earlier in thread"
    return _attribution_header(zone, lead="From", key="attribution") or "## Earlier message"


_FORWARD_FALLBACK_HEADER = "## Forwarded message"
_ATTACHED_FALLBACK_HEADER = "## Attached message"
_MAX_ATTACHED_HEADER_FIELD = 200
_HEADER_SPACE_RE = re.compile(r"\s+")


def attached_message_header(sender: str, date: str | None, subject: str) -> str:
    """Heading for a ``message/rfc822`` part rendered after the outer body."""

    def field(value: str | None) -> str:
        text = _HEADER_SPACE_RE.sub(" ", value or "").strip()[:_MAX_ATTACHED_HEADER_FIELD]
        return _escape_plain_text_markdown_html(text)

    from_, when, about = field(sender), field(date), field(subject)
    if not from_ or from_ == "unknown":
        return _ATTACHED_FALLBACK_HEADER
    if when and about:
        return f"## Attached message from {from_} ({when}) — {about}"
    if when:
        return f"## Attached message from {from_} ({when})"
    if about:
        return f"## Attached message from {from_} — {about}"
    return f"## Attached message from {from_}"


def _attribution_header(zone: Zone, *, lead: str, key: str) -> str | None:
    from_ = _escaped_metadata(zone, f"{key}_from")
    if not from_:
        return None
    date = _escaped_metadata(zone, f"{key}_date")
    subject = _escaped_metadata(zone, f"{key}_subject")
    if date and subject:
        return f"## {lead} {from_} ({date}) — {subject}"
    if date:
        return f"## {lead} {from_} ({date})"
    if subject:
        return f"## {lead} {from_} — {subject}"
    return f"## {lead} {from_}"


def _escaped_metadata(zone: Zone, key: str) -> str | None:
    value = zone.metadata.get(key)
    if value is None:
        return None
    return _escape_plain_text_markdown_html(value)


def serialize_markdown(rendered: RenderedMarkdown) -> str:
    """Serialize a rendered markdown object to final document text."""
    yaml_block = None
    if _YAML_DUMPER is not yaml.SafeDumper:
        try:
            yaml_block = yaml.dump(
                rendered.front_matter,
                Dumper=_YAML_DUMPER,
                sort_keys=False,
                allow_unicode=True,
            )
        except UnicodeEncodeError:
            # LibYAML's CSafeDumper rejects lone surrogates (e.g. surrogateescape filenames
            # or malformed address octets); the pure-Python SafeDumper escapes them.
            yaml_block = None
        if yaml_block is not None and _YAML_C_UNSAFE_RE.search(yaml_block) is not None:
            yaml_block = None
    if yaml_block is None:
        yaml_block = yaml.safe_dump(
            rendered.front_matter,
            sort_keys=False,
            allow_unicode=True,
        )
    yaml_block = yaml_block.strip()
    body = rendered.body.strip()

    if body:
        return f"---\n{yaml_block}\n---\n\n{body}\n"
    return f"---\n{yaml_block}\n---\n"
