"""Adapter around the html-to-markdown package."""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass, field
from html import unescape
from typing import TYPE_CHECKING

from html_to_markdown import ConversionOptions, convert

from dead_letter.core._html_parser import parse_html
from dead_letter.core.code_fences import _CodeFenceTracker
from dead_letter.core.forwarding import OUTLOOK_HEADER_LABELS
from dead_letter.core.html_conversation import _BLOCK_TAGS, _unwrap_preserving_boundaries
from dead_letter.core.plain_fences import escape_image_text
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
# Private-use code points that can stand in for a text character during conversion.
_LESS_THAN_SENTINEL_RANGES = ((0xE000, 0xF900), (0xF0000, 0xFFFFE), (0x100000, 0x10FFFE))
# Elements whose start tag drops a line break right after it when parsed.
_LEADING_NEWLINE_TAGS = frozenset({"pre", "listing", "textarea"})
# A text line break with the blank lines, spaces, tabs, quote markers and
# list markers after it: what may stand before a code fence on a new line.
_LINE_BREAK_RUN_RE = re.compile(r"\n(?:[ \t\n]|>|[-+*]|\d{1,9}+[.)])*+")
_BLANK_RUN_RE = re.compile(r"[ \t\n]++")

# Elements around a ``pre`` that leave its fence on lines of its own.
_FENCE_PARENTS = frozenset({"body", "div", "p", "blockquote", "ul", "ol", "li"})
_MARKER_END_RE = re.compile(r"(?:[-+*>]|\d[.)])\Z")
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_IMAGE_TEXT_RE = re.compile(r"!|\\++|\[|\]|`++|[^!\\\[\]`]++")
_ALT_TOKEN_RE = re.compile(r"\\*+([\[\]]|`++)")
_ATTRIBUTE_BREAK_RE = re.compile(r"[ \t]*+[\r\n]\s*+")
_IMAGE_OPENER_RE = re.compile(r"!\[")
_IMAGE_OR_CODE_RE = re.compile(r"!\[|`")
_WHITESPACE_RE = re.compile(r"\s")
_NOT_SPACE_RE = re.compile(r"\S")
# Blank lines, which end every inline construct, behind any quote markers.
_PARAGRAPH_BREAK_RE = re.compile(r"(\n(?:[ \t>]*+\n)++)")
# The roles a text character can have next to an image, and the character:
# "!" before a bracket, the "[" after it, a "[" inside or right behind the
# image text, a "]" closing one, a backtick, what follows a "]" in a link or
# a definition, a backslash before any of these, a "[" in a title or alt text,
# and a "]" in alt text.
_ROLES = {
    "bang": "!", "opener": "[", "nested": "[", "closer": "]", "tick": "`",
    "paren": "(", "colon": ":", "slash": "\\", "title": "[", "alt_end": "]",
}


def _flatten_deep_html_tree(
    tree: LexborHTMLParser,
    html: str,
    *,
    warnings: list[dict[str, str]] | None = None,
) -> str:
    """Unwrap elements beyond the depth limits and return the HTML to convert.

    Returns *html* itself when nothing was unwrapped.
    """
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
    if not unwrap:
        return html
    return _serialize_tree(tree, html)


def _serialize_tree(tree: LexborHTMLParser, html: str) -> str:
    """Serialize *tree* so that parsing the result gives back the same text.

    The parser drops a line break right after a ``pre`` start tag (and a
    leading ``&#13;`` character reference serializes as a raw CR that the next
    parse reads as a line break too), and the serializer does not write the
    extra one that would keep it, so each round trip would take a leading line
    break from every ``pre``.
    """
    root = tree.root
    if root is not None:
        for node in root.traverse():
            first = node.child if node.tag in _LEADING_NEWLINE_TAGS else None
            if first is not None and first.tag == "-text" and (first.text_content or "").startswith(("\n", "\r")):
                first.insert_before("\n")
    serialized = tree.html
    return html if serialized is None else serialized


def _flatten_deep_html(html: str, *, warnings: list[dict[str, str]] | None = None) -> str:
    return _flatten_deep_html_tree(parse_html(html), html, warnings=warnings)


