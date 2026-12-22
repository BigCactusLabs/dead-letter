"""Adapter around the html-to-markdown package."""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass
from html import unescape
from typing import TYPE_CHECKING

import html_to_markdown
from html_to_markdown import ConversionOptions, convert

from dead_letter.core._html_parser import parse_html
from dead_letter.core.code_fences import _CodeFenceTracker
from dead_letter.core.forwarding import OUTLOOK_HEADER_LABELS
from dead_letter.core.html_conversation import _BLOCK_TAGS, _unwrap_preserving_boundaries
from dead_letter.core.plain_fences import _BareUrl, _Reach, escape_image_text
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
_FENCE_PARENTS = frozenset({"body", "div", "p", "span", "blockquote", "ul", "ol", "li"})
# Text of an item behind which the converter does not start a new line.
_ITEM_TAGS = frozenset({"li"})
_MARKERS_RE = re.compile(r"[\s>*+.)\d-]*+\Z")
_MARKER_END_RE = re.compile(r"(?:[*+]|\d[.)])\Z")
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# What can turn code into an image, tag or link once a reader takes it for text.
_LIVE_CODE_RE = re.compile(r"\[|<[A-Za-z/!?]")
_SPELLED_TAG_RE = re.compile(r"<[A-Za-z/!?]")
_CELL_TAGS = frozenset({"td", "th"})
# The oldest supported releases of the converter do not have the name.
_CONVERTER_PANIC: type[Exception] = getattr(html_to_markdown, "PanicError", RuntimeError)
_WHITESPACE_RE = re.compile(r"\s")
_WHITESPACE_RUN_RE = re.compile(r"\s++")
_NOT_SPACE_RE = re.compile(r"\S")
_BACKTICK_RUN_RE = re.compile(r"`++")
# A fence, with the text around it left out; no text backtick is raw there.
_FENCE_RE = re.compile(r"((`{3,}+).*?(?<!`)\2(?!`))", re.DOTALL)
# What the converter writes for "~~~" from more than one text node.
_TILDE_FENCE_RE = re.compile(r"^(?:[ \t>]|(?:[-+*]|\d{1,9}[.)])(?=[ \t]))*+(?=~~~)", re.MULTILINE)
# An item of an ordered list whose text starts on a later line, and the start
# of an item that cannot begin a list below a line of text.
_EMPTY_ITEM_RE = re.compile(r"^[ \t>]*+\d{1,9}[.)][ \t]*$", re.MULTILINE)
_LATER_ITEM_RE = re.compile(r"([ \t>]*+)(?!1[.)])\d{1,9}[.)] [-+*>\d.) ]*")
# Blank lines, which end every inline construct, behind any quote markers.
_PARAGRAPH_BREAK_RE = re.compile(r"(\n(?:[ \t>]*+\n)++)")
_IMAGE_OPENER_RE = re.compile(r"!\[")
# The end of a link or image the converter wrote, or an autolink.
_LINK_END_RE = (
    r"\]\((?:<[^<>\n]*+>|(?:\\.|[^\s\\()]|\((?:\\.|[^\s\\()])*+\))*+)"
    r'(?:[ ]"(?:\\.|[^"\\])*+")?\)|<[^\s<>]++>'
)
# The line under a table's header, without which a "|" is text.
_TABLE_RULE_RE = re.compile(r"^(?=[ \t>-]*+[|:])[ \t>|:]*+-[ \t>|:-]*+$", re.MULTILINE)
_QUOTE_MARKERS_RE = re.compile(r"(?: *> ?)*+")
_TAG_START_RE = re.compile(r"[/!?]|[A-Za-z][A-Za-z0-9-]*+(?=[\s/>])")
# What reads as a block marker at the start of a line.
_BLOCK_MARKER_RE = re.compile(r"^([ \t]*+\d{0,9}+)(?=[-+#>=:.)])", re.MULTILINE)
# What reads as inline markup, or cuts a table cell, in text that was code. An
# "_" between letters or digits does not, and a "&" only where it can start a
# character reference.
_INLINE_MARKUP = r"(?P<word>(?<=[^\W_])_++(?=[^\W_]))|[][*_~|<`{}]|&(?=\#?\w*+(?:;|\Z))"
_INLINE_MARKUP_RE = re.compile(_INLINE_MARKUP.format(""))
# Elements the converter writes as delimiters around their text.
_EMPHASIS_TAGS = frozenset({"b", "strong", "i", "em"})
# A bracket that text can turn into a link of its own.
_LABEL_END_RE = re.compile(r"\][(\[:]|\\[][]")
_LABEL_LESS_RE = re.compile(r"<(?=\S|\Z)")
# What in a title needs the treatment of text where the title is the label.
_TITLE_MARKUP_RE = re.compile(r"[][`\\<]")
# The end of a label that a title could turn into a link of its own.
_TITLE_LINK_RE = re.compile(r"\](?=[(\[])")
# Elements that show up in a link label without any text.
_SHOWN_TAGS = frozenset({"a", "hr", "li"})
# What makes a reader link a bare URL, up to the character that needs a backslash.
_URL_SCHEME_RE = re.compile(r"(?:https?|ftp)(?=:)|www(?=\.)", re.IGNORECASE)
# Where a reader that links bare URLs starts one for sure.
_GFM_URL_START_RE = re.compile(r"(?<![^\W_])https?://|(?<![^\s*_~(])www\.", re.IGNORECASE)
# A backslash of an alt text that is escaped, and the character it was in front of.
_ALT_ESCAPE_RE = re.compile(r"(?<!\\)(\\++)(?=[!-/:-@[^-`{-~])")
# A bare URL takes in the backslash of an escaped delimiter and can leave the
# delimiter out, which is then live.
_ESCAPED_DELIMITER_RE = re.compile(r"\\[*_~]")
_URL_WORD_RE = re.compile(r"[^\s<]++")
# A run of characters that can delimit emphasis, unless the converter may have
# to escape it as a block marker, or one between letters or digits.
_DELIMITER_RE = re.compile(r"(?P<kept>(?<!\S)(?:~++|([*_])\2*+(?!\S))|(?<=[^\W_])_++(?=[^\W_]))|[*_~]")
# The roles a text character can have, and the character: what can spell an
# image or a code span outside code, a delimiter of emphasis, a backslash before
# any of these, a mark in front of a character that is escaped wherever it ends
# up, a backtick inside code, and a "<", also one that a bare URL runs up to.
_ROLES = {
    "bang": "!", "open": "[", "close": "]", "tick": "`", "star": "*", "under": "_", "tilde": "~", "slash": "\\",
    "inert": "", "code_tick": "`", "less": "<", "url_less": "<",
}
_DELIMITER_ROLES = {"*": "star", "_": "under", "~": "tilde"}
_TEXT_ROLES = {"!": "bang", "[": "open", "]": "close", "`": "tick", "<": "less"}
_CODE_ROLES = {"`": "code_tick", "\\": "slash"}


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

    ``text`` is the node's text, or the alt text of an image. An image in a
    heading or code is a "text" piece: the converter writes only its alt text.
    """

    node: LexborNode
    kind: str
    text: str = ""
    in_code: bool = False
    in_pre: bool = False
    # The outermost code or pre element around the piece.
    code: LexborNode | None = None
    # The link whose label the piece is in.
    link: LexborNode | None = None


def _write_title_labels(links: list[LexborNode], sentinels: dict[str, str] | None = None) -> bool:
    """Give each of *links* without a label its title as text, as the converter does.

    The converter escapes the title for its own place only. As text it gets
    what any other label does, and is literal with *sentinels*, for links in
    code that becomes text. Returns whether there are any.
    """
    written = False
    for link in links:
        title = _fold_breaks(link.attributes.get("title") or "").strip()
        if not title or sentinels is None and _TITLE_MARKUP_RE.search(title) is None:
            continue
        in_code, in_heading = _inside(link, _CODE_TEXT_TAGS), _inside(link, _HEADING_TAGS)
        inner = [node for node in link.traverse(include_text=True) if node.mem_id != link.mem_id]
        if any(
            node.tag in _SHOWN_TAGS
            or node.tag == "img" and (node.attributes.get("alt") or node.attributes.get("src") and not in_heading)
            or node.tag == "-text" and (
                (node.text_content or "").strip() or not in_code and _inside(node, _CODE_TEXT_TAGS)
            )
            for node in inner
        ):
            continue
        while link.child is not None:
            link.child.decompose()
        link.insert_child(title if sentinels is None else _inert_text(title, sentinels))
        written = True
    return written


def _document_pieces(tree: LexborHTMLParser) -> list[_Piece]:
    root = tree.root
    if root is None:
        return []
    pieces: list[_Piece] = []
    stack: list[tuple[LexborNode, bool, bool, bool, LexborNode | None, LexborNode | None]] = [
        (root, False, False, False, None, None)
    ]
    while stack:
        node, in_code, in_pre, in_heading, code, link = stack.pop()
        if node.next is not None:
            stack.append((node.next, in_code, in_pre, in_heading, code, link))
        tag = node.tag
        if tag == "-text":
            if text := node.text_content:
                if not in_pre:
                    text = _fold_block_start_breaks(text.replace("\r", " "))
                pieces.append(_Piece(node, "text", text, in_code, in_pre, code, link))
            continue
        if tag == "img":
            alt = node.attributes.get("alt") or ""
            pieces.append(_Piece(node, "text" if in_heading or in_code else "image", alt, in_code, in_pre, code, link))
        elif tag == "a":
            if not in_pre:
                pieces.append(_Piece(node, "link"))
            if node.attributes.get("href") is not None:
                link = node
        if node.child is not None:
            is_code = tag in _CODE_TEXT_TAGS
            if code is None and is_code:
                code = node
            if tag == "pre":
                # Without text it still gets a fence.
                pieces.append(_Piece(node, "text", "", True, True, code))
            stack.append((
                node.child, in_code or is_code, in_pre or tag == "pre", in_heading or tag in _HEADING_TAGS, code, link
            ))
    return pieces


def _code_with_pre(pieces: list[_Piece], *, in_cell: bool) -> dict[int, LexborNode]:
    """The code elements around a ``pre``, those that are one inside table cells or all others.

    The converter writes the others as a fence. In a cell it writes code, or a
    fence where it takes the table for page layout and makes a list of it.
    """
    roots = {piece.code.mem_id: piece.code for piece in pieces if piece.in_pre and piece.code is not None}
    return {root: node for root, node in roots.items() if (node.tag == "pre" and _inside(node, _CELL_TAGS)) == in_cell}


def _may_hold_live_code(pieces: list[_Piece]) -> bool:
    return _LIVE_CODE_RE.search("".join(piece.text for piece in pieces if piece.in_code)) is not None


def _unwrap_unsafe_fences(tree: LexborHTMLParser, pieces: list[_Piece], sentinels: dict[str, str]) -> bool:
    """Make text of each ``pre`` whose fence a Markdown reader could misread.

    The converter writes the fence in the middle of a line, or without the
    indentation of its list item, inside elements such as ``b``, and on the
    line of a list marker that the text of an item ends in. That matters only
    where code holds something that could go live. The text shows the same
    characters, and nothing in it is markup.

    A fence behind an emphasis delimiter does not end where the element does:
    a reader takes all that follows for code too. That text stays literal.
    """
    fenced = _code_with_pre(pieces, in_cell=False)
    if not fenced or not _may_hold_live_code(pieces):
        return False
    after_marker: set[int] = set()
    seen: set[int] = set()
    tail = ""
    for piece in pieces:
        if piece.code is None:
            _above, line_break, line = piece.text.rstrip()[-64:].rpartition("\n")
            if piece.kind != "text" or _MARKERS_RE.match(line) is None:
                tail = ""
            else:
                tail = line if line_break else (tail + line)[-64:]
            continue
        if piece.code.mem_id not in seen and _MARKER_END_RE.search(tail):
            after_marker.add(piece.code.mem_id)
        seen.add(piece.code.mem_id)
        tail = ""
    unsafe = {
        root: node for root, node in fenced.items()
        if not _has_plain_fence(node) or root in after_marker and _inside(node, _ITEM_TAGS)
    }
    literal = False
    links: list[LexborNode] = []
    for piece in pieces:
        root = None
        if piece.code is not None:
            root = unsafe.get(piece.code.mem_id)
            if root is None:
                continue
            literal = literal or _inside(root, _EMPHASIS_TAGS)
        elif not literal:
            continue
        if piece.kind == "link":
            if piece.node.attributes.get("href") is not None:
                links.append(piece.node)
        elif piece.node.tag == "img":
            piece.node.attrs["alt"] = _inert_text(piece.text, sentinels)
        elif piece.node.tag == "-text":
            text = _inert_text(piece.node.text_content or "", sentinels)
            if root is not None:
                _write_breaks_as_elements(tree, piece.node, text)
            else:
                piece.node.replace_with(text)
    links += (link for root in unsafe.values() for link in root.css("a[href]"))
    _write_title_labels(links, sentinels)
    for root in unsafe.values():
        for node in list(root.traverse()):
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


def _inert_text(text: str, sentinels: dict[str, str]) -> str:
    """*text* marked so that every character that could be markup comes back escaped."""
    inert = sentinels["inert"]
    text = _INLINE_MARKUP_RE.sub(lambda found: found.group() if found["word"] else inert + found.group(), text)
    return _BLOCK_MARKER_RE.sub(rf"\1{inert}", text).replace("\\", sentinels["slash"])


def _mark_labels(pieces: list[_Piece], sentinels: dict[str, str]) -> bool:
    """Mark the text of link labels that could end the link early or start another one.

    All brackets of a label are escaped when they do not pair up, when one is
    followed by what makes a link of a pair, or when the text of the document
    may define what a pair refers to. Returns whether there are any.
    """
    labels: dict[int, list[_Piece]] = {}
    for piece in pieces:
        if piece.link is not None and not piece.in_code:
            labels.setdefault(piece.link.mem_id, []).append(piece)
    defines = None
    marked = False
    for label in labels.values():
        text = "".join(piece.text for piece in label)
        patterns = [_LABEL_LESS_RE.pattern] if "<" in text else []
        if "[" in text or "]" in text:
            if defines is None:
                defines = "]:" in "".join(piece.text for piece in pieces if not piece.in_code)
            # The converter does not write the alt text of every image.
            bare = "".join(piece.text for piece in label if piece.node.tag == "-text")
            if defines or not (_pairs_up(text) and _pairs_up(bare)):
                patterns.append(r"[][]")
        if not patterns:
            continue
        live = re.compile(rf"(?<!{sentinels['inert']})(?:{'|'.join(patterns)})")
        for piece in label:
            text = live.sub(rf"{sentinels['inert']}\g<0>", piece.text)
            marked = marked or text != piece.text
            piece.text = text
    return marked


def _pairs_up(text: str) -> bool:
    """Whether the brackets of *text* pair up without making a link."""
    depth = 0
    for bracket in re.findall(r"[][]", text):
        depth += 1 if bracket == "[" else -1
        if depth < 0:
            return False
    return not depth and _LABEL_END_RE.search(text) is None


def _write_breaks_as_elements(tree: LexborHTMLParser, node: LexborNode, text: str) -> None:
    """Replace the text *node* with *text*, each line break as a ``br`` element."""
    *lines, last = text.split("\n")
    for line in lines:
        node.insert_before(line)
        node.insert_before(tree.create_node("br"))
    node.replace_with(last)


def _inside(node: LexborNode, tags: frozenset[str]) -> bool:
    parent = node.parent
    while parent is not None and parent.tag not in tags:
        parent = parent.parent
    return parent is not None


def _needs_marks(pieces: list[_Piece], fenced: dict[int, LexborNode]) -> bool:
    """Whether text of the document could spell an image or change how code is read."""
    text = "".join(piece.text for piece in pieces if not piece.in_code)
    links = any(piece.kind == "link" for piece in pieces)
    if "!" in text and ("[" in text or links):
        return True
    # Behind a label with a backtick, some readers see a bare URL, not a link.
    if "<" in text and "`" in text and links:
        return True
    if "<" in text and any(_BareUrl.starts_in(word.rpartition("<")[0]) for word in text.split()):
        return True
    return any(
        piece.kind == "image" or piece.code is not None and piece.code.mem_id not in fenced for piece in pieces
    )


def _may_open_fence(pieces: list[_Piece]) -> bool:
    """Whether text nodes can join into a run that opens a fence, which the converter does not escape."""
    texts = [piece.text for piece in pieces if piece.text and not piece.in_code]
    return any(text[-1] == following[0] in "`~" for text, following in zip(texts, texts[1:]))


def _marked_text(piece: _Piece, sentinels: dict[str, str]) -> str:
    """The text of *piece* with its marked characters replaced by their sentinels.

    A run of backslashes is marked when a marked character other than "<"
    follows it, or when it ends an alt text: the converter does not know what
    comes behind it.
    """
    if piece.in_code:
        roles = _CODE_ROLES
    else:
        roles = _TEXT_ROLES
    marked = {char: sentinels[role] for char, role in roles.items() if role in sentinels}
    if piece.in_code or "slash" not in sentinels:
        return piece.text.translate(str.maketrans(marked))
    text, end = piece.text, ""
    if piece.node.tag == "img":
        text, end = _ALT_ESCAPE_RE.sub(rf"\1{sentinels['inert']}", text), r"|\Z"
        text = re.sub(r"\\\Z", lambda _: sentinels["inert"] + "\\", text)
    delimiters = {char: sentinels[role] for char, role in _DELIMITER_ROLES.items()}
    if any(char in text for char in delimiters):
        text = _DELIMITER_RE.sub(lambda found: found.group() if found["kept"] else delimiters[found.group()], text)
    before = "".join(char for char in marked if char != "<") + "".join(delimiters.values()) + sentinels["inert"]
    text = re.sub(rf"(?<!\\)\\++(?=[{re.escape(before)}]{end})", lambda run: sentinels["slash"] * len(run.group()), text)
    return text.translate(str.maketrans(marked))


def _has_open_pair(label: str) -> bool:
    """Whether the last word of *label* opens a pair that a URL can hold, so that it goes on to the closer."""
    word = _WHITESPACE_RE.split(label)[-1]
    return word.count("(") > word.count(")") or word.count("{") > word.count("}") or "'" in word or '"' in word


def _fold_breaks(text: str) -> str:
    """*text* with each stretch of white space that holds a line break as one space."""
    return _WHITESPACE_RUN_RE.sub(
        lambda run: " " if "\n" in run.group() or "\r" in run.group() else run.group(), text
    )


def _attribute_changes(piece: _Piece) -> dict[str, str]:
    """New values for the destination and title of a link or image.

    A title or destination shows up as text when the link around it is not
    one for a Markdown reader. Neither may then spell an image or a tag or open
    a code span, a title may not spell a link either, and a line break in a
    title may not start a new paragraph.
    """
    attributes = piece.node.attributes
    changes = {}
    for name in ("href", "src"):
        value = attributes.get(name)
        if value and ("![" in value or "`" in value):
            changes[name] = value.replace("![", "!%5B").replace("`", "%60")
    title = attributes.get("title")
    if title and (
        "![" in title or "`" in title or "\n" in title or "\r" in title
        or _SPELLED_TAG_RE.search(title) or _TITLE_LINK_RE.search(title)
    ):
        changes["title"] = _fold_breaks(title)
    return changes


def _separate_last_item(text: str) -> str:
    """Put a blank line before the last line of *text* if it starts a later ordered item.

    An item that starts with an empty line can end before its text. The next
    item, and the fence it starts with, would then go on with that text.
    """
    above, line_break, line = text.rpartition("\n")
    item = _LATER_ITEM_RE.fullmatch(line)
    if item is None or not above.rpartition("\n")[2].strip(" \t>"):
        return text
    return f"{above}\n{item[1].rstrip()}{line_break}{line}"


class _MarkedText:
    """Put the marked characters of converted Markdown back, escaped where they would be markup.

    This reads what the converter wrote, because only there is it known which
    characters end up next to each other.
    """

    def __init__(self, sentinels: dict[str, str]) -> None:
        self._sentinels = sentinels
        self._roles = {sentinel: role for role, sentinel in sentinels.items()}
        tick, slash = sentinels["tick"], sentinels["slash"]
        delimiters = "".join(sentinels[role] for role in _DELIMITER_ROLES.values())
        self._bang_re = re.compile(
            rf"{sentinels['bang']}(?:(?P<link>\[)|[*_~\\{delimiters}{slash}]*+(?P<open>{sentinels['open']}))"
        )
        self._code_re = re.compile(r"`([^`]*+)`")
        self._link_end_re = re.compile(_LINK_END_RE)
        self._token_re = re.compile(
            rf"(?P<code>`[^`]*+`)|(?P<link>{_LINK_END_RE})|(?P<escape>\\[\\[])|(?P<label>\[)|{slash}++"
            rf"|{sentinels['inert']}(?P<literal>[^\\]?)|[{''.join(sentinels.values())}]"
        )
        # What the text of a bare URL is until it is known to stay one.
        in_url = {sentinels[role]: char for char, role in {**_TEXT_ROLES, **_DELIMITER_ROLES}.items() if char not in "!<"}
        self._in_url = str.maketrans(in_url)
        self._out_of_url = str.maketrans({sentinel: f"\\{char}" for sentinel, char in in_url.items()})
        self._line_start_re = re.compile(r"^(?:[ \t>]|(?:[-+*]|\d{1,9}[.)])(?=[ \t]))*+", re.MULTILINE)
        # Whether a "<" ends a URL, for text whose end can go on as a tag.
        self._tag_start_re = re.compile(rf"[/!?{sentinels['bang']}]|[A-Za-z][A-Za-z0-9-]*+(?=[\s/>]|\Z)")
        self._cell_end_re = re.compile(rf"(?<!\\)\||{slash}\\\|")
        self._tag_re = re.compile(rf"{sentinels['less']}[A-Za-z/?{sentinels['bang']}]")
        self._fence_tick_re = re.compile(rf"{tick}{{3}}")
        # In code turned into text; a backslash there comes from the converter.
        self._code_text_re = re.compile(
            rf"(?P<space>\s++)|\\.|!\Z|{_INLINE_MARKUP.format(slash + sentinels['code_tick'])}"
        )

    def repair_fences(self, markdown: str) -> str:
        """Fix the fences of code in a table that the converter wrote as a list.

        It leaves the lines of the code without the indentation of their list
        item, where a reader ends the item and the fence, and can put other
        text on the lines of the fence. Such code becomes one span per line.
        """
        parts: list[str] = []
        copied = 0
        for fence in _FENCE_RE.finditer(markdown):
            start, end = fence.span()
            parts.append(markdown[copied:start])
            copied = end
            code = fence.group().strip("`")
            _info, *lines, indentation = code.split("\n") if "\n" in code else ("", code, "")
            before = markdown[markdown.rfind("\n", 0, start) + 1:start]
            if "\n" not in code or markdown[end:end + 1] not in ("", "\n") or not self._line_start_re.fullmatch(before):
                parts.append("  \n".join(f"`{line.strip()}`" for line in lines if line.strip()))
                continue
            if not all(line.startswith(indentation) or not line.strip(" >") for line in lines):
                quote = _QUOTE_MARKERS_RE.match(indentation)[0]  # type: ignore[index]
                lines = [(indentation + line[len(quote):]).rstrip(" ") if line.strip(" >") else quote.rstrip() for line in lines]
            runs = [len(run) for run in re.findall(rf"{self._sentinels['code_tick']}++", code)]
            ticks = "`" * max(len(fence[2]), *(length + 1 for length in runs), 3)
            parts.append("\n".join([ticks, *lines, indentation + ticks]))
        parts.append(markdown[copied:])
        return "".join(parts)

    def restore(self, markdown: str) -> str:
        parts: list[str] = []
        copied = 0
        empty_item = _EMPTY_ITEM_RE.search(markdown) is not None
        for fence in _FENCE_RE.finditer(markdown):
            before = self._paragraphs(markdown[copied:fence.start()])
            if empty_item:
                before = _separate_last_item(before)
            parts += (before, self._plain(fence.group()))
            copied = fence.end()
        parts.append(self._paragraphs(markdown[copied:]))
        return "".join(parts)

    def _plain(self, text: str) -> str:
        return text.translate({ord(sentinel): _ROLES[role] for role, sentinel in self._sentinels.items()})

    def _paragraphs(self, markdown: str) -> str:
        parts = _PARAGRAPH_BREAK_RE.split(markdown)
        parts[0::2] = [self._paragraph(paragraph) for paragraph in parts[0::2]]
        return "".join(parts)

    def _paragraph(self, text: str, *, delimiters_literal: bool = False) -> str:
        """Restore one paragraph.

        A "!" right before a link gets a backslash and the link stays live.
        Text that spells an image gets one before each bracket, from the
        opener through a label behind it. A backtick gets one where a reader
        that pairs it with another could expose code or hide an image, and a
        "(" or ":" behind a "]" where a link or definition starting there
        would take in a real image or a delimiter of code.

        A backslash can move the end of a construct the text is in. What was
        not markup there does not become markup: between two backticks, in the
        text of an image, and in the destination and title behind either, the
        text is literal. A delimiter of emphasis pairs with others, so when one
        is literal all of the paragraph are.
        """
        source = text
        text = _TILDE_FENCE_RE.sub(r"\g<0>\\", text)
        if self._token_re.search(text) is None:
            return text
        codes = list(self._code_re.finditer(text))
        images = _IMAGE_OPENER_RE.search(text) is not None
        before_link: set[int] = set()
        openers: set[int] = set()
        for bang in self._bang_re.finditer(text):
            if bang["link"]:
                before_link.add(bang.start())
            else:
                openers.add(bang.start("open"))
        guarded = bool(images or before_link or openers) or any(_LIVE_CODE_RE.search(code[1]) for code in codes)
        guarded = guarded or self._tag_re.search(text) is not None or self._sentinels["inert"] in text
        tick = self._sentinels["tick"]
        if not guarded and tick in text:
            # A backslash in a title does not keep its backtick from closing
            # code, and the backticks of code that comes back as text are gone.
            guarded = any(tick in link[0] for link in self._link_end_re.finditer(text)) or bool(codes) and (
                _BareUrl.starts_in(text) or bool(self._broken_codes(text, codes, guarded=False))
                # The converter joins neighbouring code, also around a backtick.
                or self._sentinels["code_tick"] in text and (f"{tick}`" in text or f"`{tick}" in text)
            )
        # Positions a link destination or title may not take in.
        kept = sorted(
            [match.start() for match in _IMAGE_OPENER_RE.finditer(text)]
            + [index for code in codes for index in (code.start(), code.end() - 1)]
        ) if guarded else []
        broken = self._broken_codes(text, codes, guarded=guarded)
        line_starts = {match.end() for match in self._line_start_re.finditer(text)}
        spaces = [match.start() for match in _WHITESPACE_RE.finditer(text)]
        # Text that escapes take out of a construct in which it was not markup:
        # between backticks, in the alt text or label, and in the destination or
        # title behind it. It stays literal.
        code_tick = self._sentinels["code_tick"]
        first_tick = min((at for mark in (tick, code_tick) if (at := text.find(mark)) >= 0), default=-1) if guarded else -1
        last_tick = max(text.rfind(mark) for mark in ("`", tick, code_tick, "%60"))
        literal_to = 0
        reach = _Reach(text)
        url = _BareUrl()
        out: list[str] = []
        copied = depth = 0
        label = -1
        # A link the converter wrote ends a URL, unless its "[" is part of the
        # URL, a text "]" closes it early, or a URL in its label goes on past
        # it. Readers do not all agree on where a link ends or that a "<" ends
        # a URL, so what a "<" needs depends on all the text since the last
        # white space.
        labels: list[list[int]] = []
        # In the alt text of an image, where every bracket gets a backslash.
        # The converter also writes alt text without its image, as in a link
        # around a block; it is text like any other there.
        in_alt = False
        # The part of the output that the bare URL starts in, and whether text
        # that is literal now spells one, which did not go on past its end before.
        opened = 0
        spelled = False
        whole = _BareUrl(through_tags=True)
        for token in self._token_re.finditer(text):
            start, end = token.span()
            out.append(text[copied:start])
            if not url.open:
                opened, spelled = len(out) - 1, False
            literal_end = start if depth or 0 <= first_tick < copied < last_tick else max(copied, literal_to)
            spelled = spelled or _BareUrl.starts_in(text[copied:min(literal_end, start)])
            spelled = spelled and _GFM_URL_START_RE.search(text, literal_end, start) is None
            url.read(out[-1])
            whole.read(out[-1])
            copied = end
            if token["code"]:
                content = token["code"][1:-1]
                if start in broken or url.open:
                    shown = self._as_text(content, whole, line_start=start in line_starts)
                    word = _URL_WORD_RE.match(shown)
                    if url.open and word and _ESCAPED_DELIMITER_RE.search(word.group()):
                        self._unlink(out, opened, len(out))
                        url.end()
                    out.append(shown)
                    if not url.open:
                        opened = len(out) - 1
                    spelled = True
                    url.read(out[-1])
                else:
                    out.append(self._as_code(content))
                    url.end()
                    whole.read(out[-1])
                    # Some readers do not find the end of a label behind this.
                    if labels and self._sentinels["code_tick"] in content:
                        labels[-1][1] = True
                continue
            if token["link"]:
                shown = self._title(token["link"])
                out.append(shown)
                whole.read(token["link"])
                in_alt = False
                opener = labels.pop() if token["link"][0] == "]" and labels else None
                if opener and (any(opener[:2]) or url.open and _has_open_pair(text[opener[2]:start])):
                    # Some readers take a "<" between parentheses into the URL.
                    url.read(token["link"].replace("<", ""))
                    opened, spelled = len(out) - 1, shown != token["link"]
                else:
                    url.end()
                continue
            if token["escape"]:
                out.append(token["escape"])
                url.read(out[-1])
                whole.read(out[-1])
                continue
            if token["label"]:
                if url.open and spelled:
                    self._unlink(out, opened, len(out))
                    url.end()
                in_alt = text[start - 1:start] == "!"
                labels.append([0, url.open, end])
                out.append("[")
                continue
            role = self._roles[token.group()[0]]
            literal = start < literal_to or depth > 0 or 0 <= first_tick < start < last_tick
            behind = text[end:end + 1]
            if role == "inert":
                # Nothing is left to do where the converter put its own backslash.
                char = self._plain(token["literal"])
                if char in _DELIMITER_ROLES and url.open:
                    self._unlink(out, opened, len(out))
                    url.end()
                if char:
                    out.append(self._escaped(char, whole))
                    spelled = spelled or char in "]<"
                if char == "\\":
                    literal_to = max(literal_to, end + 1)
                if char == "]" and behind == "(":
                    literal_to = max(literal_to, reach.end(end + 1))
            elif role == "slash":
                out.append("\\\\" * (end - start))
            elif role == "bang":
                out.append("\\!" if start in before_link else "!")
            elif role in _DELIMITER_ROLES.values():
                if literal and not delimiters_literal:
                    # The other one of its pair could now find another partner.
                    return self._paragraph(source, delimiters_literal=True)
                literal = delimiters_literal
                if literal and url.open:
                    self._unlink(out, opened, len(out))
                    url.end()
                out.append(f"\\{_ROLES[role]}" if literal else token.group() if url.open else _ROLES[role])
            elif role in ("open", "close") and in_alt:
                out.append("\\" + _ROLES[role])
            elif role == "open":
                if start in openers or depth or start == label:
                    out.append("\\[")
                    depth += 1
                elif literal:
                    out.append("\\[")
                else:
                    if url.open and spelled:
                        self._unlink(out, opened, len(out))
                        url.end()
                    out.append(token.group() if url.open else "[")
                    if labels:
                        labels[-1][0] += 1
            elif role == "close":
                closes = depth == 1
                # This ends a URL where the "(" or "[" does not get a backslash.
                spelled = spelled or behind in ("(", self._sentinels["open"])
                if literal:
                    out.append("\\]")
                    depth -= depth > 0
                    if closes:
                        label = end
                else:
                    out.append(token.group() if url.open else "]")
                    if labels:
                        if labels[-1][0]:
                            labels[-1][0] -= 1
                        else:
                            labels[-1][1] = True
                    if kept and behind in ("(", ":") and _takes_in(text, end + 1, kept, spaces):
                        out.append("\\")
                        closes = True
                if closes and behind in ("(", ":"):
                    literal_to = max(literal_to, reach.end(end + 1))
            elif role == "tick":
                fence = start in line_starts and self._fence_tick_re.match(text, start) is not None
                out.append("\\`" if guarded or fence else token.group() if url.open else "`")
            elif literal and behind.strip():
                # A single backslash of the text is still as written here.
                run = len(out[-1]) - len(out[-1].rstrip("\\"))
                out.append("\\" * (run % 2) + self._escaped("<", whole))
                spelled = True
            else:
                out.append(self._sentinels["url_less"] if whole.open else token.group())
                spelled = True
                if self._tag_start_re.match(text, end) is None:
                    url.end()
        out.append(text[copied:])
        return "".join(out).translate(self._in_url)

    def _unlink(self, out: list[str], start: int, stop: int) -> None:
        """Keep a reader from linking the bare URLs in the last word of the parts *start* to *stop* of *out*.

        Next to an escape, such a URL can take in the "[" of a link or image
        that follows without a space, which was live without the escape. The
        text of the word becomes literal, as it was in the URL.
        """
        for index in range(stop - 1, start - 1, -1):
            part = out[index]
            word = len(part) - len(_WHITESPACE_RE.split(part)[-1])
            out[index] = part[:word] + _URL_SCHEME_RE.sub(r"\g<0>\\", part[word:]).translate(self._out_of_url)
            if word:
                break

    def _broken_codes(self, text: str, codes: list[re.Match[str]], *, guarded: bool) -> set[int]:
        """Starts of the code spans whose delimiters a reader would not pair as written.

        The converter writes neighbouring code without a gap, so when one holds
        a backtick their delimiters can join into a run that closes nothing. A
        "|" that the converter left alone, or whose escape follows a backslash
        of the sender, ends a table cell even inside code.
        """
        broken: set[int] = set()
        tick = self._sentinels["code_tick"]
        for code, following in zip(codes, codes[1:]):
            if code.end() == following.start() and (tick in code[1] or tick in following[1]):
                broken |= {code.start(), following.start()}
        if guarded and _TABLE_RULE_RE.search(text):
            broken |= {code.start() for code in codes if self._cell_end_re.search(code[1])}
        return broken

    def _as_code(self, content: str) -> str:
        """Code whose backticks were hidden from the converter, with the delimiters it needs."""
        inner = self._plain(content)
        if self._sentinels["code_tick"] not in content:
            return f"`{inner}`"
        runs = {len(run) for run in _BACKTICK_RUN_RE.findall(inner)}
        ticks = "`" * next(length for length in range(1, len(runs) + 2) if length not in runs)
        if "`" in (inner[0], inner[-1]) or inner[0] == inner[-1] == " ":
            inner = f" {inner} "
        return f"{ticks}{inner}{ticks}"

    def _as_text(self, content: str, url: _BareUrl, *, line_start: bool) -> str:
        """Code as text that shows the same characters, none of which is markup.

        *url* is the text before it, and reads the result.
        """
        out: list[str] = []
        copied = 0
        content = content.lstrip() if line_start else content
        for found in self._code_text_re.finditer(content):
            out.append(content[copied:found.start()])
            url.read(out[-1])
            copied = found.end()
            if found["space"]:
                out.append(" ")
            elif found["word"] or found.group()[0] == "\\":
                out.append(found.group())
            else:
                out.append(self._escaped(self._plain(found.group()), url))
            url.read(out[-1])
        out.append(content[copied:])
        url.read(out[-1])

        def unlinked(word: re.Match[str]) -> str:
            escaped = _ESCAPED_DELIMITER_RE.search(word.group())
            return _URL_SCHEME_RE.sub(r"\g<0>\\", word.group()) if escaped else word.group()

        text = _URL_WORD_RE.sub(unlinked, "".join(out))
        return _BLOCK_MARKER_RE.sub(r"\1\\", text, count=1) if line_start else text

    def _escaped(self, char: str, url: _BareUrl) -> str:
        """*char* as text, whatever comes behind it. A URL would take in the backslash before a "<"."""
        return "&lt;" if char == "<" and url.open else f"\\{char}"

    def _title(self, link_end: str) -> str:
        """The end of a link, with the marked characters of its title escaped."""

        def literal(found: re.Match[str]) -> str:
            char = _ROLES[self._roles[found.group()]]
            return "&lt;" if char == "<" else f"\\{char}"

        return re.sub(f"[{''.join(self._sentinels.values())}]", literal, link_end)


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


def _escape_less_than(text: str, marker: str, url_marker: str | None = None) -> str:
    """Write each *marker* in *text* as an escaped, literal "<".

    A run of backslashes just before it keeps its own meaning: an odd run gets
    one more backslash so that the run cannot consume the escape. A "<" that
    no tag, comment, declaration or autolink can start with (one followed by
    a space, another "<" or the end of a line) stays as it is, and, as in
    plain text, so does an attribute-free email autolink (``<a@example.com>``).

    *url_marker* stands for a "<" that a bare URL runs up to; without one, the
    URL is looked for in *text*, which then holds no links. The URL would take
    in a backslash and leave the "<" live, so where a tag could start it is
    written as ``&lt;``.
    """
    if marker not in text and (not url_marker or url_marker not in text):
        return text
    parts = re.split(f"([{re.escape(marker + (url_marker or ''))}])", text)
    out = [parts[0]]
    url = _BareUrl(through_tags=True)
    for found, before, piece in zip(parts[1::2], parts[0::2], parts[2::2]):
        if url_marker is None:
            url.read(before)
        after_url = (url.open or found == url_marker) and _TAG_START_RE.match(piece) is not None
        if piece[:1] not in _MARKUP_AFTER_LESS_THAN or _SAFE_AUTOLINK_RE.match(
            "<" + piece[:_MAX_AUTOLINK_LENGTH]
        ):
            out.append("<")
            out.append(piece)
            continue
        previous = out[-1]
        run = len(previous) - len(previous.rstrip("\\"))
        out.append("\\" * (run % 2))
        out.append("&lt;" if after_url else "\\<")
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
    sentinel and comes back as an escaped "\\<", or as "&lt;" where a bare URL
    would take in the backslash; when no sentinel is free, the converter
    escapes all text punctuation instead. The converter also
    keeps a text newline as a Markdown line break without escaping what
    follows, so a newline (or carriage return) outside ``pre`` that would
    start a line with a code fence, possibly behind quote or list markers,
    becomes the space HTML renders it as; the markers stay. Text is
    classified in the document the converter parses, after deep nesting is
    flattened, so text that loses its code or pre element there is treated
    as any other text.

    Only an ``img`` element becomes an image. Text characters that could
    spell one, alone or with a link the converter writes next to them, reach
    the converter as sentinels too. What they need depends on the characters
    next to them in the Markdown, so they are read there and come back escaped
    where they would be markup. Code whose delimiters a reader would not pair,
    and the text of a ``pre`` that cannot be a fence, comes back as text with
    every character escaped that could be markup. A link stays one link with
    the same label: the brackets of a label are escaped where they could end it
    early or start another link.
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
    changed = _write_title_labels([link for link in tree.css("a[href][title]") if not _inside(link, _CODE_TEXT_TAGS)])
    pieces = _document_pieces(tree)
    free = _pick_sentinels(source, len(_ROLES))
    roles = dict(zip(_ROLES, free)) if len(free) == len(_ROLES) else {}
    literal = bool(roles) and _unwrap_unsafe_fences(tree, pieces, roles)
    if literal:
        source = _serialize_tree(tree, source)
        tree = parse_html(source)
        pieces = _document_pieces(tree)
    if roles and _mark_labels(pieces, roles):
        literal = True
    fenced = _code_with_pre(pieces, in_cell=False)
    attributes = [(piece, _attribute_changes(piece)) for piece in pieces if piece.kind != "text"]
    less_than = any("<" in piece.text and not piece.in_code for piece in pieces if piece.kind == "text")
    marked = (
        literal
        or _needs_marks(pieces, fenced)
        or any("title" in changes for _piece, changes in attributes)
        or bool(fenced) and (_may_open_fence(pieces) or tree.css_first("ol") is not None)
    )
    sentinels: dict[str, str] = {}
    if marked:
        if not roles:
            if warnings is not None:
                warnings.append(_skipped_content_warning("truncated_input"))
            return _text_preserving_fallback(source)
        sentinels = roles
    elif less_than and free:
        sentinels = {"less": free[0]}
    escape_misc = less_than and not sentinels
    for piece, changes in attributes:
        for name, value in changes.items():
            if name == "title":
                value = value.replace("![", f"!{sentinels['inert']}[").replace("`", sentinels["tick"])
                value = _TITLE_LINK_RE.sub(sentinels["inert"] + "]", value)
                if _SPELLED_TAG_RE.search(value):
                    value = value.replace("<", sentinels["less"])
            piece.node.attrs[name] = value
            changed = True
    for piece in pieces:
        if piece.kind == "link" or piece.node.tag == "pre" or piece.code is not None and piece.code.mem_id in fenced:
            continue
        neutral = _marked_text(piece, sentinels)
        if piece.node.tag == "-text":
            if neutral != piece.node.text_content:
                piece.node.replace_with(neutral)
                changed = True
        else:
            neutral = neutral if piece.in_pre else _fold_breaks(neutral)
            if neutral != piece.text:
                piece.node.attrs["alt"] = neutral
                changed = True
    if changed:
        source = _serialize_tree(tree, source)
    try:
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
    except _CONVERTER_PANIC:
        # The converter can fail on a "sup" or "sub" in a list item that starts
        # with ">" and ends in a character of more than one byte, as sentinels are.
        if not sentinels:
            raise
        result, skipping = None, {"truncated_input"}
    else:
        skipping = _skipping_warning_kinds(result)
    if skipping:
        if warnings is not None:
            warnings.extend(_skipped_content_warning(kind) for kind in sorted(skipping))
        return _text_preserving_fallback(source, sentinels={char: _ROLES[role] for role, char in sentinels.items()})
    # CommonMark ends a line at "\r" too; give later passes the same lines.
    markdown = _markdown_content(result).replace("\r\n", "\n").replace("\r", "\n")
    if marked:
        restorer = _MarkedText(sentinels)
        if _code_with_pre(pieces, in_cell=True) and _may_hold_live_code(pieces):
            markdown = restorer.repair_fences(markdown)
        markdown = restorer.restore(markdown)
    if sentinels:
        markdown = _escape_less_than(markdown, sentinels["less"], sentinels.get("url_less", ""))
    return _join_wrapped_header_lines(_normalize_list_indentation(markdown))
