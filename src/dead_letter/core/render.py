"""Markdown rendering helpers for the final pipeline stage."""

from __future__ import annotations

import codecs
import html
import re
from bisect import bisect_left
from collections.abc import Callable, Iterator
from dataclasses import replace
from html.entities import html5
from typing import cast

from dead_letter.core._yaml import dump_yaml
from dead_letter.core.forwarding import parse_forward_headers
from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._unicode_hidden import REASON_UNICODE_TAG, clean_text
from dead_letter.core.calendar import CalendarEvent
from dead_letter.core.code_fences import _LINE_END_RE
from dead_letter.core.plain_fences import (
    _TickRuns,
    escape_cut_code,
    escape_image_text,
    escape_plain_text,
    escape_quoted_lines,
    fenced_spans,
)
from dead_letter.core.types import (
    AttachmentRef,
    ConvertOptions,
    OmissionNotice,
    ParsedEmail,
    RenderedMarkdown,
    ReportPart,
    ThreadedContent,
    ThreadMode,
    ThreadOrder,
    Zone,
    ZoneKind,
    clone_metadata_value,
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
# A reply zone holding only Outlook's separator line, which the plain-text
# reply parser splits off ahead of the From/Sent block it introduces.
_SEPARATOR_ONLY_RE = re.compile(r"\\?-{3,}[ \t]*Original Message[ \t]*-{3,}", re.IGNORECASE)


def render_markdown(
    parsed: ParsedEmail,
    threaded: ThreadedContent,
    *,
    attachment_files: list[str] | None = None,
    calendar_summaries: list[str] | None = None,
    calendar_events: list[dict[str, object]] | None = None,
    include_all_headers: bool = False,
    include_raw_html: bool = False,
    raw_html: str | None = None,
    options: ConvertOptions | None = None,
    attachment_name: Callable[[AttachmentRef], str | None] | None = None,
    container_file_name: Callable[[AttachmentRef], str | None] | None = None,
) -> RenderedMarkdown:
    """Build front matter and markdown body from normalized pipeline outputs.

    ``attachment_name`` gives the name an attachment is kept under, for the
    ``amp`` field and the omission notices, or None when it is not kept. The
    default is its listed name. ``container_file_name`` does so for the ``tnef``
    field, with the name exactly as ``attachments`` has it.
    """
    def name_of(ref: AttachmentRef | None) -> str | None:
        if ref is None:
            return None
        return ref.filename if attachment_name is None else attachment_name(ref)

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

    if calendar_events:
        front_matter["calendar_events"] = [dict(event) for event in calendar_events]

    if parsed.security_parts:
        front_matter["security"] = [part.front_matter() for part in parsed.security_parts]

    if parsed.amp_info is not None:
        kept_as = name_of(parsed.amp_info.attachment)
        # A name is given only for an attachment that is kept.
        amp_info = parsed.amp_info if kept_as is not None else replace(parsed.amp_info, attachment=None)
        front_matter["amp"] = amp_info.front_matter(kept_as)

    if parsed.tnef_info is not None:
        front_matter["tnef"] = parsed.tnef_info.front_matter(container_file_name)

    if include_all_headers:
        front_matter["headers"] = dict(parsed.headers)

    if include_raw_html and raw_html is not None:
        front_matter["raw_html"] = raw_html

    for key, value in (parsed.source_metadata or {}).items():
        # Untrusted container metadata never replaces a field of the message.
        front_matter.setdefault(key, clone_metadata_value(value))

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
    notices = [
        render_omission_notice(notice, name_of(notice.attachment))
        for notice in parsed.omission_notices
    ]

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
            # The notices are about the message itself, so they come before the older ones.
            body = "\n\n".join([body, *notices, *sections]).strip()
            notices = []

    if notices:
        body = "\n\n".join([body, *notices]).strip()

    return RenderedMarkdown(front_matter=front_matter, body=body)


# The text of each notice, and what its attachment holds.
_OMISSION_TEXTS = {
    "smime_encrypted": ("Encrypted S/MIME content omitted", "original ciphertext"),
    "smime_compressed": ("Compressed S/MIME content omitted (not decompressed)", "original bytes"),
    "smime_unreadable": ("Unreadable S/MIME package omitted", "original bytes"),
    "openpgp_encrypted": ("Encrypted OpenPGP/MIME content omitted", "original ciphertext"),
    "unknown_encrypted": ("Encrypted content omitted", "original ciphertext"),
    "tnef_unreadable": ("Unreadable Outlook TNEF content omitted", "original bytes"),
    "amp_only": ("Dynamic AMP HTML body omitted (no static fallback)", "original AMP content"),
}


def render_omission_notice(notice: OmissionNotice, attachment_name: str | None = None) -> str:
    """The fixed sentence shown where content was left out of the body.

    The only text from the message is the attachment name, as a code span.
    """
    if notice.kind == "openpgp_inline":
        return "*[Inline OpenPGP message not decrypted; the armored ciphertext is shown as received]*"
    omitted, kept = _OMISSION_TEXTS[notice.kind]
    if attachment_name is None:
        return f"*[{omitted}]*"
    return f"*[{omitted}; {kept} preserved in attachment {_code_span(attachment_name)}]*"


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
        # the pipeline zone content keeps the full header block.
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
        # Section headings are written here, never by the sender.
        return _escape_plain_text_markdown_html(escape_plain_text(body))
    return body


_QUOTE_MARKERS_RE = re.compile(r"^(?:>[ \t]?)+")


def _is_inline_quote(zone: Zone) -> bool:
    return zone.kind is ZoneKind.QUOTED and bool(zone.metadata.get("inline_quote"))


def _render_inline_quote(zone: Zone) -> str:
    """Blockquote for quoted text the sender answered inline.

    Only the quote markers are Markdown. Plain-text content is escaped like
    any other plain text, and its nested ``>`` levels become nested markers.
    """
    content = zone.content.strip()
    if getattr(zone, "source_kind", "plain") != "plain":
        return "\n".join(f"> {line}".rstrip() for line in content.split("\n"))
    quoted: list[tuple[int, str]] = []
    # A lone CR also ends a Markdown line, and would end the quote with it.
    for line in _LINE_END_RE.split(content)[0::2]:
        nested = _QUOTE_MARKERS_RE.match(line)
        depth = 1 + (nested.group(0).count(">") if nested is not None else 0)
        text = line[nested.end():] if nested is not None else line
        # Trailing white space goes before the escape: "~~~" and a no-break
        # space is not a closing fence, but "~~~" is.
        quoted.append((depth, _escape_plain_text_markdown_html(text.rstrip())))
    return "\n".join(escape_quoted_lines(quoted))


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


def _header_field(value: str | None) -> str:
    text = _HEADER_SPACE_RE.sub(" ", value or "").strip()[:_MAX_ATTACHED_HEADER_FIELD]
    return _escape_plain_text_markdown_html(text)


def attached_message_header(sender: str, date: str | None, subject: str) -> str:
    """Heading for a ``message/rfc822`` part rendered after the outer body."""
    from_, when, about = _header_field(sender), _header_field(date), _header_field(subject)
    if not from_ or from_ == "unknown":
        return _ATTACHED_FALLBACK_HEADER
    header = f"## Attached message from {from_}"
    if when:
        header += f" ({when})"
    if about:
        header += f" — {about}"
    return escape_image_text(header)


_CALENDAR_TRUNCATION_NOTE = "Description truncated. The calendar attachment holds the complete text."
# What can open a link, a code span, a tilde fence, a strikethrough or a table,
# and a backslash that would take the escape before one of them.
_DESCRIPTION_MARKUP_RE = re.compile(r"\\(?=[!-/:-@\[-`{-~])|[`\[\]|]|~(?=~)|(?<=~)~")
# The same for the one line of a heading, where a single tilde can strike text
# out too, emphasis markers can style text, and a last run of "#" closes the heading.
_HEADING_MARKUP_RE = re.compile(r"\\(?=[!-/:-@\[-`{-~])|[`\[\]~*_]|(?<= )#(?=#*\Z)")
# The white space and the list markers that a line starts with.
_LINE_LEAD_RE = re.compile(r"(?P<indent>[ \t]*+)(?P<markers>(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]++)*+)")
_MARKER_SPACE_RE = re.compile(r"[ \t]{5,}+|[ ]*+\t[ \t]*+")
# The second line of a one-column table (or setext underline), which needs no "|".
_TABLE_RULE_RE = re.compile(r":?-+:?[ \t]*\Z")


def _escape_description_line(line: str) -> str:
    """A line of a description that opens no indented code, heading or table.

    Less than four columns of white space never make code, at the margin or in
    a list item. A heading in a list item is not one for escape_plain_text().
    """
    lead = cast("re.Match[str]", _LINE_LEAD_RE.match(line))
    indent = " " * min(3, len(lead["indent"].expandtabs(4)))
    rest = line[lead.end():]
    escape = "\\" if rest.startswith("#") or _TABLE_RULE_RE.match(rest) else ""
    return f"{indent}{_MARKER_SPACE_RE.sub(' ', lead['markers'])}{escape}{rest}"


def _escape_description(text: str) -> str:
    """A calendar description as text: no HTML, heading, code, table, image or link in it is markup."""
    parts = _LINE_END_RE.split(_DESCRIPTION_MARKUP_RE.sub(r"\\\g<0>", text))
    parts[0::2] = [_escape_description_line(line) for line in parts[0::2]]
    return _escape_plain_text_markdown_html(escape_plain_text("".join(parts)))


def _calendar_header(summary: str) -> str:
    """The heading of an event section; nothing in the summary is a link, code, an image or HTML."""
    text = _HEADER_SPACE_RE.sub(" ", summary).strip()[:_MAX_ATTACHED_HEADER_FIELD].rstrip()
    # Not _header_field(): an email autolink would be a link here.
    return f"## Calendar event — {html.escape(_HEADING_MARKUP_RE.sub(r'\\\g<0>', text), quote=False)}"


# --- The text that a reader of the rendered body sees ---
#
# A description that the body shows is not repeated, so the two are compared as
# text. Where a reader could see something else, the texts do not match and the
# description is shown: a repeated description does less harm than a lost one.

_ENTITY = r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});"
_ENTITY_RE = re.compile(_ENTITY)
_LINK_SPACE = r"[ \t]*+(?:\n[ \t]*+)?+"
_LINK_SPACE_RE = re.compile(_LINK_SPACE)
_LINK_TITLE = "(?:" + "|".join(
    rf"{start}(?:[^{start}{end}\\\n]|\\.?+|\n(?![ \t]*+\n))*+{end}" for start, end in ('""', "''", (r"\(", r"\)"))
) + ")"
_LINK_TITLE_RE = re.compile(_LINK_TITLE)
_DEF_PREFIX = r"^[ \t]*+(?:(?:>|[-+*]|[0-9]{1,9}[.)])[ \t]*+)*+"
_LINK_LABEL = r"\[((?:[^\[\]\\]|\\.?+){1,999}+)\]"
_DEFINITION = rf"{_DEF_PREFIX}{_LINK_LABEL}:{_LINK_SPACE}(?:<[^<>\n]*+>|[^\s<]\S*+)(?:{_LINK_SPACE}{_LINK_TITLE})?(?=[ \t]*+$)"
_DEFINITION_RE = re.compile(_DEFINITION, re.MULTILINE)
# After "](" that starts no link: what another reader could take as one.
_LINK_GUESS_RE = re.compile(r"\((?:(?!\]\()[^\s<])*+")
_LINK_REFERENCE_RE = re.compile(_LINK_LABEL)
_MARKDOWN_TOKEN_RE = re.compile(
    rf"(?P<definition>{_DEFINITION})"
    r"|(?P<blank>\n[ \t]*+(?=\n))"
    r"|(?P<hard_break>\\(?=\n))"
    r"|\\(?P<escaped>[!-/:-@\[-`{-~])"
    rf"|(?P<entity>{_ENTITY})"
    r"|(?P<ticks>`++)"
    r"|(?P<open>!?\[)|(?P<close>\])"
    r"|<(?P<autolink>[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*+|[^\s<>@/]++@[^\s<>@/]++)>"
    r"|(?P<comment><!--)|(?P<tag></?[A-Za-z][^<>]*+>)"
    r"|(?P<emphasis>\*++|_++|~~++)",
    re.MULTILINE,
)
_BREAK_TAG_RE = re.compile(r"<br\b", re.IGNORECASE)
# Sentinels in Plane 15 PUA keep hidden markup and whole atoms (URLs, entities)
# separate from visible text without discarding any Unicode code-point bits.
_HIDDEN_MARK = "\U000f0000"
_ATOM_OPEN = "\U000f0001"
_ATOM_CLOSE = "\U000f0002"
_ATOM_MISS = "\U000f0003"
_SENTINEL_ESC = "\U000f0004"
_SENTINEL_RE = re.compile(r"[\U000f0000-\U000f0004]")
# A URL, and text that still reads as an entity, are not made of words: each one
# matches only as a whole. The text is in lower case here.
_URL_CHAR = r"\s<>\[\]`\U000f0000-\U000f0004"
_ATOM_RE = re.compile(
    rf"{_ENTITY}|(?:(?:https?|ftp)://|www\.)[^{_URL_CHAR}]*[^{_URL_CHAR}.,;:!?)'\"*_~]"
)
# Occurrences of texts in one body that are looked at; after that, no text counts as shown.
_MAX_OCCURRENCES = 10_000
_MAX_LINK_PAREN_DEPTH = 32


