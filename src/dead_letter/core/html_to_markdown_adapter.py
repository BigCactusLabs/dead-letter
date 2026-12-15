"""Adapter around the html-to-markdown package."""

from __future__ import annotations

import re
from html import unescape
from typing import TYPE_CHECKING

from html_to_markdown import ConversionOptions, convert

from dead_letter.core._html_parser import parse_html
from dead_letter.core.forwarding import OUTLOOK_HEADER_LABELS
from dead_letter.core.html_conversation import _BLOCK_TAGS, _unwrap_preserving_boundaries
from dead_letter.core.render import _SAFE_AUTOLINK_RE

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser, LexborNode

_LIST_ITEM_RE = re.compile(r"^( *)(?P<marker>[-+*]|\d+[.)])(?P<space> +)")
# Leave ample room below the converter's hard 1024-element traversal limit.
_MAX_HTML_ELEMENT_DEPTH = 512
# Bound the size of repeated Markdown quote prefixes.
_MAX_BLOCKQUOTE_DEPTH = 64
_CONTENT_SKIPPING_WARNINGS = {
    "depth_limit_exceeded": "html_depth_limit",
    "truncated_input": "html_content_skipped",
}
# Elements the converter renders as code spans or code blocks; their text is
# literal in Markdown and must reach the converter unchanged.
_CODE_TEXT_TAGS = frozenset({"pre", "code", "kbd", "samp", "tt"})
# Characters that can follow "<" in CommonMark raw HTML (a tag name, "/", "!",
# "?") or an autolink (a scheme or an email local part).
_MARKUP_AFTER_LESS_THAN = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.!#$%&'*+/=?^_`{|}~-"
)
# Longest text after "<" checked for an email autolink; longer ones are escaped.
_MAX_AUTOLINK_LENGTH = 1024
# Private-use code points that can stand in for a text "<" during conversion.
_LESS_THAN_SENTINEL_RANGES = ((0xE000, 0xF900), (0xF0000, 0xFFFFE), (0x100000, 0x10FFFE))
# A text line break that would start a Markdown line with a code fence, or
# with quote or list markers that the next text node may continue into one.
# (The converter folds a line break that ends a text node into a space.)
_SOFT_BREAK_BLOCK_START_RE = re.compile(
    r"\n[ \t]*+(?:(?:>|[-+*]|\d{1,9}+[.)])[ \t]*+)*+(?=[`~])"
    r"|\n[ \t]*+(?:(?:>|[-+*]|\d{1,9}+[.)])[ \t]*+)++\Z"
)
# A fenced code block opener after any block-quote markers and list markers.
_FENCE_OPEN_RE = re.compile(
    r"(?P<prefix>(?:[ ]*+(?:>|(?:[-+*]|\d{1,9}[.)])(?=[ ]))[ ]*+)*+)[ ]*+(?P<fence>`{3,}+|~{3,}+)(?P<info>.*)"
)


def _flatten_deep_html_tree(
    tree: LexborHTMLParser,
    html: str,
    *,
    warnings: list[dict[str, str]] | None = None,
    force_serialize: bool = False,
) -> str:
    root = tree.root
    if root is None:
        return html
    stack = [(root, 0, False, 0)]
    unwrap = []
    while stack:
        node, parent_depth, in_pre, parent_quote_depth = stack.pop()
        if node.next is not None:
            stack.append((node.next, parent_depth, in_pre, parent_quote_depth))
        child = node.child
        tag = node.tag
        non_element = tag is None or tag.startswith("-")
        depth = parent_depth + (not non_element)
        quote_depth = parent_quote_depth + (tag == "blockquote")
        child_in_pre = in_pre or tag == "pre"
        # Reserve one level for block-boundary markers inserted by unwrapping.
        if not non_element and (depth >= _MAX_HTML_ELEMENT_DEPTH or quote_depth > _MAX_BLOCKQUOTE_DEPTH):
            unwrap.append((node, in_pre))
            depth = parent_depth
            quote_depth = parent_quote_depth
        if child is not None:
            stack.append((child, depth, child_in_pre, quote_depth))
    # Plan before mutating: unwrapping changes the last child's next pointer.
    for node, in_pre in unwrap:
        _unwrap_preserving_boundaries(node, in_pre=in_pre)
    if unwrap and warnings is not None:
        warnings.append({
            "code": "html_depth_flattened",
            "message": "Deeply nested HTML was flattened; text was preserved and formatting beyond the depth limit was reduced",
            "severity": "warning",
        })
    if not unwrap and not force_serialize:
        return html
    serialized = tree.html
    return html if serialized is None else serialized


