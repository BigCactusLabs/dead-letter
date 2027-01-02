"""DOM-aware HTML conversation segmentation."""

from __future__ import annotations

import functools
import re
import sys
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from html import escape
from typing import TYPE_CHECKING, cast

from selectolax.lexbor import LexborHTMLParser

from dead_letter.core._html_parser import parse_html
from dead_letter.core.attribution import parse_attribution_line
from dead_letter.core.conversation import ConversationResult
from dead_letter.core.forwarding import is_forward_marker_line
from dead_letter.core.sanitize import sanitize_html
from dead_letter.core.text_conversation import (
    is_outlook_separator_line,
    parse_email_replies,
)
from dead_letter.core.types import ConversationZone, ZoneKind


if TYPE_CHECKING:
    from selectolax.lexbor import LexborNode


def _body_html(tree: LexborHTMLParser) -> str:
    if tree.body is not None and tree.body.html:
        return tree.body.html
    return tree.html or ""


def _node_html(node) -> str:
    return node.html or node.text(separator="\n", strip=True) or ""


def _open_tag(node) -> str:
    if node.tag == "-text":
        return ""
    # Lexbor reports valueless attributes as None and empty ones as "";
    # both are dropped, as the Modest backend reported both as None.
    attrs = "".join(
        f' {name}="{escape(value, quote=True)}"'
        for name, value in node.attributes.items()
        if value
    )
    return f"<{node.tag}{attrs}>"


def _close_tag(node) -> str:
    return "" if node.tag == "-text" else f"</{node.tag}>"


def _wrap_node_html(node, inner_html: str) -> str:
    if not inner_html:
        return ""
    return f"{_open_tag(node)}{inner_html}{_close_tag(node)}"


_OWA_PREFIX_RE = re.compile(r"^(?:x_)+")


def _class_tokens(node) -> set[str]:
    class_attr = node.attributes.get("class", "") or ""
    return {_OWA_PREFIX_RE.sub("", token) for token in class_attr.split()}


def _iter_nodes_in_document_order(node):
    """Yield node and all descendants in document order.

    Iterative (explicit stack) rather than recursive so that deeply
    nested, possibly adversarial HTML cannot exceed Python's recursion
    limit. Sibling and child pointers are pushed lazily, so a caller that
    stops early (e.g. the quote-boundary search) never walks past the
    matching node into a wide container's remaining siblings. See issue #51.
    """
    yield node
    child = node.child
    stack = [child] if child is not None else []
    while stack:
        current = stack.pop()
        yield current
        if current.next is not None:
            stack.append(current.next)
        if current.child is not None:
            stack.append(current.child)


# A line ends at a visual block boundary, not at inline formatting.
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "dt",
        "dd",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_MAX_FORWARD_BLOCKS = 64
_WHITESPACE_RE = re.compile(r"\s+")


# Real attribution lines are a few hundred characters; the parsers behind
# the colon gate are not linear, so longer lines are never attribution.
_MAX_ATTRIBUTION_CHARS = 1000


def _is_dashed_label(text: str) -> bool:
    return text.startswith("--") and text.endswith("--") and bool(text.strip("- "))


def _is_separator_label(text: str) -> bool:
    """A dashed label whose wording is a known ``Original Message`` separator."""
    return _is_dashed_label(text) and is_outlook_separator_line(text)


@functools.cache
def _format_characters_re() -> re.Pattern[str]:
    """Soft hyphen plus every format (Cf) code point this interpreter knows.

    Built only once enough non-ASCII text has gone through the per-character
    path (see _format_whitespace): scanning every code point costs ~35-55 ms.
    Consecutive code points collapse into ranges: a class of
    single members outside Latin-1 is slower than the per-character loop.
    """
    category = unicodedata.category
    points = [0xAD, *(point for point in range(sys.maxunicode + 1) if category(chr(point)) == "Cf")]
    ranges: list[list[int]] = []
    for point in sorted(set(points)):
        if ranges and ranges[-1][1] == point - 1:
            ranges[-1][1] = point
        else:
            ranges.append([point, point])
    members = "".join(
        re.escape(chr(start)) if start == end else f"{re.escape(chr(start))}-{re.escape(chr(end))}"
        for start, end in ranges
    )
    return re.compile(f"[{members}]")


# Building the compiled class costs ~35-55 ms; the per-character loop costs
# ~65-75 ns/char and the class ~18-21 ns/char (measured). Non-ASCII text uses
# the loop until about this many characters have gone through it, roughly the
# build cost, then builds the class once. A short message never pays the scan,
# and the loop's total cost stays within about twice the best fixed choice.
_FORMAT_CLASS_BUDGET_CHARS = 1 << 20
_format_per_character_chars = 0
# The per-character loop holds one string object per character of its input
# (~70 bytes each for CJK), so long text goes through it in slices this long.
_FORMAT_LOOP_CHUNK_CHARS = 4096


def _format_per_character(text: str) -> str:
    category = unicodedata.category
    pieces: list[str] | None = None
    for start in range(0, len(text), _FORMAT_LOOP_CHUNK_CHARS):
        chunk = text[start : start + _FORMAT_LOOP_CHUNK_CHARS]
        replaced = "".join(
            " " if char == "\u00ad" or category(char) == "Cf" else char for char in chunk
        )
        if pieces is not None:
            pieces.append(replaced)
        elif replaced != chunk:
            # Unchanged text so far is kept only as one prefix slice.
            pieces = [text[:start], replaced]
    return text if pieces is None else "".join(pieces)