def _escape_sentinels(text: str) -> str:
    """Escape literal PUA sentinel code points in input so internal marks never collide."""
    return _SENTINEL_RE.sub(f"{_SENTINEL_ESC}\\g<0>", text) if _SENTINEL_RE.search(text) else text


def _collapsed(text: str) -> str:
    return _HEADER_SPACE_RE.sub(" ", text).strip().casefold()


def _hidden(text: str) -> str:
    """Markup that a reader does not see, replaced by one non-matching word separator."""
    return _HIDDEN_MARK if text else ""


def _decode_entity(match: re.Match[str]) -> str:
    text = match[0]
    return html.unescape(text) if text[1] == "#" or text[1:] in html5 else text


def _match_link_tail(text: str, pos: int, max_scan: int) -> tuple[int | None, int]:
    """Scan a CommonMark inline link tail ``(destination [title])`` starting at ``pos``.

    Returns ``(end_pos_or_none, chars_scanned)``. Supports arbitrarily balanced
    parentheses up to ``_MAX_LINK_PAREN_DEPTH`` in linear time.
    """
    n = len(text)
    if pos >= n or text[pos] != "(" or max_scan <= 0:
        return None, 0
    limit = min(n, pos + max_scan)
    i = pos + 1
    space = _LINK_SPACE_RE.match(text, i, limit)
    if space is not None:
        i = space.end()
    if i >= limit:
        return None, i - pos
    if text[i] == ")":
        return i + 1, i + 1 - pos
    if text[i] == "<":
        i += 1
        while i < limit:
            ch = text[i]
            if ch == "\\" and i + 1 < limit and text[i + 1] != "\n":
                i += 2
                continue
            if ch == ">":
                i += 1
                break
            if ch in ("<", "\n"):
                return None, i - pos
            i += 1
        else:
            return None, i - pos
    else:
        depth = 0
        while i < limit:
            ch = text[i]
            if ch == "\\" and i + 1 < limit and text[i + 1] != "\n":
                i += 2
                continue
            if ch == "(":
                depth += 1
                if depth > _MAX_LINK_PAREN_DEPTH:
                    return None, i - pos
                i += 1
                continue
            if ch == ")":
                if depth == 0:
                    break
                depth -= 1
                i += 1
                continue
            if ch <= " " or ch == "\x7f":
                break
            i += 1
        if depth != 0:
            return None, i - pos
    after_dest = i
    space = _LINK_SPACE_RE.match(text, i, limit)
    if space is not None:
        i = space.end()
    if i < limit and text[i] == ")":
        return i + 1, i + 1 - pos
    if i > after_dest and i < limit and text[i] in ('"', "'", "("):
        title = _LINK_TITLE_RE.match(text, i, limit)
        if title is not None:
            i = title.end()
            space = _LINK_SPACE_RE.match(text, i, limit)
            if space is not None:
                i = space.end()
            if i < limit and text[i] == ")":
                return i + 1, i + 1 - pos
    return None, i - pos