def _flatten_deep_html(html: str, *, warnings: list[dict[str, str]] | None = None) -> str:
    return _flatten_deep_html_tree(parse_html(html), html, warnings=warnings)


def _text_preserving_fallback(html: str, *, sentinel: str | None = None) -> str:
    """Extract text without the converter; a text "<" is escaped, never markup."""
    tree = parse_html(html)
    root = tree.body or tree.root
    if root is None:
        return ""
    stack = [(root, False)]
    parts: list[str] = []
    while stack:
        node, exiting = stack.pop()
        if exiting:
            if parts and parts[-1] != "\n\n":
                parts.append("\n\n")
            continue
        if node.mem_id != root.mem_id and node.next is not None:
            stack.append((node.next, False))
        if node.tag == "-text":
            text = node.text_content or ""
            parts.append(text if sentinel is None else text.replace(sentinel, "<"))
        elif node.tag == "br":
            parts.append("\n")
        elif node.tag == "img":
            parts.append(node.attributes.get("alt") or "")
        else:
            if node.tag in _BLOCK_TAGS:
                if parts and parts[-1] != "\n\n":
                    parts.append("\n\n")
                stack.append((node, True))
            if node.child is not None:
                stack.append((node.child, False))
    # Escape the joined text: a "<" and its tag name can sit in two nodes.
    return _escape_less_than("".join(parts).strip(), "<")


def _text_nodes_to_neutralize(tree: LexborHTMLParser) -> list[tuple[LexborNode, str, bool, bool]]:
    """Text nodes holding a "<" outside code, or a line break outside ``pre``.

    Each entry is the node, its text, and whether it sits inside code and
    inside ``pre``.
    """
    root = tree.root
    if root is None:
        return []
    found: list[tuple[LexborNode, str, bool, bool]] = []
    stack = [(root, False, False)]
    while stack:
        node, in_code, in_pre = stack.pop()
        if node.next is not None:
            stack.append((node.next, in_code, in_pre))
        tag = node.tag
        if tag == "-text":
            text = node.text_content
            if text and (
                ("<" in text and not in_code)
                or (not in_pre and ("\n" in text or "\r" in text))
            ):
                found.append((node, text, in_code, in_pre))
        elif node.child is not None:
            stack.append((node.child, in_code or tag in _CODE_TEXT_TAGS, in_pre or tag == "pre"))
    return found


def _pick_less_than_sentinel(html: str) -> str | None:
    """Return a private-use character that no text or attribute of *html* holds."""
    present = set(unescape(html))
    for start, stop in _LESS_THAN_SENTINEL_RANGES:
        for code_point in range(start, stop):
            if chr(code_point) not in present:
                return chr(code_point)
    return None


def _escape_less_than(text: str, marker: str) -> str:
    """Write each *marker* in *text* as an escaped, literal "<".

    A run of backslashes just before it keeps its own meaning: an odd run gets
    one more backslash so that the run cannot consume the escape. A "<" that
    no tag, comment, declaration or autolink can start with (one followed by
    a space, another "<" or the end of a line) stays as it is, and, as in
    plain text, so does an attribute-free email autolink (``<a@example.com>``).
    """
    if marker not in text:
        return text
    pieces = text.split(marker)
    out = [pieces[0]]
    for piece in pieces[1:]:
        if piece[:1] not in _MARKUP_AFTER_LESS_THAN or _SAFE_AUTOLINK_RE.match(
            "<" + piece[:_MAX_AUTOLINK_LENGTH]
        ):
            out.append("<")
            out.append(piece)
            continue
        previous = out[-1]
        run = len(previous) - len(previous.rstrip("\\"))
        out.append("\\\\<" if run % 2 else "\\<")
        out.append(piece)
    return "".join(out)