def _format_whitespace(text: str) -> str:
    global _format_per_character_chars
    if text.isascii():
        return text
    if (
        not _format_characters_re.cache_info().currsize
        and _format_per_character_chars + len(text) < _FORMAT_CLASS_BUDGET_CHARS
    ):
        _format_per_character_chars += len(text)
        return _format_per_character(text)
    return _format_characters_re().sub(" ", text)


def _recognized_attribution(text: str) -> bool:
    if len(text) > _MAX_ATTRIBUTION_CHARS or not text.endswith((":", "：")):
        return False
    return parse_attribution_line(text) is not None or (
        any(reply.headers for reply in parse_email_replies(text))
    )


def _attribution_shaped(text: str) -> bool:
    return text.endswith((":", "：")) or _recognized_attribution(text)


@dataclass(slots=True)
class _Line:
    parts: list[str] = field(default_factory=list)
    nodes: list[LexborNode] = field(default_factory=list)
    attr: LexborNode | None = None
    container: LexborNode | None = None
    text: str = ""
    kind: str = "body"
    classified: bool = False

    def finish(self) -> None:
        self.text = _WHITESPACE_RE.sub(" ", "".join(self.parts)).strip()
        self.parts.clear()

    def classify(self, attr_replies: dict[int, bool], attr_lines: dict[int, list]) -> None:
        if self.classified:
            return
        self.classified = True
        if is_forward_marker_line(self.text) or (
            self.attr is not None and _is_dashed_label(self.text)
        ):
            self.kind = "forward"
        elif (self.attr is not None and _attribution_shaped(self.text)) or (
            _recognized_attribution(self.text)
        ):
            self.kind = "reply"
        elif self.attr is not None:
            # A br can split an attribution before "wrote:". Only join the
            # attr's own first two collected lines, never its whole subtree.
            key = self.attr.mem_id
            if key not in attr_replies:
                text = " ".join(line.text for line in attr_lines.get(key, []))
                attr_replies[key] = _recognized_attribution(text)
            if attr_replies[key]:
                self.kind = "reply"


@dataclass(slots=True)
class _Wrapper:
    node: LexborNode
    hint: str
    rule: str
    line: _Line | None = None
    kind: str = "body"
    quotes: list[LexborNode] = field(default_factory=list)
    marker_nodes: list[LexborNode] = field(default_factory=list)
    continuation_nodes: list[LexborNode] = field(default_factory=list)


def _wrapper_match(node, classes: set[str], *, inside_wrapper: bool = False) -> tuple[str, str] | None:
    # OWA adds one ``x_`` per quoting hop to ids as well as classes.
    if _OWA_PREFIX_RE.sub("", node.attributes.get("id", "") or "") == "divRplyFwdMsg":
        return "outlook", "outlook_divRplyFwdMsg"
    if node.tag == "blockquote" and "front-blockquote" in classes:
        return "front", "front_blockquote"
    if node.tag not in ("div", "blockquote"):
        return None
    if "gmail_quote" in classes:
        return "gmail", "gmail_quote"
    if "protonmail_quote" in classes:
        return "proton", "protonmail_quote"
    if any("yahoo_quoted" in token for token in classes) or (
        node.attributes.get("id", "") or ""
    ).startswith("yahoo_quoted_"):
        return "yahoo", "yahoo_quoted"
    if (
        not inside_wrapper
        and node.tag == "blockquote"
        and (node.attributes.get("type") or "").strip().lower() == "cite"
    ):
        return "apple_mail", "apple_mail_blockquote_cite"
    return None


@dataclass(slots=True)
class _Lines:
    first: dict[int, _Line] = field(default_factory=dict)
    last: dict[int, _Line] = field(default_factory=dict)
    attrs: dict[int, list[_Line]] = field(default_factory=dict)
    order: dict[int, int] = field(default_factory=dict)
    end: dict[int, int] = field(default_factory=dict)