def _text_preserving_fallback(html: str, *, sentinels: dict[str, str] | None = None) -> str:
    """Extract text without the converter; a text "<" or image is escaped, never markup.

    *sentinels* maps each stand-in character of *html* to the text it stands for.
    """
    tree = parse_html(html)
    root = tree.body or tree.root
    if root is None:
        return ""
    stack = [(root, False)]
    parts: list[str] = []
    restore = str.maketrans(sentinels or {})
    while stack:
        node, exiting = stack.pop()
        if exiting:
            if parts and parts[-1] != "\n\n":
                parts.append("\n\n")
            continue
        if node.mem_id != root.mem_id and node.next is not None:
            stack.append((node.next, False))
        if node.tag == "-text":
            parts.append((node.text_content or "").translate(restore))
        elif node.tag == "br":
            parts.append("\n")
        elif node.tag == "img":
            parts.append((node.attributes.get("alt") or "").translate(restore))
        else:
            if node.tag in _BLOCK_TAGS:
                if parts and parts[-1] != "\n\n":
                    parts.append("\n\n")
                stack.append((node, True))
            if node.child is not None:
                stack.append((node.child, False))
    # Escape the joined text: a "<" and its tag name can sit in two nodes.
    return escape_image_text(_escape_less_than("".join(parts).strip(), "<"))


def _fold_block_start_breaks(text: str) -> str:
    """Fold each line break of *text* that could start a line with a code fence.

    The converter keeps a text line break as a Markdown line break without
    escaping what follows. A break followed, after any blank lines, quote
    markers and list markers, by a backtick or tilde, or one whose markers
    run to the end of the text node (the next node may start with a fence),
    would open a fence. Each blank stretch holding such a break, with the
    spaces and tabs before it, becomes the one space HTML renders it as;
    every other character stays, in order. (The converter folds a bare line
    break that ends a text node into a space itself.)
    """
    if "\n" not in text:
        return text
    parts: list[str] = []
    start = 0
    for run in _LINE_BREAK_RUN_RE.finditer(text):
        end = run.end()
        if end < len(text) and text[end] not in "`~":
            continue
        if end == len(text) and not run.group().strip(" \t\n"):
            continue
        parts.append(text[start : run.start()].rstrip(" \t"))
        parts.append(_BLANK_RUN_RE.sub(lambda blank: " " if "\n" in blank.group() else blank.group(), run.group()))
        start = end
    parts.append(text[start:])
    return "".join(parts)


@dataclass(slots=True)
class _Piece:
    """A text node, link or image of the document, in document order.

    ``text`` is the node's text, or the alt text of an image. ``marks`` maps
    positions in it to the role of the character there. An image in a heading
    is a "text" piece: the converter writes only its alt text.
    """

    node: LexborNode
    kind: str
    text: str = ""
    in_code: bool = False
    in_pre: bool = False
    # The outermost code or pre element around the piece.
    code: LexborNode | None = None
    marks: dict[int, str] = field(default_factory=dict)


def _document_pieces(tree: LexborHTMLParser) -> list[_Piece]:
    root = tree.root
    if root is None:
        return []
    pieces: list[_Piece] = []
    stack: list[tuple[LexborNode, bool, bool, bool, LexborNode | None]] = [(root, False, False, False, None)]
    while stack:
        node, in_code, in_pre, in_heading, code = stack.pop()
        if node.next is not None:
            stack.append((node.next, in_code, in_pre, in_heading, code))
        tag = node.tag
        if tag == "-text":
            if text := node.text_content:
                if not in_pre:
                    text = _fold_block_start_breaks(text.replace("\r", " "))
                pieces.append(_Piece(node, "text", text, in_code, in_pre, code))
            continue
        if tag == "img":
            alt = node.attributes.get("alt") or ""
            pieces.append(_Piece(node, "text" if in_heading or in_code else "image", alt, in_code, in_pre, code))
        elif tag == "a" and not in_pre:
            pieces.append(_Piece(node, "link"))
        if node.child is not None:
            is_code = tag in _CODE_TEXT_TAGS
            if code is None and is_code:
                code = node
            if tag == "pre":
                # Without text it still gets a fence.
                pieces.append(_Piece(node, "text", "", True, True, code))
            stack.append((
                node.child, in_code or is_code, in_pre or tag == "pre", in_heading or tag in _HEADING_TAGS, code
            ))
    return pieces