class _MarkdownText:
    """Markdown read as text, in two forms.

    ``visible`` is what a reader sees: link text without destinations, and no
    emphasis, code or escape characters. ``source`` keeps the markup, for a
    description that the body holds as written. Only entities and backslash
    escapes are decoded in it, and what a reader does not see is hidden.
    Markup that is not certain to be markup stays in both. The time is linear.
    """

    __slots__ = ("_labels", "_link_fail_budget", "source", "visible")

    def __init__(self, markdown: str) -> None:
        self.visible: list[str] = []
        self.source: list[str] = []
        text = _escape_sentinels(markdown.replace("\r\n", "\n").replace("\r", "\n"))
        self._link_fail_budget = max(4_096, len(text))
        self._labels = {_collapsed(match[1]) for match in _DEFINITION_RE.finditer(text)} if "]:" in text else set()
        position = 0
        for start, end in fenced_spans(text):
            self._read(text[position:start])
            opener, _, rest = text[start:end].partition("\n")
            code, _, closer = rest.rpartition("\n")
            code = f"\n{_ENTITY_RE.sub(_decode_entity, code)}\n"
            self._add(code, _hidden(opener) + code + _hidden(closer))
            position = end
        self._read(text[position:])

    def _add(self, visible: str, source: str | None = None) -> None:
        self.visible.append(visible)
        self.source.append(visible if source is None else source)

    def _flush_emphasis(self, emphasis: dict[str, list[list[int]]]) -> None:
        """Materialize remaining unmatched emphasis runs once, keeping processing linear."""
        for marker, opened in emphasis.items():
            for index, count in opened:
                self.visible[index] = marker * count
            opened.clear()

    def _read(self, text: str) -> None:
        runs = _TickRuns(text)
        blanks = [match.start() for match in re.finditer(r"\n[ \t]*+(?=\n)", text)]
        # Open brackets and emphasis of the paragraph: where each is in
        # ``visible``, with the end of the bracket or the characters left.
        brackets: list[tuple[int, int]] = []
        emphasis: dict[str, list[list[int]]] = {"*": [], "_": [], "~": []}
        position = 0
        while (token := _MARKDOWN_TOKEN_RE.search(text, position)) is not None:
            self._add(text[position:token.start()])
            position = token.end()
            written = token[0]
            match token.lastgroup:
                case "definition":
                    self._add(_hidden(written))
                case "blank":
                    self._add("\n")
                    brackets.clear()
                    self._flush_emphasis(emphasis)
                case "hard_break":
                    self._add("", written)
                case "escaped":
                    self._add(written[1])
                case "entity":
                    self._add(_decode_entity(token))
                case "ticks":
                    closer = runs.closer(len(written), position)
                    if closer is None or bisect_left(blanks, position) != bisect_left(blanks, closer):
                        self._add(written)
                        continue
                    code = text[position:closer]
                    info, line_break, rest = code.partition("\n")
                    if len(written) > 2 and line_break:
                        code = f"{_hidden(info)}\n{rest}"  # A fence in a list item or a quote.
                    code = _ENTITY_RE.sub(_decode_entity, code)
                    self._add(code, written + code + written)
                    position = closer + len(written)
                case "open":
                    brackets.append((len(self.visible), position))
                    self._add(written)
                case "close":
                    position = self._close(text, position, brackets.pop() if brackets else None)
                case "autolink":
                    self._add(token["autolink"], written)
                case "comment":
                    end = text.find("-->", position)
                    if end < 0:
                        self._add(written)
                        self._add(_hidden(text[position:]))
                        self._flush_emphasis(emphasis)
                        return
                    position = end + 3
                    self._add("", _hidden(text[token.start():position]))
                case "tag":
                    self._add(" " if _BREAK_TAG_RE.match(written) else "", _hidden(written))
                case _:
                    self._emphasis(text, token, emphasis[written[0]])
        self._add(text[position:])
        self._flush_emphasis(emphasis)

    def _close(self, text: str, position: int, opened: tuple[int, int] | None) -> int:
        """Read a "]" that ends at ``position`` and what belongs to it; return the end of that."""
        link_end: int | None = None
        if text.startswith("(", position):
            tail_end, scanned = _match_link_tail(text, position, self._link_fail_budget)
            if tail_end is not None:
                link_end = tail_end
            else:
                self._link_fail_budget = max(0, self._link_fail_budget - scanned)
                guess = _LINK_GUESS_RE.match(text, position)
                link_end = guess.end() if guess is not None else None
                opened = None
        elif self._labels:
            reference = _LINK_REFERENCE_RE.match(text, position)
            if reference is not None and _collapsed(reference[1]) in self._labels:
                link_end = reference.end()
            elif opened is None or position - opened[1] > 1_000 or (
                _collapsed(text[opened[1]:position - 1]) not in self._labels
            ):
                opened = None
        else:
            opened = None
        hidden = _hidden(text[position:link_end]) if link_end is not None else ""
        if opened is None:
            self._add("]" + hidden)
        else:
            self.visible[opened[0]] = ""
            self._add("", "]" + hidden)
        return position if link_end is None else link_end

    def _emphasis(self, text: str, token: re.Match[str], opened: list[list[int]]) -> None:
        """Drop the characters of an emphasis run that pair with an earlier one."""
        run = token[0]
        before, after = text[token.start() - 1:token.start()], text[token.end():token.end() + 1]
        space_before, space_after = not before or before.isspace(), not after or after.isspace()
        word_before, word_after = before.isalnum(), after.isalnum()
        opens = not space_after and (word_after or not word_before)
        closes = not space_before and (word_before or not word_after)
        if run[0] == "_":
            opens, closes = opens and not word_before, closes and not word_after
        left = len(run)
        while closes and left and opened:
            _index, count = opened[-1]
            paired = min(left, count)
            left -= paired
            if count == paired:
                opened.pop()
            else:
                opened[-1][1] = count - paired
        if opens and left:
            opened.append([len(self.visible), left])
            self._add("", run)
        else:
            self._add(run[0] * left, run)