def _classify_tree(root: LexborNode) -> tuple[dict[int, _Wrapper], _Lines]:
    """Read the unchanged DOM once, sharing lines but recording their owner.

    The nearest block container identifies direct content. First-line lookup
    can be shared by ancestors for classification; attribution extraction may
    only take a line owned by that wrapper or one non-wrapper direct child.
    Empty subtrees contribute no spans, and traversal is iterative.
    """
    wrappers: dict[int, _Wrapper] = {}
    lines = _Lines()
    first, last = lines.first, lines.last
    content_orders: list[int] = []
    line = _Line()
    stack: list[tuple[LexborNode, bool, LexborNode | None, LexborNode, bool]] = [(root, False, None, root, False)]
    while stack:
        node, exiting, attr, container, inside_wrapper = stack.pop()
        if exiting:
            lines.end[node.mem_id] = len(lines.order)
            if node.tag in _BLOCK_TAGS and line.nodes:
                line.finish()
                line = _Line()
            child_line = first.get(node.mem_id)
            if child_line is not None and node.parent is not None:
                first.setdefault(node.parent.mem_id, child_line)
                last[node.parent.mem_id] = last[node.mem_id]
            continue
        order = len(lines.order)
        lines.order[node.mem_id] = order
        if node.mem_id != root.mem_id and node.next is not None:
            stack.append((node.next, False, attr, container, inside_wrapper))
        if (node.tag in _BLOCK_TAGS or node.tag == "br") and line.nodes:
            line.finish()
            line = _Line()
        if node.tag == "-text":
            raw = _format_whitespace(node.text_content or "")
            # Source newlines are whitespace; rendered block/br boundaries
            # end lines. Format-only text must not mask a later attribution.
            if raw.strip():
                content_orders.append(order)
                if not line.nodes:
                    line.attr, line.container = attr, container
                    if attr is not None:
                        own_lines = lines.attrs.setdefault(attr.mem_id, [])
                        if len(own_lines) < 2:
                            own_lines.append(line)
                line.parts.append(raw)
                line.nodes.append(node)
                first[node.mem_id] = line
                last[node.mem_id] = line
                first.setdefault(cast("LexborNode", node.parent).mem_id, line)
                last[cast("LexborNode", node.parent).mem_id] = line
            elif line.nodes:
                line.parts.append(" ")
            continue
        if node.tag == "img":
            content_orders.append(order)
        if node.tag == "blockquote" and node.parent is not None:
            parent_wrapper = wrappers.get(node.parent.mem_id)
            if parent_wrapper is not None:
                parent_wrapper.quotes.append(node)
        classes = _class_tokens(node)
        match = _wrapper_match(node, classes, inside_wrapper=inside_wrapper)
        if match is not None:
            wrappers[node.mem_id] = _Wrapper(node, *match)
        stack.append((node, True, attr, container, inside_wrapper))
        if node.child is not None:
            child_attr = node if node.tag == "div" and "gmail_attr" in classes else attr
            child_container = node if node.tag in _BLOCK_TAGS else container
            stack.append((node.child, False, child_attr, child_container, inside_wrapper or match is not None))
    line.finish()
    attr_replies: dict[int, bool] = {}
    for wrapper in wrappers.values():
        wrapper.line = first.get(wrapper.node.mem_id)
        if wrapper.line is not None:
            wrapper.line.classify(attr_replies, lines.attrs)
        if wrapper.hint in ("outlook", "front"):
            wrapper.kind = "reply"
        elif wrapper.line is not None and wrapper.line.kind == "forward":
            wrapper.kind = "forward"
        elif wrapper.node.tag == "blockquote" or wrapper.quotes:
            wrapper.kind = "reply"
        elif wrapper.line is not None:
            wrapper.kind = wrapper.line.kind
    _resolve_apple_mail_wrappers(wrappers, lines, content_orders)
    return wrappers, lines


def _holds_other_line(node, line: _Line, lines: _Lines) -> bool:
    """True when ``node``'s subtree holds text from any line other than ``line``."""
    return (
        lines.first.get(node.mem_id, line) is not line
        or lines.last.get(node.mem_id, line) is not line
    )


def _holds_wrapper(node, lines: _Lines, wrapper_orders: list[int]) -> bool:
    """True when ``node``'s subtree contains a classified wrapper."""
    start = lines.order[node.mem_id]
    end = lines.end.get(node.mem_id, start + 1)
    index = bisect_right(wrapper_orders, start)
    return index < len(wrapper_orders) and wrapper_orders[index] < end


def _line_span(line: _Line, lines: _Lines, wrapper_orders: list[int]) -> list:
    """Select the direct-child HTML run that holds only this line.

    Siblings holding any other line, or a planned wrapper, are authored
    content and bound the run; an empty result leaves the line in the body.
    """
    first = line.nodes[0]
    while cast("LexborNode", first.parent).mem_id != cast("LexborNode", line.container).mem_id:
        first = cast("LexborNode", first.parent)
    if _holds_other_line(first, line, lines) or _holds_wrapper(first, lines, wrapper_orders):
        return []
    # Text-free inline siblings on the same line (an avatar image, an empty
    # span) belong to the unit; anything holding text or a wrapper bounds it.
    while (
        first.prev is not None
        and first.prev.tag not in _BLOCK_TAGS
        and first.prev.tag != "br"
        and lines.first.get(first.prev.mem_id) is None
        and not _holds_wrapper(first.prev, lines, wrapper_orders)
    ):
        first = first.prev
    selected = []
    node = first
    while node is not None and node.tag not in _BLOCK_TAGS and node.tag != "br":
        if _holds_other_line(node, line, lines) or _holds_wrapper(node, lines, wrapper_orders):
            break
        selected.append(node)
        node = node.next
    while node is not None and (
        node.tag == "br" or (node.tag == "-text" and not _format_whitespace(node.text_content or "").strip())
    ):
        selected.append(node)
        node = node.next
    return selected