def _unwrap_unsafe_code(tree: LexborHTMLParser, pieces: list[_Piece]) -> bool:
    """Make text of code whose delimiters a Markdown reader could misread.

    The text of such code would be read as Markdown, or a code span would run
    over a real image. It happens in three shapes, and only where an image is
    at stake. A "|" ends a table cell even inside a code span, so code holding
    one can be cut open, with the code next to it, when the body has a table or
    other text could spell one. The converter
    writes neighbouring code elements without a gap, so when one holds a
    backtick their delimiters can join into a run that closes nothing. And it
    writes the fence of a ``pre`` in the middle of a line, or without the
    indentation of its list item, inside elements such as ``b`` or ``td`` and
    behind text that ends in a list or quote marker.
    """
    roots: dict[int, LexborNode] = {}
    chunks: dict[int, list[str]] = {}
    neighbours: list[tuple[int, int]] = []
    after_marker: set[int] = set()
    previous: int | None = None
    tail = ""
    for piece in pieces:
        current = None if piece.code is None else piece.code.mem_id
        if current is None:
            # The longest marker has ten characters.
            tail = (tail + "".join(piece.text[-64:].split()))[-10:] if piece.kind == "text" else ""
        if piece.code is not None and current is not None:
            if current not in roots and _MARKER_END_RE.search(tail):
                after_marker.add(current)
            tail = ""
            roots[current] = piece.code
            chunks.setdefault(current, []).append(piece.text)
            if previous is not None and previous != current:
                neighbours.append((previous, current))
        previous = current
    texts = {root: "".join(parts) for root, parts in chunks.items()}
    has_opener = any("![" in text for text in texts.values())
    unsafe: dict[int, LexborNode] = {}
    if has_opener:
        other = "".join(piece.text for piece in pieces if not piece.in_code)
        may_be_table = "|" in other and "-" in other or tree.css_first("table") is not None
        nested_tables = tree.css_first("table table") is not None
        for root, node in roots.items():
            if any(inner.tag == "pre" for inner in node.traverse()):
                if root in after_marker or not _has_plain_fence(node):
                    unsafe[root] = node
            elif "|" in texts[root]:
                # The converter does not always escape a "|" inside nested tables.
                if nested_tables if _in_table(node) else may_be_table:
                    unsafe[root] = node
    if has_opener or any(piece.kind == "image" for piece in pieces):
        for pair in neighbours:
            if any("`" in texts[root] for root in pair):
                unsafe.update((root, roots[root]) for root in pair if roots[root].tag != "pre")
    for root in unsafe.values():
        inner = list(root.traverse())
        if any(node.tag == "pre" for node in inner):
            for node in inner:
                if node.tag == "-text":
                    _write_breaks_as_elements(tree, node)
        for node in inner:
            if node.tag == "pre":
                _unwrap_preserving_boundaries(node, in_pre=False)
            elif node.tag in _CODE_TEXT_TAGS:
                node.unwrap()
    return bool(unsafe)


def _has_plain_fence(node: LexborNode) -> bool:
    """Whether the converter gives the ``pre`` element *node* a fence of its own lines."""
    if node.tag != "pre" or any(inner.tag == "pre" and inner.mem_id != node.mem_id for inner in node.traverse()):
        return False
    parent = node.parent
    while parent is not None and parent.tag in _FENCE_PARENTS:
        parent = parent.parent
    return parent is None or parent.tag in ("html", "-document")


def _write_breaks_as_elements(tree: LexborHTMLParser, node: LexborNode) -> None:
    """Replace each line break in the text *node* with a ``br`` element."""
    first, *lines = (node.text_content or "").split("\n")
    if not lines:
        return
    for line in (first, *lines[:-1]):
        node.insert_before(line)
        node.insert_before(tree.create_node("br"))
    node.replace_with(lines[-1])


def _in_table(node: LexborNode) -> bool:
    parent = node.parent
    while parent is not None and parent.tag != "table":
        parent = parent.parent
    return parent is not None


# One character of a piece, by its index in the text.
_Position = tuple[_Piece, int]