def _is_word(char: str) -> bool:
    return char.isalnum() or char in {_HIDDEN_MARK, _ATOM_OPEN, _ATOM_CLOSE}


class _ShownText:
    """What a rendered body shows, to ask whether it holds a description. Each text is looked up once."""

    __slots__ = ("_atoms", "_found", "_length", "_looks", "_source", "_visible")

    def __init__(self, body: str) -> None:
        self._atoms: dict[str, str] = {}
        read = _MarkdownText(body)
        self._visible = self._encode_atoms("".join(read.visible), register=True)
        self._source = self._encode_atoms("".join(read.source), register=True)
        self._length = len(_collapsed(body))
        self._looks = _MAX_OCCURRENCES
        self._found: dict[str, bool] = {}

    def _encode_atoms(self, text: str, *, register: bool) -> str:
        collapsed = _collapsed(text)
        if register:
            return _ATOM_RE.sub(
                lambda match: self._atoms.setdefault(match[0], f"{_ATOM_OPEN}{len(self._atoms)}{_ATOM_CLOSE}"),
                collapsed,
            )
        return _ATOM_RE.sub(lambda match: self._atoms.get(match[0], _ATOM_MISS), collapsed)

    def holds(self, text: str) -> bool:
        words = _collapsed(text)
        found = self._found.get(words)
        if found is None:
            # Escapes only add to a text, so one longer than the body is not in it.
            escaped = _escape_sentinels(text)
            written = self._as_written(text)
            found = self._found[words] = len(words) <= self._length and (
                self._in(self._visible, self._encode_atoms(escaped, register=False))
                or (bool(written) and self._in(self._source, self._encode_atoms(written, register=False)))
            )
        return found

    def _in(self, body: str, text: str) -> bool:
        """Whether ``body`` holds ``text`` as whole words."""
        end = 0
        while text and self._looks and (start := body.find(text, end)) >= 0:
            self._looks -= 1
            end = start + len(text)
            if not (start and _is_word(body[start - 1]) and _is_word(text[0])) and not (
                end < len(body) and _is_word(body[end]) and _is_word(text[-1])
            ):
                return True
        return False

    @staticmethod
    def _as_written(text: str) -> str:
        """``text`` as the source form of a plain-text body that holds it; empty without markup.

        Without markup the visible form decides. It alone can tell that
        "call" is only a part of a word in "**re**call".
        """
        read = _MarkdownText(_escape_plain_text_markdown_html(escape_plain_text(text)))
        source = "".join(read.source)
        return "" if source == "".join(read.visible) else source