def _preceding_attribution(
    quote, parent, wrappers, lines: _Lines, wrapper_orders: list[int]
) -> list:
    """Take at most one adjacent attribution unit from this parent's content."""
    previous = quote.prev
    line: _Line | None = None
    while previous is not None:
        # A nested wrapper is an ownership boundary, including an empty one.
        if previous.tag == "blockquote" or previous.mem_id in wrappers:
            return []
        line = lines.last.get(previous.mem_id)
        if line is not None:
            break
        previous = previous.prev
    if previous is None:
        return []
    if previous.tag == "div" and "gmail_attr" in _class_tokens(previous):
        # An attribution element already holding planned history is not a unit.
        if _holds_wrapper(previous, lines, wrapper_orders):
            return []
        label = _preceding_label(previous, parent, wrappers, lines, wrapper_orders)
        return [*label, previous]
    line = cast(_Line, line)
    container = cast("LexborNode", line.container)
    direct = container.mem_id == parent.mem_id
    child_block = (
        container.parent is not None
        and container.parent.mem_id == parent.mem_id
        and container.mem_id not in wrappers
    )
    if not (direct or child_block) or not _recognized_attribution(line.text):
        return []
    if child_block and lines.first.get(container.mem_id) is line:
        # A block already holding planned history is never taken whole.
        if _holds_wrapper(container, lines, wrapper_orders):
            return []
        selected = [container]
    else:
        selected = _line_span(line, lines, wrapper_orders)
        if not selected:
            return []
    label = _preceding_label(selected[0], parent, wrappers, lines, wrapper_orders)
    return label + selected


_BLANK_GAP_TAGS = frozenset({"br", "div", "p", "span"})


def _blank_gap(node) -> bool:
    """True for a ``<br>``, whitespace, or a block holding only those."""
    for child in _iter_nodes_in_document_order(node):
        if child.tag == "-text":
            if _format_whitespace(child.text_content or "").strip():
                return False
        elif child.tag not in _BLANK_GAP_TAGS:
            return False
    return True


def _preceding_label(
    first, parent, wrappers, lines: _Lines, wrapper_orders: list[int]
) -> list:
    """Join a known separator label directly before an attribution unit.

    Proton writes ``------- Original Message -------`` before its attribution,
    either on a ``<br>``-separated line or in its own block. Only blank gaps
    may separate the two; an authored dashed line stays in the body.
    """
    gap = []
    previous = first.prev
    while previous is not None and previous.mem_id not in wrappers and _blank_gap(previous):
        gap.append(previous)
        previous = previous.prev
    if previous is None or previous.mem_id in wrappers or previous.tag == "blockquote":
        return []
    marker = lines.last.get(previous.mem_id)
    if marker is None or not _is_separator_label(marker.text):
        return []
    if previous.tag in _BLOCK_TAGS:
        if lines.first.get(previous.mem_id) is not marker or _holds_wrapper(
            previous, lines, wrapper_orders
        ):
            return []
        label = [previous]
    elif cast("LexborNode", marker.container).mem_id == parent.mem_id:
        label = _line_span(marker, lines, wrapper_orders)
        if not label:
            return []
    else:
        return []
    taken = {node.mem_id for node in label}
    return label + [node for node in reversed(gap) if node.mem_id not in taken]


def _preceding_forward_marker(
    quote, parent, wrappers: dict[int, _Wrapper], lines: _Lines, wrapper_orders: list[int]
) -> list:
    """Take an adjacent forward-marker line/block directly before an Apple Mail quote."""
    if parent is None:
        return []
    previous = quote.prev
    while previous is not None and previous.mem_id not in wrappers and _blank_gap(previous):
        previous = previous.prev
    if previous is None or previous.mem_id in wrappers or previous.tag == "blockquote":
        return []
    marker = lines.last.get(previous.mem_id)
    if marker is None or not is_forward_marker_line(marker.text):
        return []
    container = cast("LexborNode", marker.container)
    direct = container.mem_id == parent.mem_id
    child_block = (
        container.parent is not None
        and container.parent.mem_id == parent.mem_id
        and container.mem_id not in wrappers
    )
    if not (direct or child_block):
        return []
    if child_block and lines.first.get(container.mem_id) is marker:
        if _holds_wrapper(container, lines, wrapper_orders):
            return []
        return [container]
    return _line_span(marker, lines, wrapper_orders)