class _CodeFenceTracker:
    """Follow fenced code blocks through converter Markdown, one line at a time.

    The converter writes every code block as a fence (``code_block_style``
    is backticks; text indentation is escaped or dropped), possibly behind
    block-quote and list-item prefixes. An opener is a run of three or more
    backticks or tildes after those prefixes. A line closes the block only
    when its prefix holds the opener's number of ``>`` markers and nothing
    else but spaces, its fence starts within three columns of the opener's
    container, uses the opener's character with at least the opener's length,
    and is followed by nothing but whitespace. Doubtful lines stay inside the
    block, so a pass that skips code lines never rewrites code it misread.
    """

    __slots__ = ("_open",)

    def __init__(self) -> None:
        self._open: tuple[int, int, str, int] | None = None

    def in_code(self, line: str) -> bool:
        """Return whether *line* opens, continues or closes a fenced code block."""
        if self._open is None:
            match = _FENCE_OPEN_RE.fullmatch(line)
            if match is None:
                return False
            fence = match["fence"]
            if fence[0] == "`" and "`" in match["info"]:
                return False
            prefix = match["prefix"]
            self._open = (prefix.count(">"), len(prefix), fence[0], len(fence))
            return True
        quotes, container, char, length = self._open
        start = len(line) - len(line.lstrip(" >"))
        prefix = line[:start]
        if prefix.count(">") == quotes and container <= start <= container + 3:
            rest = line[start:]
            run = len(rest) - len(rest.lstrip(char))
            if run >= length and not rest[run:].strip(" \t"):
                self._open = None
        return True


def _skipping_warning_kinds(result: object) -> set[str]:
    warnings = result.get("warnings", []) if isinstance(result, dict) else getattr(result, "warnings", [])
    kinds = set()
    for warning in warnings:
        kind = warning.get("kind") if isinstance(warning, dict) else getattr(warning, "kind", "")
        kinds.add(str(getattr(kind, "value", kind)))
    return kinds & _CONTENT_SKIPPING_WARNINGS.keys()


def _markdown_content(result: object) -> str:
    if isinstance(result, str):
        return result.strip()

    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, str):
            return content.strip()

    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content.strip()

    raise TypeError(f"Unsupported html-to-markdown result: {type(result).__name__}")


# A bold reply-header label ("**Sent:**") as Outlook's HTML projects it.
_BOLD_HEADER_LABEL_RE = re.compile(
    r"^\*\*(?:"
    + "|".join(
        re.escape(label)
        for label in sorted(
            {label for labels in OUTLOOK_HEADER_LABELS.values() for label in labels},
            key=len,
            reverse=True,
        )
    )
    + r")[ \t\u00a0]?[:：]\*\*",
    re.IGNORECASE,
)


def _join_wrapped_header_lines(markdown: str) -> str:
    """Rejoin a reply-header value that the HTML source wrapped mid-line.

    Outlook 2003 puts the whole From/Sent/To/Subject block in one paragraph,
    with ``<br>`` between fields and source newlines inside a value. The
    converter keeps those newlines, so "Sent: ... 12:06\\nPM" reads as a header
    line followed by body text and the block splits in two. A line break
    without a Markdown hard break is only whitespace in the source.
    """
    if "**" not in markdown:
        return markdown
    lines: list[str] = []
    open_value = False
    fences = _CodeFenceTracker()
    for line in markdown.split("\n"):
        # Code is verbatim: never join into, out of or across a fence.
        if fences.in_code(line):
            lines.append(line)
            open_value = False
            continue
        is_label = _BOLD_HEADER_LABEL_RE.match(line) is not None
        if open_value and line.strip() and not is_label:
            lines[-1] = f"{lines[-1].rstrip()} {line.lstrip()}"
        else:
            lines.append(line)
            if not is_label:
                open_value = False
                continue
        open_value = not line.endswith(("  ", "\\"))
    return "\n".join(lines)