def render_calendar_sections(events: list[CalendarEvent], body: str) -> tuple[list[str], bool]:
    """One section per event description that ``body`` does not already show.

    Invitations often repeat the message text as the description, and the same
    event in two calendar parts; each text is shown once. A description that
    was cut is left out only when the body shows its whole text. The
    description is the sender's: it is escaped as plain text. Also returns
    whether a section shown here had its description cut.
    """
    described = [event for event in events if event.description]
    if not described:
        return [], False
    shown = _ShownText(body)
    seen: set[tuple[str, str, bool]] = set()
    sections: dict[str, None] = {}
    truncated = False
    for event in described:
        full = event.full_description if event.description_truncated else event.description
        if full is not None and shown.holds(full):
            continue
        key = (event.summary, event.description, event.description_truncated)
        if key in seen:
            continue
        seen.add(key)
        section = f"{_calendar_header(event.summary)}\n\n{_escape_description(event.description)}"
        if event.description_truncated:
            section += f"\n\n{_CALENDAR_TRUNCATION_NOTE}"
        sections[section] = None
        truncated = truncated or event.description_truncated
    return list(sections), truncated


_REPORT_HEADINGS = {
    "message/delivery-status": "## Delivery report",
    "message/global-delivery-status": "## Delivery report",
    "message/disposition-notification": "## Disposition notification",
    "message/global-disposition-notification": "## Disposition notification",
    "message/feedback-report": "## Feedback report",
}
MAX_REPORT_FIELD_NAME = 100
MAX_REPORT_FIELD_VALUE = 1_000
MAX_REPORT_FIELDS_PER_BLOCK = 50
MAX_REPORT_BLOCKS = 100
MAX_REPORT_SECTIONS = 10
MAX_REPORT_TEXT_BYTES = 64 * 1024
_REPORT_LINE_BREAK_RE = re.compile(rb"\r\n|\r|\n")
_REPORT_BLANK_RE = re.compile(rb"[ \t]*")
# An RFC 5322 field name is printable US-ASCII without the colon.
_REPORT_FIELD_RE = re.compile(rb"([!-9;-~]+)[ \t]*:")
# C0 controls except tab, DEL and C1 controls.
_REPORT_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_REPORT_TAG_RE = re.compile("[\U000e0000-\U000e007f]+")
# Characters that would end a line or paragraph inside an inline code span.
_REPORT_NAME_BREAK_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_BACKTICK_RUN_RE = re.compile(r"`+")
_REPORT_SECTION_SEPARATOR_BYTES = 2
# Bytes of a field value decoded at a time; a value is read only until it is full.
_REPORT_VALUE_CHUNK = 4096