def _resolve_apple_mail_wrappers(
    wrappers: dict[int, _Wrapper], lines: _Lines, content_orders: list[int]
) -> None:
    """Classify top-level ``<blockquote type="cite">`` nodes as Apple Mail forwards or trailing replies.

    Apple Mail/iOS Mail splits forwarded emails into a ``Begin forwarded message:``
    marker followed by a header blockquote and a body blockquote, and splits replies
    into an attribution blockquote followed by a body blockquote. Interleaved
    inline replies (where authored content follows the quote) and unattributed
    blockquotes are left for the normal body / interleaved-reply path.
    """
    apple_wrappers = sorted(
        (w for w in wrappers.values() if w.hint == "apple_mail"),
        key=lambda w: lines.order[w.node.mem_id],
    )
    if not apple_wrappers:
        return

    wrapper_orders = sorted(lines.order[mid] for mid in wrappers)

    # Pass A: Apple Mail / iOS Mail forwards (always preserved, never stripped as replies).
    for wrapper in apple_wrappers:
        if wrapper.node.mem_id not in wrappers:
            continue
        if wrapper.kind == "forward":
            continue
        marker_nodes = _preceding_forward_marker(
            wrapper.node, wrapper.node.parent, wrappers, lines, wrapper_orders
        )
        if not marker_nodes:
            continue
        wrapper.kind = "forward"
        wrapper.marker_nodes = marker_nodes
        # iOS Mail puts forwarded headers in the first blockquote and the forwarded
        # body in an immediately following sibling blockquote.
        nxt = wrapper.node.next
        while nxt is not None and nxt.mem_id not in wrappers and _blank_gap(nxt):
            nxt = nxt.next
        if nxt is not None and nxt.mem_id in wrappers:
            cont = wrappers[nxt.mem_id]
            if (
                cont.hint == "apple_mail"
                and cont.kind != "forward"
                and not (cont.line is not None and _recognized_attribution(cont.line.text))
            ):
                wrapper.continuation_nodes.append(nxt)
                del wrappers[nxt.mem_id]

    # Pass B: trailing top-posted Apple Mail replies (only when no non-blank
    # authored content or trailer follows outside remaining wrappers).
    apple_replies = [
        w for w in apple_wrappers
        if w.node.mem_id in wrappers and w.kind != "forward"
    ]
    if not apple_replies:
        return

    wrapper_orders = sorted(lines.order[mid] for mid in wrappers)
    covered: list[tuple[int, int]] = []
    for w in wrappers.values():
        covered.append((lines.order[w.node.mem_id], lines.end[w.node.mem_id]))
        for extra in (*w.marker_nodes, *w.continuation_nodes):
            covered.append((lines.order[extra.mem_id], lines.end[extra.mem_id]))
    covered.sort()
    merged: list[tuple[int, int]] = []
    for start, end in covered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    merged_starts = [s for s, _ in merged]

    def _has_uncovered_content_after(end_order: int) -> bool:
        pos = bisect_left(content_orders, end_order)
        while pos < len(content_orders):
            order = content_orders[pos]
            idx = bisect_right(merged_starts, order) - 1
            if idx < 0 or order >= merged[idx][1]:
                return True
            pos += 1
        return False

    tail_index: int | None = None
    for idx, wrapper in enumerate(apple_replies):
        attributed = (
            (wrapper.line is not None and _recognized_attribution(wrapper.line.text))
            or bool(
                wrapper.node.parent is not None
                and _preceding_attribution(
                    wrapper.node, wrapper.node.parent, wrappers, lines, wrapper_orders
                )
            )
        )
        if attributed and not _has_uncovered_content_after(lines.end[wrapper.node.mem_id]):
            tail_index = idx
            break

    drop = apple_replies if tail_index is None else apple_replies[:tail_index]
    for wrapper in drop:
        wrappers.pop(wrapper.node.mem_id, None)


def _reply_parts(
    wrapper: _Wrapper, wrappers, lines: _Lines, wrapper_orders: list[int]
) -> list:
    """Select the first direct quote and one adjacent, locally owned attribution."""
    quote = wrapper.node if wrapper.node.tag == "blockquote" else wrapper.quotes[0]
    selected = _preceding_attribution(
        quote, quote.parent, wrappers, lines, wrapper_orders
    )
    return [*selected, quote]


def _outlook_scope(node, root, wrappers: dict[int, _Wrapper]):
    """Return the nearest enclosing wrapper, or None at the top level."""
    parent = node.parent
    while parent is not None and parent.mem_id != root.mem_id:
        if parent.mem_id in wrappers:
            return parent
        parent = parent.parent
    return None


def _scoped_history_nodes(boundary, scope) -> list:
    """The boundary and everything after it, up to the end of ``scope``."""
    nodes, node, sibling = [], boundary, boundary
    while node.mem_id != scope.mem_id:
        while sibling is not None:
            nodes.append(sibling)
            sibling = sibling.next
        node = node.parent
        sibling = node.next
    return nodes