def _normalize_list_indentation(markdown: str) -> str:
    """Indent nested list items beneath their parent marker content."""
    list_stack: list[tuple[int, int]] = []
    lines: list[str] = []
    fences = _CodeFenceTracker()

    # Split on "\n" only: other line separators are text to CommonMark.
    for line in markdown.split("\n"):
        match = None if fences.in_code(line) else _LIST_ITEM_RE.match(line)
        if match is None:
            lines.append(line)
            continue

        indent = len(match.group(1))
        if indent % 2:
            lines.append(line)
            continue

        depth = indent // 2
        if depth and len(list_stack) < depth:
            lines.append(line)
            continue

        if depth:
            parent_indent, parent_marker_width = list_stack[depth - 1]
            normalized_indent = parent_indent + parent_marker_width
        else:
            normalized_indent = 0

        marker_width = len(match.group("marker")) + len(match.group("space"))
        list_stack[depth:] = [(normalized_indent, marker_width)]
        lines.append(" " * normalized_indent + line[indent:])

    return "\n".join(lines)


def convert_html_to_markdown(
    html: str,
    *,
    warnings: list[dict[str, str]] | None = None,
    parsed_tree: LexborHTMLParser | None = None,
) -> str:
    """Convert sanitized HTML to Markdown using dead-letter's stable options.

    Text never becomes markup. The converter escapes a "<" only when the rest
    of the same text node spells a tag, so a "<" whose tag name sits in the
    next node, or one that spells an autolink, would stay live. Every text
    "<" outside code therefore reaches the converter as a private-use
    sentinel and comes back as an escaped "\\<"; when no sentinel is free,
    the converter escapes all text punctuation instead. The converter also
    keeps a text newline as a Markdown line break without escaping what
    follows, so a newline (or carriage return) outside ``pre`` that would
    start a line with a code fence, possibly behind quote or list markers,
    becomes the space HTML renders it as.
    """
    # HTML input preprocessing reads every CR and CRLF as LF; the converter's
    # parser does not, and would carry a raw CR into the Markdown.
    if "\r" in html:
        html = html.replace("\r\n", "\n").replace("\r", "\n")
    tree = parsed_tree if parsed_tree is not None else parse_html(html)
    targets = _text_nodes_to_neutralize(tree)
    sentinel = None
    escape_misc = False
    if any("<" in text and not in_code for _node, text, in_code, _in_pre in targets):
        sentinel = _pick_less_than_sentinel(html)
        escape_misc = sentinel is None
    changed = False
    for node, text, in_code, in_pre in targets:
        neutral = text
        if not in_pre:
            neutral = _SOFT_BREAK_BLOCK_START_RE.sub(" ", neutral.replace("\r", " "))
        if not in_code and sentinel is not None:
            neutral = neutral.replace("<", sentinel)
        if neutral != text:
            node.replace_with(neutral)
            changed = True
    flattened = _flatten_deep_html_tree(tree, html, warnings=warnings, force_serialize=changed)
    result = convert(
        flattened,
        options=ConversionOptions(
            heading_style="atx",
            code_block_style="backticks",
            output_format="markdown",
            list_indent_width=2,
            bullets="-",
            escape_misc=escape_misc,
        ),
    )
    skipping = _skipping_warning_kinds(result)
    if skipping:
        if warnings is not None:
            for kind in sorted(skipping):
                warnings.append({
                    "code": _CONTENT_SKIPPING_WARNINGS[kind],
                    "message": "HTML rendering reached a content limit; text was preserved with reduced formatting",
                    "severity": "warning",
                })
        return _text_preserving_fallback(flattened, sentinel=sentinel)
    # CommonMark ends a line at "\r" too; give later passes the same lines.
    markdown = _markdown_content(result).replace("\r\n", "\n").replace("\r", "\n")
    if sentinel is not None:
        markdown = _escape_less_than(markdown, sentinel)
    return _join_wrapped_header_lines(_normalize_list_indentation(markdown))
