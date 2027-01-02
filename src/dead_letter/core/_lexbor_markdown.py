"""Prototype Lexbor DOM to CommonMark serializer (opt-in, not the default backend).

Two linear passes, neither of which recurses:

1. ``_collect`` walks the DOM once and writes a flat list of events. Inline
   formatting is an attribute of each piece of text, not a pair of events, so a
   block inside ``b``, ``em`` or ``a`` can never end up between the delimiters
   of its parent.
2. ``_Writer`` turns the events into lines. Every block is written as whole
   lines behind the prefix of its block quotes and list items, so a code fence
   always stands on lines of its own.

Text is escaped when it is written, after neighbouring pieces were joined: what
spells markup is looked for in the text a reader gets, not in the text nodes it
came from. No raw HTML is ever written. A "<" of the text stays unescaped only
where no tag or autolink can start, or where it starts an address in angle
brackets (``<a@b.example>``), which the thread parsers rely on.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from functools import partial
from typing import TYPE_CHECKING, Any
from unicodedata import combining

from dead_letter.core._html_parser import (
    _HTML_ENCODINGS,
    _MATH_INTEGRATION_EXCEPTIONS,
    _MATH_TEXT_INTEGRATION_POINTS,
    _SVG_INTEGRATION_POINTS,
    drop_foreign_raw_text,
    parse_html,
)
from dead_letter.core.html_conversation import _BLOCK_TAGS
from dead_letter.core.html_to_markdown_adapter import (
    _MAX_BLOCKQUOTE_DEPTH,
    _MAX_HTML_ELEMENT_DEPTH,
    _has_open_pair,
    _skipped_content_warning,
)
from dead_letter.core.plain_fences import _URL_SCHEME_RE as _URL_HEAD_RE
from dead_letter.core.render import _LABEL, _SAFE_AUTOLINK_RE

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser, LexborNode

# Limits behind which only the text is kept. Quote and list prefixes repeat on
# every line, so the output can be much larger than the input.
_MAX_NODE_VISITS = 2_000_000  # Has to fit in _NUMBER_BITS.
_MAX_OUTPUT_GROWTH = 32
_MIN_OUTPUT_LIMIT = 4 * 1024 * 1024

# --- Events -------------------------------------------------------------------

# An event is a tuple that starts with one of these. All from _BREAK on end the
# current paragraph.
(
    _TEXT, _BR, _IMG, _LINK_END, _BREAK, _HEADING_OPEN, _HEADING_CLOSE, _QUOTE_OPEN, _QUOTE_CLOSE, _LIST_OPEN,
    _LIST_CLOSE, _ITEM_OPEN, _ITEM_CLOSE, _PRE_OPEN, _PRE_CLOSE, _HR, _TABLE_OPEN, _TABLE_CLOSE, _ROW_OPEN, _ROW_CLOSE,
    _CELL_OPEN, _CELL_CLOSE,
) = range(22)

# --- Element kinds ------------------------------------------------------------

(
    _K_INLINE, _K_BLOCK, _K_BOLD, _K_ITALIC, _K_CODE, _K_LINK, _K_BR, _K_IMG, _K_SKIP, _K_HEADING, _K_QUOTE, _K_LIST,
    _K_ITEM, _K_PRE, _K_HR, _K_TABLE, _K_ROW, _K_CELL,
) = range(18)

_KINDS: dict[str, int] = {
    **dict.fromkeys(_BLOCK_TAGS, _K_BLOCK),
    **dict.fromkeys(("div", "p", "caption", "option", "listing", "center", "textarea"), _K_BLOCK),
    **dict.fromkeys(("b", "strong"), _K_BOLD),
    **dict.fromkeys(("i", "em"), _K_ITALIC),
    **dict.fromkeys(("code", "kbd", "samp", "tt"), _K_CODE),
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6"), _K_HEADING),
    **dict.fromkeys(("ul", "ol"), _K_LIST),
    **dict.fromkeys(("td", "th"), _K_CELL),
    **dict.fromkeys(("thead", "tbody", "tfoot", "colgroup"), _K_INLINE),
    # Never shown by a mail client; the sanitizer drops them with their text.
    **dict.fromkeys(
        ("head", "script", "style", "template", "iframe", "noembed", "noframes", "object", "!doctype"), _K_SKIP
    ),
    "a": _K_LINK,
    "br": _K_BR,
    "img": _K_IMG,
    "blockquote": _K_QUOTE,
    "li": _K_ITEM,
    "pre": _K_PRE,
    "hr": _K_HR,
    "table": _K_TABLE,
    "tr": _K_ROW,
}
_BLOCK_KINDS = frozenset({
    _K_BLOCK, _K_HEADING, _K_QUOTE, _K_LIST, _K_ITEM, _K_PRE, _K_HR, _K_TABLE, _K_ROW, _K_CELL,
})
# What a pipe table cannot hold: a table with one of these is page layout.
_LAYOUT_KINDS = frozenset({_K_HEADING, _K_QUOTE, _K_LIST, _K_ITEM, _K_PRE, _K_HR, _K_TABLE})
# Only text and its line structure, for the fallback and below the depth limit.
_FLAT = {
    kind: _K_BLOCK if kind in _BLOCK_KINDS else kind if kind in (_K_BR, _K_IMG, _K_SKIP) else _K_INLINE
    for kind in range(18)
}
_PLAIN_KINDS = {tag: _FLAT[kind] for tag, kind in _KINDS.items()}

# --- Styles of a piece of text ------------------------------------------------

# The low bits of a style. Above them stand the numbers of the bold and of the
# italic element the text is in, which tell "**From:** **A**" from "**From: A**".
_BOLD, _ITALIC, _CODE, _PRE = 1, 2, 4, 8
_FLAGS = 15
_NUMBER_BITS = 24
_NUMBER_SHIFTS = {_BOLD: 4, _ITALIC: 4 + _NUMBER_BITS}
_NUMBER_MASKS = {bit: ((1 << _NUMBER_BITS) - 1) << shift for bit, shift in _NUMBER_SHIFTS.items()}
_DELIMITERS = {_BOLD: "**", _ITALIC: "*"}

# --- Text ---------------------------------------------------------------------

# Everything a reader, a browser or str.splitlines() could take for a space or
# the end of a line becomes one space.
_SPACES_RE = re.compile("[ \t\n\r\f\v\x1c-\x1f\x85\xa0\u2028\u2029]+")
_CODE_SPACE_RE = re.compile("\r\n|[\t\n\r\f\v\x1c-\x1f\x85\xa0\u2028\u2029]")
_ENTITY_AHEAD = r"(?=(?:\#[0-9]{1,7}|\#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});)"
_ENTITY_RE = re.compile(rf"&{_ENTITY_AHEAD}")
# An address in angle brackets, and every character that can be inline markup.
_MAIL = rf"<[A-Za-z0-9._+-]+@{_LABEL}(?:\.{_LABEL})*>"
_SPECIAL = rf"_+|\*|&{_ENTITY_AHEAD}|[\\`\[\]~<"
# By whether the text is in a table cell, and whether it is the label of a link
# or image, where an address may not become a link of its own.
_SPECIAL_RES = {
    (cell, label): re.compile(("" if label else f"{_MAIL}|") + _SPECIAL + ("|]" if cell else "]"))
    for cell in (False, True) for label in (False, True)
}
# A URL that some readers link without markup. It goes on to the next space or
# "<", so it would take in an escape or a delimiter behind it.
_BARE_URL_WORD_RE = re.compile(r"(?:(?:https?|ftp)://|www\.)\S*", re.IGNORECASE)
_URL_MARKUP_RE = re.compile(rf"[\\`\[\]<*|]|~~|&{_ENTITY_AHEAD}")
# What reads as the start of a block, or as the line below a heading or the
# header of a table, at the start of a line.
_LINE_START_RE = re.compile(
    r"(?P<number>[0-9]{1,9})[.)](?=[ \t]|\Z)"
    r"|(?:\#{1,6}|[-+*])(?=[ \t]|\Z)"
    r"|[>|]"
    r"|=+[ \t]*\Z"
    r"|-+[ \t]*\Z"
    r"|([-*_])(?:[ \t]*\2){2,}[ \t]*\Z"
    r"|:?-[-:| \t]*\Z"
    r"|`{3}[^`]*\Z"
    r"|~{3}"
)
_LINE_START_CHARS = frozenset("0123456789#-+*>|=_:`~")
_CLOSING_HASHES_RE = re.compile(r"(?:\A|(?<=[ \t]))(?=#+\Z)")
_TICKS_RE = re.compile("`+")

# --- Destinations -------------------------------------------------------------

_ALLOWED_SCHEMES = frozenset({"http", "https", "mailto", "cid"})
# Browsers drop these from a URL before they look at its scheme.
_URL_EDGE = "".join(map(chr, range(0x21)))
_URL_DROPPED_RE = re.compile(r"[\t\n\r]")
_DEST_SCHEME_RE = re.compile(r"([^/?#:]*):")
_URL_UNSAFE_RE = re.compile(
    "[\x00-\x20\x7f-\xa0<>()\\[\\]\\\\`|\"\u1680\u2000-\u200f\u2028-\u202f\u205f-\u206f\u3000\ufeff\ud800-\udfff]"
)
_NOT_ASCII_RE = re.compile(r"[^\x00-\x7f]")
_WEB_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_TITLE_SPECIAL_RE = re.compile(rf'&{_ENTITY_AHEAD}|["\\<`\[\]|]')
_TITLE_ESCAPES = {"<": "&lt;", "`": "&#96;", "|": "&#124;"}


class _LimitError(Exception):
    """The document is larger than what is rendered with its formatting."""


class _Link:
    __slots__ = ("dest", "href", "shown", "title")

    def __init__(self, href: str, dest: str, title: str) -> None:
        self.href = href
        self.dest = dest
        self.title = title
        # Whether anything was written inside it.
        self.shown = False


class _Table:
    """A table and, once the walk has left it, whether it holds data or is page layout."""

    __slots__ = ("cells", "inside", "layout", "width")

    def __init__(self) -> None:
        self.layout = False
        # How many of its rows and cells the walk is in: 1 in a row, 2 in a cell.
        self.inside = 0
        self.cells = 0
        self.width = 0


def _destination(url: str | None) -> str | None:
    """*url* as a link destination that needs no quoting, or None if it may not be one.

    The sanitizer applies the same schemes. This does not rely on it: a scheme
    spelled with characters a browser drops, or with a character reference
    that Markdown would decode, is not one of the allowed schemes either.
    """
    if not url:
        return None
    url = _URL_DROPPED_RE.sub("", url).strip(_URL_EDGE)
    if not url:
        return None
    scheme = _DEST_SCHEME_RE.match(url)
    if scheme is not None and scheme[1].lower() not in _ALLOWED_SCHEMES:
        return None
    url = _URL_UNSAFE_RE.sub(_percent_encoded, url)
    if not url.isascii():
        # Later normalization could compose these with the character before.
        url = _NOT_ASCII_RE.sub(lambda found: _percent_encoded(found) if combining(found[0]) else found[0], url)
    return _ENTITY_RE.sub("&amp;", url)


def _percent_encoded(found: re.Match[str]) -> str:
    return "".join(f"%{byte:02X}" for byte in found[0].encode("utf-8", "replace"))


def _span(value: str | None, limit: int) -> int:
    """A ``colspan`` or ``rowspan``, at most *limit*."""
    if value is None or not value.isascii() or not value.isdigit():
        return 1
    return max(1, min(int(value[:4]), limit))


# --- Pass 1: the document as events -------------------------------------------


def _namespaces(node: LexborNode, tag: str, context: str) -> tuple[bool, str]:
    """Whether *node* is an SVG or MathML element, and the context of its children.

    *context* is that of the node itself, "" in HTML. The contexts are those of
    :func:`drop_foreign_raw_text`.
    """
    tag = tag.lower()
    if context == "math-text":
        # HTML, but for two elements of MathML.
        context = "math" if tag in _MATH_INTEGRATION_EXCEPTIONS else ""
    elif context == "math-annotation-xml":
        context = "svg" if tag == "svg" else "math"
    if not context:
        if tag not in ("svg", "math"):
            return False, ""
        context = tag
    if context == "svg":
        return True, "" if tag in _SVG_INTEGRATION_POINTS else "svg"
    if tag in _MATH_TEXT_INTEGRATION_POINTS:
        return True, "math-text"
    if tag == "annotation-xml":
        encoding = (node.attributes.get("encoding") or "").lower()
        return True, "" if encoding in _HTML_ENCODINGS else "math-annotation-xml"
    return True, "math"


def _collect(root: LexborNode, *, plain: bool) -> tuple[list[tuple[Any, ...]], bool]:
    """The events of the document, and whether elements were flattened.

    With *plain* there is only text, in paragraphs and lines.
    """
    kinds = _PLAIN_KINDS if plain else _KINDS
    events: list[tuple[Any, ...]] = [(_BREAK,)]
    add = events.append
    flattened = False
    visits = 0
    tables: list[_Table] = []
    # Nodes to visit, as (node, style, link, element depth, quote depth,
    # namespace context), and events that end an element, which start with an int.
    stack: list[tuple[Any, ...]] = [(root, 0, None, 0, 0, "")]
    while stack:
        entry = stack.pop()
        if isinstance(entry[0], int):
            if entry[0] == _TABLE_CLOSE:
                tables.pop()
            elif tables and entry[0] in (_ROW_CLOSE, _CELL_CLOSE):
                tables[-1].inside -= 1
            add(entry)
            continue
        node, style, link, depth, quotes, context = entry
        while node is not None:
            visits += 1
            if visits > _MAX_NODE_VISITS and not plain:
                raise _LimitError
            tag = node.tag
            following = node.next
            if tag == "-text":
                text = node.text_content
                # White space between blocks is most of the text nodes of a mail.
                if text and (style & _PRE or events[-1][0] < _BREAK or not text.isspace()):
                    add((_TEXT, text, style, link))
                node = following
                continue
            # Comments, processing instructions and the like have no tag name.
            if tag is None or tag[0] == "-":
                node = following
                continue
            kind = kinds.get(tag, _K_INLINE)
            inner_context = context
            if context or tag in ("svg", "math"):
                foreign, inner_context = _namespaces(node, tag, context)
                if foreign:
                    # A "tr" or "a" of SVG is not the one of HTML: only its text counts.
                    kind = _FLAT[kind]
            if kind == _K_SKIP:
                node = following
                continue
            level = depth + 1
            if level >= _MAX_HTML_ELEMENT_DEPTH or kind == _K_QUOTE and quotes >= _MAX_BLOCKQUOTE_DEPTH:
                flattened = True
                level = depth
                kind = _FLAT[kind]
                if tables:
                    tables[-1].layout = True
            child = node.child
            closing: tuple[Any, ...] | None = None
            inner_style, inner_link, inner_quotes = style, link, quotes

            if kind == _K_INLINE:
                pass
            elif kind == _K_BR:
                add((_TEXT, "\n", style, link) if style & _PRE else (_BR, link))
            elif kind == _K_IMG:
                attributes = node.attributes
                alt = attributes.get("alt") or ""
                dest = None if plain or style & (_CODE | _PRE) else _destination(attributes.get("src"))
                if dest is not None:
                    add((_IMG, alt, dest, attributes.get("title") or "", style, link))
                elif alt:
                    add((_TEXT, alt, style, link))
            elif style & _PRE:
                # Only text and its lines are left inside a code block.
                if kind in _BLOCK_KINDS:
                    add((_BREAK,))
                    closing = (_BREAK,)
            elif kind == _K_BLOCK:
                if events[-1][0] != _BREAK:
                    add((_BREAK,))
                closing = (_BREAK,)
            elif kind == _K_BOLD:
                if not style & (_CODE | _BOLD):
                    inner_style = style | _BOLD | visits << _NUMBER_SHIFTS[_BOLD]
            elif kind == _K_ITALIC:
                if not style & (_CODE | _ITALIC):
                    inner_style = style | _ITALIC | visits << _NUMBER_SHIFTS[_ITALIC]
            elif kind == _K_CODE:
                inner_style = style | _CODE
            elif kind == _K_LINK:
                if link is None:
                    attributes = node.attributes
                    href = attributes.get("href")
                    dest = _destination(href)
                    if href is not None and dest is not None:
                        inner_link = _Link(href.strip(), dest, _collapsed(attributes.get("title") or ""))
                        closing = (_LINK_END, inner_link, style)
            else:
                if tables and kind in _LAYOUT_KINDS:
                    tables[-1].layout = True
                if kind == _K_CELL:
                    attributes = node.attributes
                    add((_CELL_OPEN, _span(attributes.get("colspan"), 32), _span(attributes.get("rowspan"), 1000)))
                    closing = (_CELL_CLOSE,)
                    if tables:
                        table = tables[-1]
                        table.cells += 1
                        table.width = max(table.width, table.cells)
                        if table.inside != 1:
                            table.layout = True
                        if child is not None:
                            table.inside += 1
                elif kind == _K_ROW:
                    add((_ROW_OPEN,))
                    closing = (_ROW_CLOSE,)
                    if tables:
                        table = tables[-1]
                        table.cells = 0
                        if table.inside:
                            table.layout = True
                        if child is not None:
                            table.inside += 1
                elif kind == _K_TABLE:
                    table = _Table()
                    add((_TABLE_OPEN, table))
                    if child is not None:
                        tables.append(table)
                        closing = (_TABLE_CLOSE, table)
                    else:
                        add((_TABLE_CLOSE, table))
                elif kind == _K_HEADING:
                    add((_HEADING_OPEN, int(tag[1])))
                    closing = (_HEADING_CLOSE,)
                elif kind == _K_QUOTE:
                    add((_QUOTE_OPEN,))
                    closing = (_QUOTE_CLOSE,)
                    inner_quotes = quotes + 1
                elif kind == _K_LIST:
                    add((_LIST_OPEN, tag == "ol"))
                    closing = (_LIST_CLOSE,)
                elif kind == _K_ITEM:
                    add((_ITEM_OPEN,))
                    closing = (_ITEM_CLOSE,)
                elif kind == _K_PRE:
                    add((_PRE_OPEN,))
                    closing = (_PRE_CLOSE,)
                    inner_style, inner_link = _PRE, None
                else:
                    add((_HR,))

            if child is None:
                if closing is not None:
                    add(closing)
                node = following
                continue
            if following is not None:
                stack.append((following, style, link, depth, quotes, context))
            if closing is not None:
                stack.append(closing)
            node, style, link, depth, quotes, context = (
                child, inner_style, inner_link, level, inner_quotes, inner_context
            )
    return events, flattened


# --- Inline text --------------------------------------------------------------


def _collapsed(text: str) -> str:
    return _SPACES_RE.sub(" ", text).strip(" ")


def _escaped_char(found: re.Match[str], *, edges: tuple[str, str] = ("", "")) -> str:
    """One match of one of ``_SPECIAL_RES`` as text.

    *edges* is what stands before and behind the text, as far as it is known to
    be white space or the end of a line: " " if so, or "" if markup may follow.
    """
    special = found[0]
    if special[0] == "<" and len(special) > 1:
        return special  # An address, which shows the same as a link.
    text, start, end = found.string, found.start(), found.end()
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    if special[0] == "_":
        if before.isalnum() and after.isalnum():
            return special
        if (before or edges[0]) == (after or edges[1]) == " " and (len(special) > 2 or before and after):
            return special  # A rule, such as the one above a signature, opens nothing.
        return "\\_" * len(special)
    if special == "*" and before == after == " ":
        return special
    if special == "<" and after and after in " <\u0338":
        return special  # No tag starts here; the last one composes with the "<".
    return f"\\{special}"


# By whether the text stands alone at its start, and at its end.
_ESCAPES = {
    (start, end): partial(_escaped_char, edges=(" " if start else "", " " if end else ""))
    for start in (False, True) for end in (False, True)
}


def _escaped(
    text: str, *, glued: bool = False, cell: bool = False, label: bool = False, alone: tuple[bool, bool] = (False, False)
) -> str:
    """*text* so that nothing in it is inline markup.

    With *glued*, markup follows without white space, and a bare URL at the end
    would go on into it. Such a URL, and one that holds a character that needs
    a backslash, gets one that keeps every reader from linking it. An "_" of a
    URL stays as it is: at worst a reader that links no URLs shows emphasis.
    *alone* is whether white space or the end of a line, and no delimiter,
    stands before the text, and whether it does behind it.
    """
    special_re = _SPECIAL_RES[cell, label]
    escape = _ESCAPES[alone]
    if "://" not in text and "www." not in text.lower():
        return special_re.sub(escape, text)
    out: list[str] = []
    copied = 0
    for url in _BARE_URL_WORD_RE.finditer(text):
        start, end = url.span()
        out.append(special_re.sub(escape, text[copied:start] + text[start]))
        out[-1] = out[-1][:-1]
        if _URL_MARKUP_RE.search(url[0]) is None and not (glued and end == len(text)):
            out.append(url[0])
        else:
            # Another URL can start inside the word once the first one does not.
            out.append(_URL_HEAD_RE.sub(r"\g<0>\\", special_re.sub(escape, url[0])))
        copied = end
    if not out:
        return special_re.sub(escape, text)
    out.append(special_re.sub(escape, text[copied:]))
    return "".join(out)


def _escaped_line(line: str) -> str:
    """*line* so that it does not start a block, or make one of the line above it."""
    if not line or line[0] not in _LINE_START_CHARS:
        return line
    marker = _LINE_START_RE.match(line)
    if marker is None:
        return line
    at = marker.end("number") if marker["number"] is not None else 0
    return f"{line[:at]}\\{line[at:]}"


def _title_part(title: str) -> str:
    """*title* with the quotes and the space in front of it, or nothing."""
    if not title:
        return ""
    escaped = _TITLE_SPECIAL_RE.sub(lambda found: _TITLE_ESCAPES.get(found[0], f"\\{found[0]}"), title)
    return f' "{escaped}"'


def _code_span(code: str, *, cell: bool, label: bool) -> str:
    """*code*, which neither starts nor ends with a space, as a code span."""
    if label and "]:" in code:
        # Blocks are read before code: the "[" of the link and this could make
        # the line a link reference definition, which shows nothing.
        return _escaped(code, glued=True, cell=cell, label=True)
    if cell and "|" in code:
        if "\\|" in code:
            # Readers do not agree on where a cell with this ends.
            return _escaped(code, glued=True, cell=True, label=True)
        code = code.replace("|", "\\|")
    if "`" not in code:
        return f"`{code}`"
    ticks = "`" * (max(map(len, _TICKS_RE.findall(code))) + 1)
    pad = " " if code[0] == "`" or code[-1] == "`" else ""
    return f"{ticks}{pad}{code}{pad}{ticks}"


# A piece of a paragraph: [_TEXT, style, link, text or its parts],
# [_BR, 0, link, ""] or [_IMG, style, link, (alt, destination, title)], where
# an alt text of None stands for a link that shows nothing.
_Piece = list[Any]


def _trimmed(pieces: list[_Piece], *, single: bool) -> list[_Piece]:
    """The visible pieces, each with whether a space stands before it and the style it ends in.

    White space moves out of the pieces, so a delimiter always touches the text
    it belongs to. With *single*, line breaks are spaces.
    """
    shown: list[_Piece] = []
    space = False
    for kind, style, link, content in pieces:
        if kind == _TEXT:
            text = "".join(content)
            text = _CODE_SPACE_RE.sub(" ", text) if style & _CODE else _SPACES_RE.sub(" ", text)
            space = space or text[0] == " "
            core = text.strip(" ")
            if not core:
                continue
            last = shown[-1] if shown else None
            if (
                last is not None and not space and last[0] == _TEXT and last[2] is link
                and not (last[1] ^ style) & _FLAGS
            ):
                last[3].append(core)
                last[5] = style
            else:
                shown.append([_TEXT, style, link, [core], space, style])
            space = text[-1] == " "
        elif kind == _IMG:
            shown.append([_IMG, style, link, content, space, style])
            space = False
        elif single or link is not None:
            space = True
        elif shown:
            shown.append([_BR, 0, None, "", False, 0])
            space = False
    while shown and shown[-1][0] == _BR:
        shown.pop()
    for piece in shown:
        if piece[0] == _TEXT:
            piece[3] = "".join(piece[3])
    return shown


def _inline(pieces: list[_Piece], *, single: bool = False, cell: bool = False) -> str:
    """One paragraph as Markdown; its lines are not escaped as block starts yet."""
    if len(pieces) == 1 and pieces[0][0] == _TEXT and not pieces[0][1] and pieces[0][2] is None:
        return _escaped(_collapsed("".join(pieces[0][3])), cell=cell, alone=(True, True))
    shown = _trimmed(pieces, single=single)
    out: list[str] = []
    # Open delimiters and the open link, outermost first.
    opened: list[Any] = []
    count = len(shown)

    def close(keep: int) -> None:
        while len(opened) > keep:
            last = opened.pop()
            if isinstance(last, _Link):
                # A title that is the label already says nothing new.
                title = "" if out[-1] == _escaped(last.title, cell=cell, label=True) else _title_part(last.title)
                out.append(f"]({last.dest}{title})")
            else:
                out.append(_DELIMITERS[last])

    def close_ended(piece: _Piece) -> None:
        """Close what the elements of *piece* do not go on with, before the white space in front of it."""
        for at, entry in enumerate(opened):
            if (
                entry is not piece[2] if isinstance(entry, _Link)
                else not piece[1] & entry or (piece[1] ^ written) & _NUMBER_MASKS[entry]
            ):
                close(at)
                return

    # The style of the last piece.
    written = 0
    for index, (kind, style, link, content, space, last_style) in enumerate(shown):
        if kind == _BR:
            # A delimiter that ends with this line stays on it.
            close_ended(shown[index + 1])
            out.append("  \n")
            continue
        if space and opened:
            close_ended(shown[index])
        written = last_style
        styles = [bit for bit in (_BOLD, _ITALIC) if style & bit]
        opens_link = link is not None and link not in opened
        outer = styles
        autolink = ""
        if opens_link:
            # Emphasis goes around a link only if it covers all of it and goes on behind it.
            end = index + 1
            common = style
            while end < count and shown[end][2] is link:
                common &= shown[end][1]
                end += 1
            behind = shown[end][1] if end < count else 0
            outer = [bit for bit in styles if common & bit and (behind & bit or bit in opened)]
            if link is not None and end == index + 1 and kind == _TEXT and not style & _CODE:
                autolink = _autolink(link, content)
            if autolink:
                outer = styles
        keep = 0
        for entry in opened:
            if entry is not link and entry not in (outer if opens_link else styles):
                break
            keep += 1
        close(keep)
        if space and out and out[-1] != "  \n":
            out.append(" ")
        for bit in outer:
            if bit not in opened:
                opened.append(bit)
                out.append(_DELIMITERS[bit])
        if autolink:
            # Readers of "<<a@b.example>>" expect the "<" in front of the link as it was.
            if out and out[-1].endswith("\\<"):
                out[-1] = f"{out[-1][:-2]}<"
            out.append(autolink)
            continue
        if opens_link:
            if out and out[-1].endswith("!"):
                out[-1] = f"{out[-1][:-1]}\\!"
            opened.append(link)
            out.append("[")
            for bit in styles:
                if bit not in opened:
                    opened.append(bit)
                    out.append(_DELIMITERS[bit])
        following = shown[index + 1] if index + 1 < count else None
        glued = following is not None and following[0] != _BR and not following[4]
        if kind == _IMG:
            alt, dest, title = content
            if alt is None:
                if out and out[-1].endswith("!"):
                    out[-1] = f"{out[-1][:-1]}\\!"
                out.append(f"[]({dest})")
                continue
            alt = _collapsed(alt)
            out.append(f"![{_escaped(alt, glued=_has_open_pair(alt), cell=cell, label=True)}]({dest}{_title_part(_collapsed(title))})")
            if link is not None and following is not None and following[2] is link and following[0] != _BR and not following[4]:
                out.append(" ")
        elif style & _CODE:
            if out and out[-1].endswith("`") and not out[-1].endswith("\\`"):
                out.append(" ")
            out.append(_code_span(content, cell=cell, label=link is not None))
        else:
            if link is not None and not glued:
                glued = _has_open_pair(content)
            # Delimiters go between styled or linked text and the white space around it.
            plain = link is None and not style & _FLAGS
            alone = (
                plain and (index == 0 or space or shown[index - 1][0] == _BR),
                plain and (following is None or following[0] == _BR or following[4]),
            )
            out.append(_escaped(content, glued=glued, cell=cell, label=link is not None, alone=alone))
            if following is not None and following[0] == _BR and out[-1].endswith("\\<"):
                # No tag starts at the end of a line, but a wrapped address may.
                out[-1] = f"{out[-1][:-2]}<"
    close(0)
    return "".join(out)


def _autolink(link: _Link, label: str) -> str:
    """The link as ``<destination>`` if that loses nothing.

    It has no room for a title, and a reader decodes no character reference in
    it, so the destination has to be the one of the document as it is.
    """
    if link.title or link.dest != link.href:
        return ""
    if label == link.href and _WEB_URL_RE.match(label):
        return f"<{label}>"
    if link.href[:7].lower() == "mailto:" and label == link.href[7:] and _SAFE_AUTOLINK_RE.fullmatch(f"<{label}>"):
        return f"<{label}>"
    return ""


# --- Pass 2: events to lines --------------------------------------------------


class _List:
    __slots__ = ("count", "delimiter", "item_open", "last_item", "last_seq", "loose", "parent", "reopened")

    def __init__(self, parent: _Container, delimiter: str) -> None:
        self.parent = parent
        # "." or ")" behind the number, or "" for bullets.
        self.delimiter = delimiter
        self.count = 0
        self.loose = False
        self.item_open = False
        # The last item and the number of blocks written when it ended.
        self.last_item: _Container | None = None
        self.last_seq = -1
        # Whether this list stands between the items of another one.
        self.reopened = False


class _Container:
    """The document, a block quote or a list item."""

    __slots__ = ("items", "last_ordered", "marker", "prefix")

    def __init__(self, parent: _Container | None, marker: str, items: _List | None = None) -> None:
        # What the first line of the container starts with, behind its parents.
        self.marker = marker
        # What every other line starts with, parents included.
        inner = " " * len(marker) if items is not None else marker
        self.prefix = inner if parent is None else parent.prefix + inner
        self.items = items
        # The delimiter of the ordered list that the last block here belongs to.
        self.last_ordered = ""


_PARAGRAPH, _OTHER = 0, 1

# A table cell as Markdown, and the pieces it was written from.
_Cell = tuple[str, list[_Piece]]
_NO_CELL: _Cell = ("", [])


class _Writer:
    def __init__(self, limit: int) -> None:
        self.lines: list[str] = []
        self.limit = limit
        self.size = 0
        self.pieces: list[_Piece] = []
        self.breaks = 0
        self.heading = 0
        self.pre: list[str] | None = None
        self.containers = [_Container(None, "")]
        self.lists: list[_List] = []
        # How many containers have their marker written, and how many of those
        # around the last block are still open.
        self.used = 1
        self.shared = 1
        # Blocks written, and the kind and depth of the last one.
        self.seq = 0
        self.last_kind = _OTHER
        self.last_depth = 1
        # The table with data that is being read.
        self.table: _Table | None = None
        self.in_cell = False
        self.rows: list[list[_Cell]] = []
        self.row: list[_Cell] = []
        self.spans: dict[int, int] = {}
        self.cell_spans = (1, 1)
        self.cells_size = 0

    # Blocks

    def emit(self, lines: list[str], kind: int) -> None:
        """Write one block, separated from the last one and behind its container prefixes."""
        containers = self.containers
        depth = len(containers)
        if self.lines and not self._is_tight(kind):
            common = containers[self.shared - 1]
            if common.items is not None:
                common.items.loose = True
            separator = common.prefix.rstrip()
            self.lines.append(separator)
            self.size += len(separator) + 1
        first = containers[self.used - 1].prefix
        for index in range(self.used, depth):
            container = containers[index]
            first += container.marker
            containers[index - 1].last_ordered = ""
            if container.items is not None:
                container.items.count += 1
        top = containers[-1]
        top.last_ordered = ""
        prefix = top.prefix
        self.size += sum(map(len, lines)) + len(lines) * (len(prefix) + 1)
        if self.size > self.limit:
            raise _LimitError
        blank = prefix.rstrip()
        self.lines.append(first + lines[0])
        self.lines += [prefix + line if line else blank for line in lines[1:]]
        self.used = self.shared = self.last_depth = depth
        self.last_kind = kind
        self.seq += 1

    def _is_tight(self, kind: int) -> bool:
        """Whether the next block can follow without a blank line.

        That is an item behind a short item of its list, or the first item of a
        list behind the text of the item around it.
        """
        if self.used == len(self.containers) or self.last_kind != _PARAGRAPH or kind != _PARAGRAPH:
            return False
        items = self.containers[self.used].items
        if items is None or self.shared != self.used:
            return False
        if items.count:
            return items.last_seq == self.seq and not items.loose
        return self.last_depth == self.used and self.containers[self.used - 1].items is not None

    def _enter(self, container: _Container) -> None:
        self.containers.append(container)

    def _leave(self) -> _Container:
        container = self.containers.pop()
        depth = len(self.containers)
        self.used = min(self.used, depth)
        self.shared = min(self.shared, depth)
        return container

    # Inline content

    def text(self, text: str, style: int, link: _Link | None) -> None:
        pieces = self.pieces
        if link is not None and not link.shown and not text.isspace():
            link.shown = True
        if pieces:
            last = pieces[-1]
            if last[0] == _TEXT and last[1] == style and last[2] is link:
                last[3].append(text)
                return
        pieces.append([_TEXT, style, link, [text]])

    def flush(self) -> None:
        """Write the current paragraph or heading."""
        pieces = self.pieces
        if not pieces:
            return
        self.pieces = []
        breaks, self.breaks = self.breaks, 0
        if self.heading:
            text = _inline(pieces, single=True)
            if text:
                text = _CLOSING_HASHES_RE.sub(r"\\", text)
                self.emit([f"{'#' * self.heading} {text}"], _OTHER)
            return
        for paragraph in _paragraphs(pieces) if breaks > 1 else (pieces,):
            text = _inline(paragraph)
            if text:
                self.emit([_escaped_line(line) for line in text.split("\n")], _PARAGRAPH)

    def write_pre(self, text: str) -> None:
        # Every line end of a code block has to get the prefix of its line.
        text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if not text.strip():
            return
        longest = max(map(len, _TICKS_RE.findall(text)), default=0)
        fence = "`" * max(3, longest + 1)
        self.emit([fence, *text.split("\n"), fence], _OTHER)

    def write_rule(self) -> None:
        # Behind the marker of an item, "---" would be a rule without the item.
        fresh = self.used < len(self.containers) and self.containers[-1].items is not None
        self.emit(["***" if fresh else "---"], _OTHER)

    # Lists

    def open_list(self, ordered: bool) -> None:
        outer = self.lists[-1] if self.lists else None
        reopened = (
            outer is not None
            and not outer.item_open
            and outer.last_item is not None
            and outer.last_seq == self.seq
            and outer.parent is self.containers[-1]
        )
        if reopened and outer is not None and outer.last_item is not None:
            # A list between two items belongs to the first of them.
            self._enter(outer.last_item)
            self.used = self.shared = len(self.containers)
        parent = self.containers[-1]
        delimiter = (")" if parent.last_ordered == "." else ".") if ordered else ""
        items = _List(parent, delimiter)
        items.reopened = reopened
        self.lists.append(items)

    def close_list(self) -> None:
        items = self.lists.pop()
        if items.count:
            items.parent.last_ordered = items.delimiter
        if items.reopened:
            self._leave()
            self.lists[-1].last_seq = self.seq

    def open_item(self) -> None:
        items = self.lists[-1] if self.lists else None
        if items is None or items.item_open or items.parent is not self.containers[-1]:
            # An item without a list of its own. It stays on the stack of lists
            # until the item ends.
            items = _List(self.containers[-1], "")
            items.item_open = True
            self.lists.append(items)
            self._enter(_Container(self.containers[-1], "- ", items))
            items.last_seq = -2
            return
        items.item_open = True
        marker = f"{items.count + 1}{items.delimiter} " if items.delimiter else "- "
        self._enter(_Container(items.parent, marker, items))

    def close_item(self) -> None:
        was_used = self.used == len(self.containers)
        container = self._leave()
        items = self.lists[-1]
        if items.last_seq == -2:
            self.lists.pop()
            return
        items.item_open = False
        if was_used:
            items.last_item = container
            items.last_seq = self.seq

    # Tables

    def open_cell(self, colspan: int, rowspan: int) -> None:
        self.in_cell = True
        self.cell_spans = (colspan, rowspan)
        row, spans = self.row, self.spans
        while spans.get(len(row), 0):
            spans[len(row)] -= 1
            row.append(_NO_CELL)

    def close_cell(self) -> None:
        self.in_cell = False
        pieces, self.pieces = self.pieces, []
        self.breaks = 0
        row = self.row
        start = len(row)
        colspan, rowspan = self.cell_spans
        text = _inline(pieces, single=True, cell=True) if pieces else ""
        row.append((text, pieces))
        # A link around the table is written again in every cell.
        self.cells_size += len(text)
        if self.size + self.cells_size > self.limit:
            raise _LimitError
        row += [_NO_CELL] * (colspan - 1)
        if rowspan > 1 and start < 64:
            self.spans.update(dict.fromkeys(range(start, start + colspan), rowspan - 1))

    def write_table(self) -> None:
        cells = [row for row in self.rows if any(text for text, _pieces in row)]
        self.table, self.rows, self.row, self.spans, self.cells_size = None, [], [], {}, 0
        if not cells:
            return
        kept = sorted({index for row in cells for index, (text, _pieces) in enumerate(row) if text})
        if len(kept) == 1:
            # Not a table after all, so "|" needs no escape in code.
            for row in cells:
                self.emit([_escaped_line(_inline(row[kept[0]][1], single=True))], _PARAGRAPH)
            return
        rows = [[text for text, _pieces in row] for row in cells]
        if len(kept) < max(map(len, rows)):
            # Columns without text only hold the page together.
            rows = [[row[index] for index in kept[:bisect_left(kept, len(row))]] for row in rows]
        # Readers drop cells behind the last one of the header, but fill in
        # missing ones, so only the header has to have them all.
        width = len(kept)
        lines: list[str] = []
        size = self.size
        for index, row in enumerate((rows[0], ["---"] * width, *rows[1:])):
            if index == 0 or width <= 16:
                row = row + [""] * (width - len(row))
            line = f"| {' | '.join(row)} |"
            size += len(line) + 1
            if size > self.limit:
                raise _LimitError
            lines.append(line)
        self.emit(lines, _OTHER)

    # Events

    def write(self, events: list[tuple[Any, ...]]) -> str:
        for event in events:
            op = event[0]
            if op == _TEXT:
                if self.pre is not None:
                    self.pre.append(event[1])
                else:
                    self.text(event[1], event[2], event[3])
            elif op == _BREAK:
                if self.pre is not None:
                    if self.pre and not self.pre[-1].endswith("\n"):
                        self.pre.append("\n")
                elif self.in_cell:
                    self.text(" ", 0, None)
                elif self.pieces:
                    self.flush()
            elif op == _BR:
                self.pieces.append([_BR, 0, event[1], ""])
                self.breaks += 1
            elif op == _IMG:
                _op, alt, dest, title, style, link = event
                if link is not None:
                    link.shown = True
                self.pieces.append([_IMG, style, link, (alt, dest, title)])
            elif op == _LINK_END:
                _op, link, style = event
                if link.shown:
                    continue
                if link.title:
                    self.text(link.title, style, link)
                else:
                    # Nothing to show, but the destination is part of the message.
                    self.pieces.append([_IMG, style, None, (None, link.dest, "")])
            else:
                self._structure(op, event)
        self.flush()
        return "\n".join(self.lines)

    def _structure(self, op: int, event: tuple[Any, ...]) -> None:
        if op == _CELL_CLOSE and self.table is not None:
            self.close_cell()
            return
        self.flush()
        if op == _CELL_OPEN:
            if self.table is not None:
                self.open_cell(event[1], event[2])
        elif op == _ROW_OPEN:
            self.row = []
        elif op == _ROW_CLOSE:
            if self.table is not None:
                for column in self.spans:
                    if column >= len(self.row) and self.spans[column]:
                        self.spans[column] -= 1
                self.rows.append(self.row)
            self.row = []
        elif op == _TABLE_OPEN:
            if not event[1].layout and event[1].width > 1:
                self.table = event[1]
        elif op == _TABLE_CLOSE:
            if self.table is event[1]:
                self.write_table()
        elif op == _QUOTE_OPEN:
            self._enter(_Container(self.containers[-1], "> "))
        elif op == _QUOTE_CLOSE:
            self._leave()
        elif op == _LIST_OPEN:
            self.open_list(event[1])
        elif op == _LIST_CLOSE:
            self.close_list()
        elif op == _ITEM_OPEN:
            self.open_item()
        elif op == _ITEM_CLOSE:
            self.close_item()
        elif op == _HEADING_OPEN:
            self.heading = event[1]
        elif op == _HEADING_CLOSE:
            self.heading = 0
        elif op == _PRE_OPEN:
            self.pre = []
        elif op == _PRE_CLOSE:
            text, self.pre = "".join(self.pre or ()), None
            self.write_pre(text)
        elif op == _HR:
            self.write_rule()


def _paragraphs(pieces: list[_Piece]) -> list[list[_Piece]]:
    """*pieces* split where two or more line breaks follow each other."""
    paragraphs: list[list[_Piece]] = [[]]
    # Breaks and white space since the last visible piece.
    gap: list[_Piece] = []
    breaks = 0
    for piece in pieces:
        if piece[0] == _BR:
            breaks += 1
            gap.append(piece)
        elif piece[0] == _TEXT and breaks and not "".join(piece[3]).strip():
            gap.append(piece)
        else:
            if breaks > 1:
                paragraphs.append([])
            else:
                paragraphs[-1] += gap
            paragraphs[-1].append(piece)
            gap, breaks = [], 0
    return paragraphs


def _plain_text(root: LexborNode) -> str:
    """The text of the document in paragraphs and lines, with every character escaped that could be markup."""
    events, _flattened = _collect(root, plain=True)
    writer = _Writer(limit=sum(len(event[1]) for event in events if event[0] == _TEXT) * 8 + _MIN_OUTPUT_LIMIT)
    return writer.write(events)


def serialize_html_to_markdown(
    html: str,
    *,
    warnings: list[dict[str, str]] | None = None,
    parsed_tree: LexborHTMLParser | None = None,
    fallback_used: list[bool] | None = None,
) -> str:
    """Convert sanitized HTML to CommonMark with GFM pipe tables.

    The result holds no raw HTML, whether or not *html* was sanitized. Pass
    *parsed_tree*, the document that :func:`parse_html` makes of *html*, to
    save parsing it again. Elements below the depth limits lose their
    formatting, and a document over the size limits all of it; both add a
    warning, and the second is recorded in *fallback_used*.
    """
    tree = parsed_tree if parsed_tree is not None else parse_html(html)
    drop_foreign_raw_text(tree, html)
    root = tree.root
    if root is None:
        return ""
    try:
        events, flattened = _collect(root, plain=False)
        markdown = _Writer(limit=len(html) * _MAX_OUTPUT_GROWTH + _MIN_OUTPUT_LIMIT).write(events)
    except _LimitError:
        if warnings is not None:
            warnings.append(_skipped_content_warning("truncated_input"))
        if fallback_used is not None:
            fallback_used.append(True)
        return _plain_text(root)
    if flattened and warnings is not None:
        warnings.append({
            "code": "html_depth_flattened",
            "message": "Deeply nested HTML was flattened; text was preserved and formatting beyond the depth limit was reduced",
            "severity": "warning",
        })
    return markdown