def _plan_extraction(root, wrappers: dict[int, _Wrapper], lines: _Lines):
    forwards, replies, body_wrappers, scoped_outlooks = [], [], [], []
    scoped_ranges: list[tuple[int, int]] = []
    skipped: set[int] = set()
    wrapper_orders = sorted(lines.order[mem_id] for mem_id in wrappers)
    outlook = None
    stack: list[tuple[LexborNode, _Line | None]] = [(root, None)]
    while stack:
        node, forward_line = stack.pop()
        if node.mem_id != root.mem_id and node.next is not None:
            stack.append((node.next, forward_line))
        if node.mem_id in skipped:
            continue
        wrapper = wrappers.get(node.mem_id)
        if wrapper is None and node.tag == "blockquote" and forward_line is None:
            # The first direct quote was planned with its wrapper; later
            # direct quotes are history too, and text between them stays.
            owner = wrappers.get(node.parent.mem_id) if node.parent is not None else None
            if (
                owner is not None
                and owner.kind == "reply"
                and owner.quotes
                and owner.hint != "front"
                and owner.node.tag != "blockquote"
            ):
                skipped.add(node.mem_id)
                replies.append((owner, [node]))
                continue
        if wrapper is not None:
            if wrapper.kind == "forward":
                # Transparent containers can share the exact same separator.
                # It introduces one forward, not an empty enclosing section.
                if (
                    wrapper.line is not forward_line
                    and len(forwards) < _MAX_FORWARD_BLOCKS
                ):
                    forwards.append(wrapper)
                    forward_line = wrapper.line
                # The cap limits forward sections, never subsequent history
                # planning. Uncollected forwards retain their own content.
            elif wrapper.kind == "reply":
                if forward_line is not None:
                    continue  # reply history inside a forward stays with it
                if wrapper.hint == "outlook":
                    scope = _outlook_scope(node, root, wrappers)
                    if scope is None:
                        outlook = wrapper
                        break  # top-level Outlook owns the remainder in document order
                    # Inside another wrapper, Outlook history ends with it.
                    scoped = _scoped_history_nodes(node, scope)
                    skipped.update(child.mem_id for child in scoped)
                    # The scope's own reply plan can fall after the boundary;
                    # that history now belongs to the Outlook range. Ranges are
                    # disjoint and in document order; replies are filtered once.
                    scoped_ranges.append((lines.order[node.mem_id], lines.end[scope.mem_id]))
                    scoped_outlooks.append((wrapper, scope))
                    continue
                if (
                    node.tag == "blockquote" or wrapper.quotes
                ) and wrapper.hint != "front":
                    selected = _reply_parts(wrapper, wrappers, lines, wrapper_orders)
                    skipped.update(child.mem_id for child in selected)
                    replies.append((wrapper, selected))
                    if node.tag == "blockquote":
                        continue
                else:
                    replies.append((wrapper, [node]))
                    continue
            elif forward_line is None:
                body_wrappers.append(node)
        if node.child is not None:
            stack.append((node.child, forward_line))
    if scoped_ranges:
        starts = [start for start, _ in scoped_ranges]

        def in_scoped_range(order: int) -> bool:
            index = bisect_right(starts, order) - 1
            return index >= 0 and order < scoped_ranges[index][1]

        replies = [
            reply for reply in replies if not in_scoped_range(lines.order[reply[1][0].mem_id])
        ]
    replies.sort(key=lambda reply: lines.order[reply[1][0].mem_id])
    return forwards, replies, body_wrappers, outlook, scoped_outlooks


def _split_node_html(node, quote_node) -> tuple[str, str, bool]:
    """Split ``node``'s HTML at ``quote_node`` into body and quoted fragments.

    Each ancestor on the path from ``node`` to the quote wraps both halves:
    children before the path go to the body, children after it to the quote.
    An ancestor whose half is empty is dropped from that half. Tags are
    collected per level and joined once, so deep nesting costs O(depth + size)
    rather than re-wrapping the accumulated fragment at every level.
    """
    path = [quote_node]
    while path[-1].mem_id != node.mem_id:
        parent = path[-1].parent
        if parent is None:
            return _node_html(node), "", False
        path.append(parent)
    path.reverse()
    ancestors = path[:-1]

    befores: list[list[str]] = []
    afters: list[list[str]] = []
    for ancestor, on_path in zip(ancestors, path[1:]):
        before, after = [], []
        child = ancestor.child
        while child.mem_id != on_path.mem_id:
            child_html = _node_html(child)
            if child_html:
                before.append(child_html)
            child = child.next
        child = on_path.next
        while child is not None:
            child_html = _node_html(child)
            if child_html:
                after.append(child_html)
            child = child.next
        befores.append(before)
        afters.append(after)

    quote_html = _node_html(quote_node)
    # A level's half is non-empty when it, or any deeper level, holds content.
    body_kept = [False] * len(ancestors)
    quoted_kept = [False] * len(ancestors)
    body_found, quoted_found = False, bool(quote_html)
    for index in range(len(ancestors) - 1, -1, -1):
        body_found = body_found or bool(befores[index])
        quoted_found = quoted_found or bool(afters[index])
        body_kept[index], quoted_kept[index] = body_found, quoted_found

    body_parts: list[str] = []
    quoted_parts: list[str] = []
    for index, ancestor in enumerate(ancestors):
        if body_kept[index]:
            body_parts.append(_open_tag(ancestor))
            body_parts.extend(befores[index])
        if quoted_kept[index]:
            quoted_parts.append(_open_tag(ancestor))
    quoted_parts.append(quote_html)
    for index in range(len(ancestors) - 1, -1, -1):
        if body_kept[index]:
            body_parts.append(_close_tag(ancestors[index]))
        if quoted_kept[index]:
            quoted_parts.extend(afters[index])
            quoted_parts.append(_close_tag(ancestors[index]))
    return "".join(body_parts), "".join(quoted_parts), True


def _split_outlook_body_and_quote(
    tree: LexborHTMLParser, quote_node
) -> tuple[str | None, str | None]:
    root = tree.body or tree.css_first("html")
    if root is None:
        return None, None

    body_html, quoted_html, found = _split_node_html(root, quote_node)
    if not found:
        return None, None
    return body_html or None, quoted_html or None


def _empty_inline(node, *, in_pre: bool = False) -> bool:
    for child in _iter_nodes_in_document_order(node):
        if child.tag in _BLOCK_TAGS or child.tag in ("img", "br"):
            return False
        if child.tag == "-text" and (
            in_pre or _format_whitespace(child.text_content or "").strip()
        ):
            return False
    return True