class ReportBudget:
    """Report sections and UTF-8 bytes of report text left for one converted document.

    One budget is shared by the outer message and every attached message
    rendered inside it, in MIME order, so nesting never resets the limits.
    """

    __slots__ = ("sections", "text_bytes")

    def __init__(self, sections: int = MAX_REPORT_SECTIONS, text_bytes: int = MAX_REPORT_TEXT_BYTES) -> None:
        self.sections = sections
        self.text_bytes = text_bytes

    def has_room(self) -> bool:
        return self.sections > 0 and self.text_bytes > _REPORT_SECTION_SEPARATOR_BYTES


def render_report_sections(
    parts: list[ReportPart],
    *,
    hidden_text_stats: HiddenTextStats | None = None,
    budget: ReportBudget | None = None,
) -> list[str | None]:
    """One section per report part, ``None`` for a part kept only as an attachment.

    Each part is rendered by ``render_report_section`` against one budget,
    a fresh one unless ``budget`` is given.
    """
    budget = ReportBudget() if budget is None else budget
    return [render_report_section(part, budget, hidden_text_stats=hidden_text_stats) for part in parts]


def render_report_section(
    part: ReportPart,
    budget: ReportBudget,
    *,
    hidden_text_stats: HiddenTextStats | None = None,
    attachment_name: str | None = None,
) -> str | None:
    """The fenced section for ``part``, or ``None`` when it is kept only as an attachment.

    A part gets no section when it holds no ``Name: value`` field, once
    ``budget`` has no section left, or once its report text (sections plus
    their separators, UTF-8) is used up; a rendered section is charged to
    ``budget``. ``attachment_name`` (default: the part's own filename) is the
    attachment a truncation note points to. With ``hidden_text_stats``,
    Unicode Tag characters are removed from rendered values and counted there.
    """
    heading = _REPORT_HEADINGS.get(part.content_type)
    if heading is None or not budget.has_room():
        return None
    section, exhausted = _report_section(
        part.payload,
        heading,
        attachment_name or part.filename,
        budget.text_bytes - _REPORT_SECTION_SEPARATOR_BYTES,
        hidden_text_stats,
    )
    if section is not None:
        budget.sections -= 1
        budget.text_bytes -= len(section.encode("utf-8")) + _REPORT_SECTION_SEPARATOR_BYTES
    if exhausted:
        budget.text_bytes = 0
    return section