def _mark_image_text(pieces: list[_Piece]) -> None:
    """Give a role to each text character that could make or break an image.

    Whether a "!" ends up right before a bracket is only known once the
    converter has written its own markup, so every "!" with nothing but white
    space before the next bracket or link is marked, and so is every bracket
    from there to the end of the image text. Backticks are marked when the
    document holds an image or an image opener: a text backtick could pair
    with one of a code span and expose its content, or hide a real image.
    """
    ticks: list[tuple[_Piece, int, int, list[_Position]]] = []
    tails: list[_Position] = []
    bang: tuple[_Position, list[_Position]] | None = None
    slashes: list[_Position] = []
    depth = 0
    follows = closed = need_ticks = has_image = False

    def mark(role: str, position: _Position, before: list[_Position]) -> None:
        position[0].marks[position[1]] = role
        for piece, index in before:
            piece.marks[index] = "slash"

    for piece in pieces:
        if piece.kind == "link":
            if bang is not None:
                mark("bang", *bang)
                need_ticks = True
            follows = closed = False
            continue
        if piece.kind == "image" or piece.in_code:
            if piece.kind == "image":
                has_image = True
                # A "|" in alt text can cut the image open where text spells a table.
                has_opener = "![" in piece.text
                for token in _ALT_TOKEN_RE.finditer(piece.text):
                    before = [(piece, index) for index in range(token.start(), token.start(1))]
                    if token[1][0] == "`":
                        ticks.append((piece, token.start(1), token.end(), before))
                    elif has_opener:
                        mark("title" if token[1] == "[" else "alt_end", (piece, token.start(1)), before)
            elif not piece.text.strip():
                # The converter can drop blank code.
                continue
            elif "!" in piece.text:
                need_ticks = True
            bang, slashes, follows, closed = None, [], False, False
            continue
        for token in _IMAGE_TEXT_RE.finditer(piece.text):
            text, start = token.group(), token.start()
            char = text[0]
            here = (piece, start)
            if char == "\\":
                slashes.extend((piece, index) for index in range(start, token.end()))
                follows = closed = False
                continue
            if char == "!":
                bang = (here, slashes)
            elif char == "[":
                if bang is not None:
                    mark("bang", *bang)
                    mark("opener", here, slashes)
                    need_ticks = True
                    depth = 1
                elif depth or follows:
                    mark("nested", here, slashes)
                    depth += 1
                bang = None
            elif char == "]":
                if depth:
                    mark("closer", here, slashes)
                    depth -= 1
                    follows = depth == 0
                else:
                    follows = False
                bang, slashes, closed = None, [], True
                continue
            elif char == "`":
                ticks.append((piece, start, token.end(), slashes))
                bang = None
            else:
                if closed and char in "(:":
                    tails.append(here)
                if not text.isspace():
                    bang = None
            slashes = []
            follows = closed = False
    if need_ticks or has_image:
        for piece, start, end, before in ticks:
            mark("tick", (piece, start), before)
            piece.marks.update(dict.fromkeys(range(start + 1, end), "tick"))
    if need_ticks or has_image:
        for piece, index in tails:
            piece.marks[index] = "paren" if piece.text[index] == "(" else "colon"


def _attribute_changes(piece: _Piece) -> dict[str, str]:
    """New values for the destination and title of a link or image.

    A title or destination shows up as text when the link around it is not
    one for a Markdown reader. Neither may then spell an image or open a code
    span, and a line break in a title may not start a new paragraph.
    """
    attributes = piece.node.attributes
    changes = {}
    for name in ("href", "src"):
        value = attributes.get(name)
        if value and ("![" in value or "`" in value):
            changes[name] = value.replace("![", "!%5B").replace("`", "%60")
    title = attributes.get("title")
    if title and ("![" in title or "`" in title or "\n" in title or "\r" in title):
        changes["title"] = _ATTRIBUTE_BREAK_RE.sub(" ", title)
    return changes


def _marked_text(piece: _Piece, sentinels: dict[str, str]) -> str:
    if not piece.marks:
        return piece.text
    parts: list[str] = []
    copied = 0
    for index in sorted(piece.marks):
        parts += (piece.text[copied:index], sentinels[piece.marks[index]])
        copied = index + 1
    parts.append(piece.text[copied:])
    return "".join(parts)