def _inline_neighbor(node, direction: str, *, in_pre: bool = False):
    """Find adjacent content through inline ancestors, stopping at a block."""
    while node is not None:
        sibling = getattr(node, direction)
        while sibling is not None and _empty_inline(sibling, in_pre=in_pre):
            sibling = getattr(sibling, direction)
        if sibling is not None:
            return sibling
        node = node.parent
        if node is None or node.tag in _BLOCK_TAGS or node.tag in ("body", "html"):
            return None
    return None


def _edge_has_break(
    node, direction: str, *, in_pre: bool = False, inside: bool = False
) -> bool:
    """Inspect one edge, counting preformatted newlines when requested."""
    root_id = node.mem_id
    if inside:
        node = node.last_child if direction == "prev" else node.child
    while node is not None:
        if node.tag in _BLOCK_TAGS or node.tag == "br":
            return True
        if node.tag == "-text":
            text = node.text_content or ""
            if in_pre:
                edge = text.rstrip(" \t\r") if direction == "prev" else text.lstrip(" \t\r")
                return not text.strip() or (
                    edge.endswith("\n") if direction == "prev" else edge.startswith("\n")
                )
            if _format_whitespace(text).strip():
                return False
        if node.tag == "img":
            return False
        child = node.last_child if direction == "prev" else node.child
        if child is not None:
            node = child
            continue
        while node.mem_id != root_id and getattr(node, direction) is None:
            node = node.parent
        if node.mem_id == root_id:
            return False
        node = getattr(node, direction)
    return False


def _inside_pre(node) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.tag == "pre":
            return True
        parent = parent.parent
    return False


def _unwrap_preserving_boundaries(node, *, in_pre: bool | None = None) -> None:
    """Unwrap outside-in, preserving each block edge in document order."""
    if node.tag in _BLOCK_TAGS:
        # Inspect inside first: deep chains retain a child's block edges and
        # need no repeated neighbor search through accumulated whitespace.
        edges = [
            direction for direction in ("prev", "next")
            if not _edge_has_break(
                node, "next" if direction == "prev" else "prev", inside=True,
            )
        ]
        if edges:
            if in_pre is None:
                in_pre = _inside_pre(node)
            for direction in edges:
                neighbor = _inline_neighbor(node, direction, in_pre=in_pre)
                if (
                    neighbor is not None
                    and not _edge_has_break(neighbor, direction, in_pre=in_pre)
                    and not _edge_has_break(
                        node, "next" if direction == "prev" else "prev",
                        in_pre=in_pre, inside=True,
                    )
                ):
                    boundary = "\n" if in_pre else node.parser.create_node("div")
                    if direction == "prev":
                        node.insert_before(boundary)
                    else:
                        node.insert_after(boundary)
    node.unwrap()


def _needs_quote_boundary(node) -> bool:
    """Separate inline content without duplicating existing boundaries."""
    if node.tag not in _BLOCK_TAGS:
        return False
    in_pre = _inside_pre(node)
    for direction in ("prev", "next"):
        sibling = _inline_neighbor(node, direction, in_pre=in_pre)
        if sibling is None or _edge_has_break(sibling, direction, in_pre=in_pre):
            return False
    return True


def _extract_quote_html(
    quote_node, *, include_following_siblings: bool = False
) -> str | None:
    nodes = [quote_node]
    if include_following_siblings:
        sibling = quote_node.next
        while sibling is not None:
            nodes.append(sibling)
            sibling = sibling.next

    fragments = [node.html or node.text(separator="\n", strip=True) for node in nodes]
    boundary = None
    for node in nodes:
        if _needs_quote_boundary(node):
            # Keep the removed block's boundary between authored inline runs.
            if _inside_pre(node):
                node.replace_with("\n")
            else:
                if boundary is None:
                    boundary = node.parser.create_node("br")
                node.replace_with(boundary)
        else:
            node.decompose()

    quoted_content = "".join(fragment for fragment in fragments if fragment)
    return quoted_content or None


def _extract_unwrapped_quote_html(quote_node) -> str | None:
    """Extract a quote wrapper's inner HTML as a block ``<div>`` without ``<blockquote>``."""
    parts: list[str] = []
    child = quote_node.child
    while child is not None:
        if child.tag == "-text":
            frag = child.html if child.html is not None else escape(child.text_content or "", quote=False)
        else:
            frag = _node_html(child)
        if frag:
            parts.append(frag)
        child = child.next
    if _needs_quote_boundary(quote_node):
        if _inside_pre(quote_node):
            quote_node.replace_with("\n")
        else:
            quote_node.replace_with(quote_node.parser.create_node("br"))
    else:
        quote_node.decompose()
    inner = "".join(parts)
    return f"<div>{inner}</div>" if inner else None


def _extract_scoped_history(boundary, scope) -> str:
    """Remove a nested Outlook boundary and what follows it inside ``scope``.

    The fragment keeps the ancestors between the boundary and the scope, and
    the scope itself, as wrapping markup.
    """
    parent = boundary.parent
    innermost = _extract_quote_html(boundary, include_following_siblings=True) or ""
    # Each level wraps the deeper fragment, then appends its own following
    # siblings. Tags are collected per level and joined once (O(depth + size)).
    levels: list[tuple[object, str]] = []
    while parent.mem_id != scope.mem_id:
        following = parent.next
        extra = ""
        if following is not None:
            extra = _extract_quote_html(following, include_following_siblings=True) or ""
        levels.append((parent, extra))
        parent = parent.parent

    # A level is wrapped only when the fragment it wraps is non-empty.
    wrapped = []
    found = bool(innermost)
    for _, extra in levels:
        wrapped.append(found)
        found = found or bool(extra)
    if not found:
        return ""

    parts = [_open_tag(scope)]
    parts.extend(
        _open_tag(level) for (level, _), kept in zip(reversed(levels), reversed(wrapped)) if kept
    )
    parts.append(innermost)
    for (level, extra), kept in zip(levels, wrapped):
        if kept:
            parts.append(_close_tag(level))
        parts.append(extra)
    parts.append(_close_tag(scope))
    return "".join(parts)


