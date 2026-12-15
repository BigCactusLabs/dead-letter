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
# Every character YAML 1.1 or str.splitlines() treats as a line break. The
# emitters write NEL, LS, PS and newlines raw inside plain or single-quoted
# scalars, where a loader folds them (NEL becomes a space) and line-based
# readers see the value split across lines; double-quoted style escapes them.
_YAML_LINE_BREAK_RE = re.compile("[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    if _YAML_LINE_BREAK_RE.search(value) is not None:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"')
    return dumper.represent_str(value)


class _SafeFrontMatterDumper(yaml.SafeDumper):
    """SafeDumper that double-quotes strings holding a line-break character."""


class _CFrontMatterDumper(_YAML_DUMPER):  # type: ignore[misc,valid-type]
    """The C (or fallback) SafeDumper with the same string representation."""


_SafeFrontMatterDumper.add_representer(str, _represent_str)
_CFrontMatterDumper.add_representer(str, _represent_str)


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

    head_lines = []
    for zone in threaded.zones:
        if not zone.content.strip():
            continue
        if _is_inline_quote(zone):
            head_lines.append(_render_inline_quote(zone))
        elif zone.kind is not ZoneKind.QUOTED:
            head_lines.append(_render_zone_content(zone, zone.content))
    used_quoted_fallback = False
    if not head_lines:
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

    if opts.thread_mode is ThreadMode.STRUCTURED and not used_quoted_fallback:
        forward_sections = _build_forward_sections(threaded)
        if forward_sections:
            body = "\n\n".join(
                _render_zone_content(zone, zone.content)
                for zone in threaded.zones
                if zone.kind not in _SECTION_KINDS and zone.content.strip()
            ).strip()
        # thread_order reorders reply sections only; forwards keep document order.
        sections = [*forward_sections, *_build_thread_sections(threaded, opts)]
        if sections:
            front_matter["thread_messages"] = len(sections)
            body = "\n\n".join([body, *sections]).strip()

    return RenderedMarkdown(front_matter=front_matter, body=body)


def _build_thread_sections(threaded: ThreadedContent, opts: ConvertOptions) -> list[str]:
    quoted = [z for z in threaded.zones if z.kind is ZoneKind.QUOTED and not _is_inline_quote(z)]
    if not quoted:
        return []
    sections: list[str] = []
    for zone in quoted:
        content = zone.content.strip()
        if not content or _SEPARATOR_ONLY_RE.fullmatch(content):
            continue
        sections.append(_render_thread_section(zone))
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


_QUOTE_MARKERS_RE = re.compile(r"^(?:>[ \t]?)+")


def _is_inline_quote(zone: Zone) -> bool:
    return zone.kind is ZoneKind.QUOTED and bool(zone.metadata.get("inline_quote"))


def _render_inline_quote(zone: Zone) -> str:
    """Blockquote for quoted text the sender answered inline.

    Only the quote markers are Markdown. Plain-text content is escaped like
    any other plain text, and its nested ``>`` levels become nested markers.
    """
    plain = getattr(zone, "source_kind", "plain") == "plain"
    lines: list[str] = []
    for line in zone.content.strip().split("\n"):
        prefix = ">"
        if plain:
            nested = _QUOTE_MARKERS_RE.match(line)
            if nested is not None:
                prefix += " >" * nested.group(0).count(">")
                line = line[nested.end():]
            line = _escape_plain_text_markdown_html(line)
        lines.append(f"{prefix} {line}".rstrip())
    return "\n".join(lines)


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
                Dumper=_CFrontMatterDumper,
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
        yaml_block = yaml.dump(
            rendered.front_matter,
            Dumper=_SafeFrontMatterDumper,
            sort_keys=False,
            allow_unicode=True,
        )
    # Only the emitter's final newline: a last value may end in Unicode whitespace.
    yaml_block = yaml_block.removesuffix("\n")
    body = rendered.body.strip()

    if body:
        return f"---\n{yaml_block}\n---\n\n{body}\n"
    return f"---\n{yaml_block}\n---\n"