def _restore_image_text(markdown: str, sentinels: dict[str, str], *, escape_all: bool) -> str:
    """Put the marked characters back, escaped where they would be markup.

    A "!" right before a link gets a backslash and the link stays live. Text
    that spells an image gets one before each of its brackets. A backtick gets
    one in a paragraph that holds an image or either of these, and the "(" or
    ":" behind a "]" gets one when a link or definition starting there would
    take in a real image or a delimiter of code in a paragraph with an image. *escape_all* is for text whose other punctuation
    the converter escaped.
    """
    slash = sentinels["slash"]
    token_re = re.compile(f"{slash}+|[{''.join(sentinels.values())}]")
    opener_re = re.compile(f"[*_~={slash}]*+{sentinels['opener']}")
    fence_re = re.compile(
        rf"^((?:[ \t>]|(?:[-+*]|\d{{1,9}}[.)])(?=[ \t]))*+)(?={sentinels['tick']}{{3}})", re.MULTILINE
    )
    roles = {sentinel: role for role, sentinel in sentinels.items()}

    def restore(paragraph: str) -> str:
        if token_re.search(paragraph) is None:
            return paragraph
        images = _IMAGE_OPENER_RE.search(paragraph) is not None
        # Text backticks are still sentinels here: these delimit code.
        kept = [match.start() for match in _IMAGE_OR_CODE_RE.finditer(paragraph)] if images else []
        before_link: set[int] = set()
        before_opener: set[int] = set()
        openers: set[int] = set()
        for match in re.finditer(sentinels["bang"], paragraph):
            if paragraph.startswith("[", match.end()):
                before_link.add(match.start())
            elif opener := opener_re.match(paragraph, match.end()):
                before_opener.add(match.start())
                openers.add(opener.end() - 1)
        escape_ticks = escape_all or images or bool(before_link or openers)
        if not escape_ticks:
            # The converter escapes a fence at the start of a line, but it did
            # not see this one.
            paragraph = fence_re.sub(r"\1\\", paragraph)
        spaces: list[int] | None = None
        out: list[str] = []
        copied = held = 0
        inside = False
        for token in token_re.finditer(paragraph):
            start, end = token.span()
            out.append(paragraph[copied:start])
            copied = end
            role = roles[token.group()[0]]
            if role == "slash":
                held = end - start
                if paragraph[end:end + 1] not in roles:
                    # The converter would have doubled a run before its own markup.
                    out.append("\\\\" * held)
                    held = 0
                continue
            if role == "bang":
                escape = start in before_link
            elif role == "opener":
                escape = inside = escape_all or start in openers
            elif role in ("nested", "closer"):
                escape = escape_all or inside
            elif role == "tick":
                escape = escape_ticks
            elif role in ("title", "alt_end"):
                escape = True
            else:
                escape = escape_all
                if not escape and images and paragraph.startswith("]", start - 1):
                    if spaces is None:
                        spaces = [match.start() for match in _WHITESPACE_RE.finditer(paragraph)]
                    escape = _takes_in(paragraph, end, kept, spaces)
            double = escape or escape_all or start in before_opener
            out.append("\\" * (held * (2 if double else 1) + escape) + _ROLES[role])
            held = 0
        out.append(paragraph[copied:])
        return "".join(out)

    parts = _PARAGRAPH_BREAK_RE.split(markdown)
    parts[0::2] = [restore(paragraph) for paragraph in parts[0::2]]
    return "".join(parts)


def _takes_in(text: str, start: int, kept: list[int], spaces: list[int]) -> bool:
    """Whether a link destination or title starting at *start* could hold a position of *kept*."""
    first = _NOT_SPACE_RE.search(text, start)
    if first is None:
        return False
    found = bisect_left(kept, first.start())
    if found == len(kept):
        return False
    found_space = bisect_left(spaces, first.start())
    end = spaces[found_space] if found_space < len(spaces) else len(text)
    if text[first.start()] == "<" or kept[found] < end:
        return True
    title = _NOT_SPACE_RE.search(text, end)
    return title is not None and title.group() in "\"'(" and kept[-1] > title.start()


def _pick_sentinels(html: str, count: int) -> list[str]:
    """Up to *count* private-use characters that no text or attribute of *html* holds."""
    present = set(unescape(html))
    found: list[str] = []
    for start, stop in _LESS_THAN_SENTINEL_RANGES:
        for code_point in range(start, stop):
            if chr(code_point) not in present:
                found.append(chr(code_point))
                if len(found) == count:
                    return found
    return found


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