def segment_html_conversation(
    html: str, *, client_hint: str | None = None, already_sanitized: bool = False
) -> ConversationResult:
    """Classify the unchanged tree, then extract only positively identified history."""
    cleaned = html if already_sanitized else sanitize_html(html)
    tree = parse_html(cleaned)
    root = tree.body or tree.css_first("html")
    if root is None:
        return ConversationResult(zones=[], client_hint=client_hint, rules_triggered=[])
    wrappers, lines = _classify_tree(root)
    forwards, replies, body_wrappers, outlook, scoped_outlooks = _plan_extraction(
        root, wrappers, lines
    )
    rules = list(dict.fromkeys(f"{item.hint}_forward" for item in forwards))
    rules.extend(dict.fromkeys(item.rule for item, _ in replies))
    for item in [*(item for item, _ in scoped_outlooks), outlook]:
        if item is not None and item.rule not in rules:
            rules.append(item.rule)
    history = [(lines.order[selected[0].mem_id], item.hint) for item, selected in replies]
    history.extend((lines.order[item.node.mem_id], item.hint) for item, _ in scoped_outlooks)
    hint = (
        min(history)[1]
        if history
        else outlook.hint
        if outlook
        else forwards[0].hint
        if forwards
        else client_hint
    )

    # A nested Outlook boundary is taken before its scope can be unwrapped,
    # so the history keeps the wrapper markup that enclosed it.
    quoted = [
        (lines.order[item.node.mem_id], _extract_scoped_history(item.node, scope))
        for item, scope in scoped_outlooks
    ]

    # Unwrap planned body containers before removing history. This keeps
    # references valid when a bare quote takes a preceding attribution unit.
    for node in body_wrappers:
        _unwrap_preserving_boundaries(node)

    forwarded = []
    for wrapper in reversed(forwards):
        if wrapper.hint == "apple_mail":
            # Extract continuation nodes, body blockquote, and preceding forward marker
            # without outer <blockquote type="cite"> tags so forwarded content is not
            # rendered as quoted lines.
            cont_frags = [
                _extract_unwrapped_quote_html(node) or ""
                for node in reversed(wrapper.continuation_nodes)
            ]
            cont_frags.reverse()
            main_frag = _extract_unwrapped_quote_html(wrapper.node) or ""
            marker_frags = [
                _extract_quote_html(node) or ""
                for node in reversed(wrapper.marker_nodes)
            ]
            marker_frags.reverse()
            forwarded.append("".join([*marker_frags, main_frag, *cont_frags]))
        else:
            forwarded.append(_extract_quote_html(wrapper.node) or "")
    forwarded.reverse()

    for wrapper, selected in replies:
        order = lines.order[selected[0].mem_id]
        bare_quote = wrapper.node.tag == "blockquote"
        if wrapper.hint == "apple_mail":
            parts = [
                (
                    _extract_unwrapped_quote_html(node)
                    if node.mem_id == wrapper.node.mem_id
                    else _extract_quote_html(node)
                )
                or ""
                for node in selected
            ]
            quoted.append((order, "".join(parts)))
            continue
        if len(selected) == 1 and selected[0].mem_id == wrapper.node.mem_id:
            quoted.append((order, _extract_quote_html(wrapper.node) or ""))
            continue
        parts = []
        for node in selected:
            parts.append(_extract_quote_html(node) or "")
        fragment = "".join(parts)
        quoted.append(
            (order, fragment if bare_quote else _wrap_node_html(wrapper.node, fragment))
        )
    quoted = [fragment for _, fragment in sorted(quoted, key=lambda item: item[0])]
    body = _body_html(tree)
    if outlook is not None:
        body, quote = _split_outlook_body_and_quote(tree, outlook.node)
        quoted.append(quote or "")
    # Quote-only messages keep their provenance; rendering supplies the
    # existing visibility fallback without creating authored evidence.

    zones = [
        ConversationZone(
            kind=ZoneKind.BODY,
            content=body or "",
            source_kind="html",
            client_hint=hint,
            confidence=0.95 if rules else 0.7,
        )
    ]
    zones.extend(
        ConversationZone(
            kind=ZoneKind.FORWARDED_BODY,
            content=content,
            source_kind="html",
            client_hint=hint,
            confidence=0.95,
        )
        for content in forwarded
        if content
    )
    if any(quoted):
        zones.append(
            ConversationZone(
                kind=ZoneKind.QUOTED,
                content="".join(quoted),
                source_kind="html",
                client_hint=hint,
                confidence=0.95,
            )
        )
    return ConversationResult(zones=zones, client_hint=hint, rules_triggered=rules)