def _report_lines(payload: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of each line of ``payload[start:end]``, without its line break."""
    end = len(payload) if end is None else end
    for line_break in _REPORT_LINE_BREAK_RE.finditer(payload, start, end):
        yield start, line_break.start()
        start = line_break.end()
    yield start, end


def _report_fields(payload: bytes) -> Iterator[tuple[int, int, int, int, int]]:
    """``(block, name start, name end, value start, field end)`` for every field, in order.

    Blocks are separated by blank lines and numbered from 0 in the order their
    first field appears. A field runs from its ``Name:`` line through the
    continuation lines that follow it. Lines that are neither a field nor a
    continuation of one, and continuations that follow such a line, are
    skipped. Only offsets are kept, so memory does not grow with the payload.
    """
    block = -1
    in_block = False
    field: list[int] | None = None
    for start, end in _report_lines(payload):
        if _REPORT_BLANK_RE.fullmatch(payload, start, end):
            if field is not None:
                yield cast("tuple[int, int, int, int, int]", (block, *field))
                field = None
            in_block = False
            continue
        if payload[start] in b" \t":
            if field is not None:
                field[3] = end
            continue
        if field is not None:
            yield cast("tuple[int, int, int, int, int]", (block, *field))
            field = None
        match = _REPORT_FIELD_RE.match(payload, start, end)
        if match is None:
            continue
        if not in_block:
            block += 1
            in_block = True
        field = [start, match.end(1), match.end(), end]
    if field is not None:
        yield cast("tuple[int, int, int, int, int]", (block, *field))


class _ReportValue:
    """A field value unfolded, cleaned and collapsed, kept to ``MAX_REPORT_FIELD_VALUE`` characters.

    Control characters are dropped, Unicode Tag runs removed (and counted
    with ``stats``), then every whitespace run collapses to one space. The
    caller runs the rest of the Unicode pass over the finished value. Text is
    added a chunk at a time and nothing is read once the value is full.
    """

    __slots__ = ("full", "_space", "_stats", "_tag_open", "_text")

    def __init__(self, stats: HiddenTextStats | None) -> None:
        self.full = False
        self._space = False
        self._stats = stats
        self._tag_open = False
        self._text = ""

    def add(self, text: str) -> None:
        text = _REPORT_CONTROL_RE.sub("", text)
        if not text:
            return
        if self._stats is not None:
            cleaned, runs = _REPORT_TAG_RE.subn("", text)
            if runs and self._tag_open and _REPORT_TAG_RE.match(text):
                runs -= 1  # The run started in the previous chunk.
            self._tag_open = _REPORT_TAG_RE.fullmatch(text[-1]) is not None
            if runs:
                self._stats.count += runs
                self._stats.reasons.add(REASON_UNICODE_TAG)
            text = cleaned
        words = text.split()
        if not words:
            self._space = self._space or bool(text)
            return
        joined = " ".join(words)
        if self._text and (self._space or text[0].isspace()):
            joined = " " + joined
        self._text += joined
        self._space = text[-1].isspace()
        if len(self._text) >= MAX_REPORT_FIELD_VALUE:
            self._text = self._text[:MAX_REPORT_FIELD_VALUE]
            self.full = True

    @property
    def text(self) -> str:
        return self._text


def _report_field_line(
    payload: bytes, name_start: int, name_end: int, value_start: int, end: int, stats: HiddenTextStats | None,
) -> str:
    """``Name: value`` for one field, read only as far as its rendered length needs."""
    name = payload[name_start:min(name_end, name_start + MAX_REPORT_FIELD_NAME)].decode("ascii")
    value = _ReportValue(stats)
    for start, stop in _report_lines(payload, value_start, end):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while not value.full:
            chunk = payload[start:min(stop, start + _REPORT_VALUE_CHUNK)]
            start += len(chunk)
            value.add(decoder.decode(chunk, final=start >= stop))
            if start >= stop:
                break
        if value.full:
            break
    text = value.text
    if stats is not None and text:
        # The other invisible carriers of the Unicode pass, with header rules
        # (no bidi control survives); the value is already bounded.
        cleaned = clean_text(text, stats, context="header")
        if cleaned is not text:
            text = " ".join(cleaned.split())
    return f"{name}: {text}" if text else f"{name}:"


def _code_span(text: str) -> str:
    """``text`` as a CommonMark inline code span, so no character in it is Markdown.

    The delimiter is one backtick longer than the longest backtick run inside;
    a space pads both sides when ``text`` starts or ends with a backtick or a
    space, and CommonMark strips exactly that padding again.
    """
    text = _REPORT_NAME_BREAK_RE.sub("_", text) or "attachment"
    ticks = "`" * (max((len(run) for run in _BACKTICK_RUN_RE.findall(text)), default=0) + 1)
    pad = " " if text[0] in "` " or text[-1] in "` " else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _report_note(name: str, *, fields: int, blocks: int, budget: bool) -> str:
    omitted = []
    if fields:
        omitted.append(f"{fields} field{'' if fields == 1 else 's'}")
    if blocks:
        omitted.append(f"{blocks} block{'' if blocks == 1 else 's'}")
    lead = "Report truncated at the 64 KiB limit for report text" if budget else "Report truncated"
    detail = f": {' and '.join(omitted)} omitted" if omitted else ""
    return f"{lead}{detail}. The attachment {name} holds the complete report."


def _report_section(
    payload: bytes, heading: str, attachment_name: str, budget: int, stats: HiddenTextStats | None,
) -> tuple[str | None, bool]:
    """The section for one report within ``budget`` UTF-8 bytes; whether the budget ran out.

    Fields render inside a fenced code block one backtick longer than the
    longest backtick run in it, so no value can close the fence. A block
    shows at most ``MAX_REPORT_FIELDS_PER_BLOCK`` fields and later blocks
    still render, up to ``MAX_REPORT_BLOCKS`` blocks; rendering stops when the
    budget runs out. A note then counts the omitted fields (of blocks partly
    shown) and blocks (not shown at all) and names, as a code span, the
    attachment that holds the complete decoded part. Fields past a limit are
    counted, never decoded.
    """
    name = _code_span(attachment_name)
    reserve = len(_report_note(name, fields=10**12, blocks=10**12, budget=True).encode("utf-8")) + 2
    # Heading, blank line and the "text" info string with its newline; the
    # fences are counted separately because their length depends on content.
    fixed = len(heading.encode("utf-8")) + 2 + len("text\n")
    lines: list[str] = []
    size = longest = 0
    omitted_fields = omitted_blocks = 0
    exhausted = False
    current = -1
    seen = shown = 0
    for block, name_start, name_end, value_start, end in _report_fields(payload):
        if block != current:
            current, seen, shown = block, 0, 0
        seen += 1
        if exhausted or block >= MAX_REPORT_BLOCKS or seen > MAX_REPORT_FIELDS_PER_BLOCK:
            if shown:
                omitted_fields += 1
            elif seen == 1:
                omitted_blocks += 1
            continue
        local = HiddenTextStats() if stats is not None else None
        line = _report_field_line(payload, name_start, name_end, value_start, end, local)
        pending = [line] if not lines or shown else ["", line]
        run = max([longest, *(len(m) for m in _BACKTICK_RUN_RE.findall(line))])
        grown = size + sum(len(item.encode("utf-8")) + 1 for item in pending)
        if fixed + 2 * max(3, run + 1) + grown + reserve > budget:
            exhausted = True
            if shown:
                omitted_fields += 1
            else:
                omitted_blocks += 1
            continue
        lines.extend(pending)
        size, longest = grown, run
        shown += 1
        if stats is not None and local is not None:
            stats.count += local.count
            stats.reasons.update(local.reasons)
    if not lines:
        return None, exhausted
    fence = "`" * max(3, longest + 1)
    section = f"{heading}\n\n{fence}text\n" + "".join(f"{line}\n" for line in lines) + fence
    if omitted_fields or omitted_blocks:
        note = _report_note(name, fields=omitted_fields, blocks=omitted_blocks, budget=exhausted)
        section = f"{section}\n\n{note}"
    return section, exhausted


def _attribution_header(zone: Zone, *, lead: str, key: str) -> str | None:
    from_ = _escaped_metadata(zone, f"{key}_from")
    if not from_:
        return None
    date = _escaped_metadata(zone, f"{key}_date")
    subject = _escaped_metadata(zone, f"{key}_subject")
    header = f"## {lead} {from_}"
    if date:
        header += f" ({date})"
    if subject:
        header += f" — {subject}"
    # HTML-derived values are Markdown whose image text is already escaped.
    return header if zone.source_kind == "html" else escape_image_text(header)


# A backslash escape (odd run) directly before an entity that
# _escape_plain_text_markdown_html wrote for "<", ">" or "&".
_ESCAPED_ENTITY_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\(&(?:lt|gt|amp);)")


def _escaped_metadata(zone: Zone, key: str) -> str | None:
    value = zone.metadata.get(key)
    if value is None:
        return None
    escaped = _escape_plain_text_markdown_html(value)
    if zone.source_kind == "html":
        # HTML-derived values are already Markdown, so a "<", ">" or "&" in them
        # may carry a backslash escape (the HTML adapter escapes markup-like "<",
        # html-to-markdown escapes "&" before entity-like text). The entity
        # escapes the character on its own; drop that backslash so it does not
        # quote the entity's ampersand. Pairs of literal backslashes stay.
        return escape_cut_code(_ESCAPED_ENTITY_RE.sub(r"\1\2", escaped))
    return escaped


def serialize_markdown(rendered: RenderedMarkdown) -> str:
    """Serialize a rendered markdown object to final document text."""
    # Only the emitter's final newline: a last value may end in Unicode whitespace.
    yaml_block = dump_yaml(rendered.front_matter).removesuffix("\n")
    body = rendered.body.strip()

    if body:
        return f"---\n{yaml_block}\n---\n\n{body}\n"
    return f"---\n{yaml_block}\n---\n"