def _skipping_warning_kinds(result: object) -> set[str]:
    warnings = result.get("warnings", []) if isinstance(result, dict) else getattr(result, "warnings", [])
    kinds = set()
    for warning in warnings:
        kind = warning.get("kind") if isinstance(warning, dict) else getattr(warning, "kind", "")
        kinds.add(str(getattr(kind, "value", kind)))
    return kinds & _CONTENT_SKIPPING_WARNINGS.keys()


def _skipped_content_warning(kind: str) -> dict[str, str]:
    return {
        "code": _CONTENT_SKIPPING_WARNINGS[kind],
        "message": "HTML rendering reached a content limit; text was preserved with reduced formatting",
        "severity": "warning",
    }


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
    becomes the space HTML renders it as; the markers stay. Text is
    classified in the document the converter parses, after deep nesting is
    flattened, so text that loses its code or pre element there is treated
    as any other text.

    Only an ``img`` element becomes an image. Text characters that could
    spell one, alone or with a link the converter writes next to them, reach
    the converter as sentinels too and come back escaped where they would.
    """
    # HTML input preprocessing reads every CR and CRLF as LF; the converter's
    # parser does not, and would carry a raw CR into the Markdown.
    if "\r" in html:
        html = html.replace("\r\n", "\n").replace("\r", "\n")
    tree = parsed_tree if parsed_tree is not None else parse_html(html)
    source = _flatten_deep_html_tree(tree, html, warnings=warnings)
    if source is not html:
        # Unwrapping can take text out of its code or pre element: classify
        # text in the document the converter will parse.
        tree = parse_html(source)
    pieces = _document_pieces(tree)
    if _unwrap_unsafe_code(tree, pieces):
        source = _serialize_tree(tree, source)
        tree = parse_html(source)
        pieces = _document_pieces(tree)
    _mark_image_text(pieces)
    attributes = [(piece, _attribute_changes(piece)) for piece in pieces if piece.kind != "text"]
    less_than = any("<" in piece.text and not piece.in_code for piece in pieces if piece.kind == "text")
    image_text = any(piece.marks for piece in pieces) or any("title" in changes for _piece, changes in attributes)
    sentinels: dict[str, str] = {}
    sentinel = None
    if less_than or image_text:
        free = _pick_sentinels(source, 1 + len(_ROLES))
        sentinel = free.pop(0) if less_than and free else None
        sentinels = dict(zip(_ROLES, free))
        if image_text and len(sentinels) < len(_ROLES):
            if warnings is not None:
                warnings.append(_skipped_content_warning("truncated_input"))
            return _text_preserving_fallback(source)
    escape_misc = less_than and sentinel is None
    changed = False
    for piece, changes in attributes:
        for name, value in changes.items():
            if name == "title":
                value = value.replace("![", "!" + sentinels["title"]).replace("`", sentinels["tick"])
            piece.node.attrs[name] = value
            changed = True
    for piece in pieces:
        neutral = _marked_text(piece, sentinels)
        if not piece.in_code and piece.kind == "text" and sentinel is not None:
            neutral = neutral.replace("<", sentinel)
        if piece.node.tag == "-text":
            if neutral != piece.node.text_content:
                piece.node.replace_with(neutral)
                changed = True
        elif piece.kind != "link" and (neutral != piece.text or _ATTRIBUTE_BREAK_RE.search(neutral)):
            piece.node.attrs["alt"] = neutral if piece.in_pre else _ATTRIBUTE_BREAK_RE.sub(" ", neutral)
            changed = True
    if changed:
        source = _serialize_tree(tree, source)
    result = convert(
        source,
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
            warnings.extend(_skipped_content_warning(kind) for kind in sorted(skipping))
        stand_ins = {char: _ROLES[role] for role, char in sentinels.items()}
        if sentinel is not None:
            stand_ins[sentinel] = "<"
        return _text_preserving_fallback(source, sentinels=stand_ins)
    # CommonMark ends a line at "\r" too; give later passes the same lines.
    markdown = _markdown_content(result).replace("\r\n", "\n").replace("\r", "\n")
    if image_text:
        markdown = _restore_image_text(markdown, sentinels, escape_all=escape_misc)
    if sentinel is not None:
        markdown = _escape_less_than(markdown, sentinel)
    return _join_wrapped_header_lines(_normalize_list_indentation(markdown))
