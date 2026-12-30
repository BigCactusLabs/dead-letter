"""Pre-sanitization removal of text hidden from human readers.

Hidden HTML text (``display:none``, zero font size, white-on-white, ...) and
Unicode Tag characters are invisible in a mail client but fully visible to a
model reading the converted Markdown, which makes them a prompt-injection
channel. This filter runs before ``sanitize_html`` because sanitization drops
the ``style`` and ``hidden`` attributes the detection depends on.

Inline ``style`` declarations, HTML attributes, elements a client does not
render, and unconditional rules in ``<style>`` sheets are inspected. Sheet rules inside a conditional at-rule
(``@media`` with a feature query, ``@supports``, ...) never hide or reveal
text here, because they do not apply in every client. Sheets over the work
bounds below are not resolved at all rather than resolved in part.

Security invariant: this module reports a count and reason labels only. It
never records, logs, or returns the text it removed.
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from decimal import Decimal
from fractions import Fraction
from operator import attrgetter
from typing import Any

from dead_letter.core import _html_parser
from dead_letter.core._unicode_hidden import (
    REASON_UNICODE_BIDI_CONTROL,
    REASON_UNICODE_INVISIBLE_FORMAT,
    REASON_UNICODE_TAG,
    REASON_UNICODE_VARIATION_SELECTOR,
)
from dead_letter.core._hidden_css_tokens import (
    REASON_CLIP_HIDDEN as REASON_CLIP_HIDDEN,
    REASON_COLOR_TRANSPARENT as REASON_COLOR_TRANSPARENT,
    REASON_CONTENT_VISIBILITY as REASON_CONTENT_VISIBILITY,
    REASON_DISPLAY_NONE as REASON_DISPLAY_NONE,
    REASON_FONT_SIZE_TINY as REASON_FONT_SIZE_TINY,
    REASON_FONT_SIZE_ZERO as REASON_FONT_SIZE_ZERO,
    REASON_HIDDEN_ATTR as REASON_HIDDEN_ATTR,
    REASON_MATCHING_BG_COLOR as REASON_MATCHING_BG_COLOR,
    REASON_MSO_HIDE as REASON_MSO_HIDE,
    REASON_NOT_RENDERED as REASON_NOT_RENDERED,
    REASON_OFFSCREEN_INDENT as REASON_OFFSCREEN_INDENT,
    REASON_OFFSCREEN_POSITION as REASON_OFFSCREEN_POSITION,
    REASON_OPACITY_LOW as REASON_OPACITY_LOW,
    REASON_OPACITY_ZERO as REASON_OPACITY_ZERO,
    REASON_TRANSFORM_SCALE_LOW as REASON_TRANSFORM_SCALE_LOW,
    REASON_TRANSFORM_SCALE_ZERO as REASON_TRANSFORM_SCALE_ZERO,
    REASON_VISIBILITY_HIDDEN as REASON_VISIBILITY_HIDDEN,
    REASON_ZERO_SIZE_CLIP as REASON_ZERO_SIZE_CLIP,
    _ASCII_WHITESPACE,
    _Axes,
    _CURRENT_COLOR,
    _FONT_DECL_RE,
    _IMPORTANT_RE as _IMPORTANT_RE,
    _INHERIT,
    _INVALID as _INVALID,
    _MAX_CSS_LENGTH,
    _MAX_LOW_ALPHA,
    _MAX_LOW_OPACITY,
    _MAX_TINY_FONT_FACTOR,
    _MAX_TINY_FONT_PX,
    _MAX_TINY_SCALED_PX,
    _MAY_CONTAIN_HIDDEN_RE,
    _NOCHANGE,
    _OFFSCREEN_PX,
    _ONE,
    _SCALE_CONTEXT,
    _SCALE_LIMIT,
    _UNIT_AXES,
    _UNIT_SCALE,
    _UNKNOWN,
    _UNKNOWN_TEXT,
    _split_declarations as _split_declarations,
)
from dead_letter.core._hidden_css_math import (
    _ParentMath,
    _clamp_px,
    _constant_math as _constant_math,
    _is_zero as _is_zero,
    _multiply_axes,
    _number_unit as _number_unit,
    _opacity_product,
)
from dead_letter.core._hidden_css_color import (
    Color,
    _WHITE,
    _background_color as _background_color,
    _colors_match,
    _colors_may_hide,
    _painted_background,
    _parse_color as _parse_color,
    _parse_legacy_color,
)
from dead_letter.core._hidden_css_values import (
    _DISPLAY_INSIDE,
    _DISPLAY_OUTSIDE,
    _MIN_STROKE_PX,
    _clip_path_hidden as _clip_path_hidden,
    _clip_rect_hidden as _clip_rect_hidden,
    _display_value as _display_value,
    _opacity_value as _opacity_value,
    _position_value as _position_value,
    _valid_declaration as _valid_declaration,
)
from dead_letter.core._hidden_css_style import (
    _EMPTY_STYLE,
    _Style,
    _StyleReader as _StyleReader,
    _parse_style as _parse_style,
    _parsed_properties as _parsed_properties,
)
from dead_letter.core._hidden_css_sheet import (
    SheetStyles as SheetStyles,
    _MAX_SHEET_MATCHES as _MAX_SHEET_MATCHES,
    _MAX_SHEET_SELECTORS as _MAX_SHEET_SELECTORS,
    _MAX_SHEET_WORK as _MAX_SHEET_WORK,
    _normalized_selector as _normalized_selector,
    _sheet_rules as _sheet_rules,
    _specificity as _specificity,
    _without_style_sheets,
    matched_sheet_styles as _sheet_matched_sheet_styles,
)


def matched_sheet_styles(tree: Any) -> SheetStyles:
    """Map element ``mem_id`` to its sheet declarations using this module's live bounds."""
    return _sheet_matched_sheet_styles(
        tree,
        max_selectors=_MAX_SHEET_SELECTORS,
        max_work=_MAX_SHEET_WORK,
        max_matches=_MAX_SHEET_MATCHES,
        normalizer=_normalized_selector,
    )


__all__ = [
    "HiddenTextStats",
    "REASON_CLIP_HIDDEN",
    "REASON_COLOR_TRANSPARENT",
    "REASON_CONTENT_VISIBILITY",
    "REASON_DISPLAY_NONE",
    "REASON_FONT_SIZE_TINY",
    "REASON_FONT_SIZE_ZERO",
    "REASON_HIDDEN_ATTR",
    "REASON_MATCHING_BG_COLOR",
    "REASON_MSO_HIDE",
    "REASON_NOT_RENDERED",
    "REASON_OFFSCREEN_INDENT",
    "REASON_OFFSCREEN_POSITION",
    "REASON_OPACITY_LOW",
    "REASON_OPACITY_ZERO",
    "REASON_TRANSFORM_SCALE_LOW",
    "REASON_TRANSFORM_SCALE_ZERO",
    "REASON_UNICODE_BIDI_CONTROL",
    "REASON_UNICODE_INVISIBLE_FORMAT",
    "REASON_UNICODE_TAG",
    "REASON_UNICODE_VARIATION_SELECTOR",
    "REASON_VISIBILITY_HIDDEN",
    "REASON_ZERO_SIZE_CLIP",
    "may_contain_hidden_html",
    "strip_hidden_from_tree",
    "strip_hidden_html",
    "strip_unicode_tags",
    "strip_unicode_tags_from_headers",
]


# Replaced elements take a transform at any display (CSS Transforms 1).
_TRANSFORM_REPLACED_TAGS = frozenset({
    "img", "svg", "video", "canvas", "iframe", "object", "embed", "input",
    "select", "textarea", "button", "audio", "meter", "progress",
})


# Elements whose default display (HTML rendering section) is block-level, a
# list item, an atomic inline or a table box other than a column. Every other
# element, unknown and custom tags (``o:p``) included, is ``display: inline``.
_DEFAULT_TRANSFORMABLE_TAGS = frozenset({
    "html", "body", "address", "blockquote", "center", "dialog", "div", "figure",
    "figcaption", "footer", "form", "header", "hr", "legend", "listing", "main",
    "p", "plaintext", "pre", "search", "xmp", "article", "aside", "h1", "h2",
    "h3", "h4", "h5", "h6", "hgroup", "nav", "section", "dir", "dd", "dl", "dt",
    "menu", "ol", "ul", "fieldset", "details", "frameset", "frame",
    "li", "summary",
    "table", "caption", "thead", "tbody", "tfoot", "tr", "td", "th",
    "marquee",
})


_TABLE_DISPLAY = {
    "table": "table", "tr": "table-row", "tbody": "table-row-group", "thead": "table-header-group",
    "tfoot": "table-footer-group", "td": "table-cell", "th": "table-cell", "caption": "table-caption",
}


_TABLE_COLUMN_TAGS = frozenset({"col", "colgroup"})


_BLOCKIFYING_DISPLAYS = frozenset({
    "flex", "inline-flex", "grid", "inline-grid",
    "-webkit-box", "-webkit-inline-box", "-webkit-flex", "-webkit-inline-flex",
})


# Not rendered as body text; nh3 owns their removal, except that the walk
# removes <head> and <title> text nh3 would keep.
_SKIP_TAGS = frozenset({"head", "style", "script", "title", "template"})


_HEAD_TEXT_TAGS = frozenset({"title", "noscript", "template", "noframes", "noembed"})


# Never rendered, whatever the author CSS says.
_NON_RENDERED_TAGS = frozenset({"noembed", "noframes", "iframe"})


# Elements the client styles itself, so they are resolved without attributes too.
_UA_STYLE_TAGS = _NON_RENDERED_TAGS | {"dialog", "datalist", "rp", "mark"}


# Replaced/visible-in-their-own-right elements: never pruned as "empty".
_REPLACED_TAGS = frozenset({
    "img", "hr", "svg", "video", "audio", "picture", "canvas", "iframe",
    "object", "embed", "input", "button", "select", "textarea",
})


# Replaced elements without visible child overrides under visibility:hidden.
_LEAF_REPLACED_TAGS = frozenset({"hr", "svg", "embed", "input", "textarea"})


# Matches sanitize._ALLOWED_URL_SCHEMES so _labelled_anchors only trusts images nh3 keeps.
_SAFE_IMAGE_SCHEMES = frozenset({"http", "https", "mailto", "cid"})


# xx-small, small, large and <font size=7> relative to the default size.
_PARENT_SCALES = tuple(px / 16 for px in (9, 13, 18, 48))


# Elements whose default font size differs from their parent's.
_SIZED_TAGS = frozenset({
    "h1", "h2", "h3", "h5", "h6", "small", "big", "sub", "sup", "rt", "pre", "code", "tt", "kbd", "samp",
    "listing", "plaintext", "xmp", "button", "select", "textarea",
})


# Structural elements whose removal would shift table/document layout.
_NO_PRUNE_TAGS = frozenset({
    "html", "body", "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "caption", "colgroup", "col", "br", "wbr",
})


_BLANK_CHARS = " \t\r\n\f\v\u00a0\u00ad\u034f\u200b\u200c\u200d\u2060\ufeff"


_BACKGROUND_TAGS = frozenset({"body", "table", "thead", "tbody", "tfoot", "tr", "td", "th"})


@dataclass(slots=True)
class HiddenTextStats:
    """Count and reason labels for removed hidden text. Never holds content."""

    count: int = 0
    reasons: set[str] = field(default_factory=set)

    def record(self, reason: str) -> None:
        self.count += 1
        self.reasons.add(reason)

    def as_diagnostics(self) -> dict[str, Any] | None:
        if self.count <= 0:
            return None
        return {"count": self.count, "reasons": sorted(self.reasons)}


@dataclass(slots=True)
class _WalkState:
    """What an element passes to its children in the walk."""

    vis_hidden: bool = False
    # The computed font size in pixels, or None when it is not known; fs_factor
    # is then the product of the relative sizes declared since the last size that
    # was known or not computable. fs_exact is False once a size that is not
    # computed, or an element with its own default size, stands between.
    fs_px: float | None = None
    fs_factor: float = 1.0
    fs_exact: bool = True
    fg: Any = None
    bg: Any = None
    canvas: bool = True  # no ancestor declares a background
    fill: Any = _NOCHANGE
    # What a text-clipped background paints on the glyphs: _NOCHANGE for nothing,
    # _UNKNOWN_TEXT for an image, else a colour.
    glyph: Any = _NOCHANGE
    stroke_width: bool = False
    stroke_color: Any = _NOCHANGE
    shadow: tuple[Any, ...] = ()
    # The ancestors' product, and the parent's own value for ``inherit``.
    opacity: Fraction = _ONE
    parent_opacity: Fraction = _ONE
    parent_filter_opacity: Fraction = _ONE
    axes: _Axes = _UNIT_AXES
    parent_zoom: Decimal = _UNIT_SCALE
    # The position of the parent's content from summed offsets, and of the boxes
    # that contain absolute and fixed descendants.
    x: float = 0.0
    y: float = 0.0
    tx: float = 0.0
    ty: float = 0.0
    abs_cb: tuple[float, float] = (0.0, 0.0)
    fixed_cb: tuple[float, float] = (0.0, 0.0)
    # Whether an empty or 1px box clips the parent's content, and its absolute
    # and fixed descendants, which escape a clip inside their containing block.
    clipped: bool = False
    positioned_clip: bool = False
    fixed_clip: bool = False
    blockifies: bool = False  # the parent lays its children out as flex/grid items
    display: str = "block"  # the parent's resolved value, for ``display: inherit``

    def descend(self, display: str) -> _WalkState:
        """A copy for a child that declares nothing."""
        state = _WalkState(*_WALK_VALUES(self))
        state.parent_opacity = _ONE
        state.parent_filter_opacity = _ONE
        state.parent_zoom = _UNIT_SCALE
        state.blockifies = False
        state.display = display
        return state


_WALK_VALUES = attrgetter(*(f.name for f in fields(_WalkState)))


def strip_unicode_tags(text: str, stats: HiddenTextStats | None = None) -> str:
    """Run the Unicode invisible-text pass with header rules; count one per run.

    Kept for callers of the tag-only pass it replaced: Tag characters are
    removed except in the three RGI subdivision flags, and the other
    invisible carriers go too (see ``_unicode_hidden``).
    """
    from dead_letter.core._unicode_hidden import clean_text

    return clean_text(text, stats, context="header")


def strip_unicode_tags_from_headers(
    headers: dict[str, Any], stats: HiddenTextStats | None = None
) -> dict[str, Any]:
    """Run the Unicode invisible-text pass over header values, keys unchanged.

    The same cleaning the pipeline applies (``_unicode_hidden.clean_headers``):
    threading keys (``Message-ID``, ``In-Reply-To``, ``References``) get
    identifier rules, every other value header rules. Strings and strings
    inside lists are cleaned; other values are kept as they are.
    """
    from dead_letter.core._unicode_hidden import clean_headers

    return clean_headers(headers, stats)


def may_contain_hidden_html(html: str) -> bool:
    """Cheap, conservative pre-check; False guarantees the DOM walk is a no-op."""
    if not html:
        return False
    scan_text = _without_style_sheets(html)
    if scan_text is None:
        return True
    if _MAY_CONTAIN_HIDDEN_RE.search(scan_text) is not None:
        return True
    return _FONT_DECL_RE.search(scan_text) is not None or _colors_may_hide(scan_text)


def strip_hidden_html(html: str, stats: HiddenTextStats) -> str:
    """Remove hidden text from raw HTML; returns ``html`` untouched if nothing matched."""
    if not may_contain_hidden_html(html):
        return html
    tree = _html_parser.parse_html(html)
    if not strip_hidden_from_tree(tree, stats):
        return html
    _html_parser.drop_foreign_raw_text(tree, html)
    body = tree.body
    return (body.html if body else tree.html) or ""


def _is_blank(text: str | None) -> bool:
    return not text or not text.strip(_BLANK_CHARS)


def _non_atomic_inline(display: str) -> bool:
    """Whether a valid display value makes a non-atomic inline box."""
    tokens = display.split()
    if len(tokens) == 1:
        return display in ("inline", "ruby", "math")
    inner = next((token for token in tokens if token in _DISPLAY_INSIDE), "flow")
    outer = next((token for token in tokens if token in _DISPLAY_OUTSIDE), "block")
    return outer != "block" and inner in ("flow", "ruby", "math")


def _default_display(tag: str) -> str:
    """Default display category for ``tag`` when no explicit display applies."""
    if tag in _TABLE_DISPLAY:
        return _TABLE_DISPLAY[tag]
    if tag in _DEFAULT_TRANSFORMABLE_TAGS:
        return "block"
    if tag in _TABLE_COLUMN_TAGS:
        return "table-column"
    return "inline"


def _resolved_display(tag: str, style: _Style, parent_display: str) -> str:
    """Effective display for ``tag``, resolving ``display: inherit`` from the parent."""
    display = style.display
    if display is _INHERIT:
        return parent_display
    if display is not None and display != "revert":
        return display
    return _default_display(tag)


def _transformable(tag: str, style: _Style, own_display: str, parent_blockifies: bool) -> bool:
    """Whether a transform applies to the element's box (CSS Transforms 1).

    Block-level boxes, atomic inlines, table boxes other than columns, and
    replaced elements are transformable; a non-replaced inline box is only
    once blockified.
    """
    if own_display == "contents":
        return False  # no box of its own
    if tag in _TRANSFORM_REPLACED_TAGS:
        return True
    if own_display.startswith(("table-column", "ruby-")):
        return False
    if not _non_atomic_inline(own_display):
        return True
    # Absolute/fixed position, floats and flex/grid items are blockified.
    return style.position in ("absolute", "fixed") or style.floated or parent_blockifies


def _blockifies_children(own_display: str) -> bool:
    return any(token in _BLOCKIFYING_DISPLAYS for token in own_display.split())


def _color_reason(paint: Any, bg: Any) -> str | None:
    """Why text painted in ``paint`` cannot be read on ``bg``; None when it can, or may."""
    if paint is None:
        return REASON_MATCHING_BG_COLOR if bg is _CURRENT_COLOR else None
    if paint is _UNKNOWN_TEXT:
        return None
    if paint[3] <= _MAX_LOW_ALPHA:
        return REASON_COLOR_TRANSPARENT
    # A background is never assumed: both colours must be declared.
    if bg is not None and bg is not _CURRENT_COLOR and _colors_match(paint, bg):
        return REASON_MATCHING_BG_COLOR
    return None


def _paint_reason(state: _WalkState) -> str | None:
    """Why the text colours hide text; None when any paint of the glyphs shows it."""
    paint = state.fg if state.fill is _NOCHANGE or state.fill == "currentcolor" else state.fill
    reason = _color_reason(paint, state.bg)
    if reason is None:
        return None
    if reason == REASON_COLOR_TRANSPARENT and state.glyph is not _NOCHANGE:
        # A page without any background is white, and so hides a white one clipped to the text.
        reason = _color_reason(state.glyph, _WHITE if state.canvas else state.bg)
    for color in (*((state.stroke_color,) if state.stroke_width else ()), *state.shadow):
        if reason is None:
            break
        if _color_reason(state.fg if color is _NOCHANGE else color, state.bg) is None:
            reason = None
    return reason


def _text_hidden_reason(state: _WalkState, tag: str) -> str | None:
    """Why text directly inside an element with this state is hidden; None when it is shown."""
    if state.clipped:
        return REASON_ZERO_SIZE_CLIP
    if state.vis_hidden:
        return REASON_VISIBILITY_HIDDEN
    if _clamp_px(state.x + state.tx) <= _OFFSCREEN_PX or _clamp_px(state.y + state.ty) <= _OFFSCREEN_PX:
        return REASON_OFFSCREEN_POSITION
    if state.fs_px is not None and state.fs_px <= _MAX_TINY_FONT_PX:
        return REASON_FONT_SIZE_ZERO if state.fs_px == 0 else REASON_FONT_SIZE_TINY
    reason = _paint_reason(state)
    if reason is None and (scale := min(state.axes)) < _UNIT_SCALE:
        # An image has a size of its own, whatever the font size around it.
        if state.fs_px is None or not math.isfinite(state.fs_px) or tag == "img":
            tiny = scale <= _SCALE_LIMIT
        else:
            tiny = _SCALE_CONTEXT.multiply(Decimal(str(state.fs_px)), scale) <= _MAX_TINY_SCALED_PX
        if tiny:
            return REASON_TRANSFORM_SCALE_LOW
    return reason


def _ruby_brackets(root: Any, sizes: dict[int, int]) -> bool:
    """Whether ruby fallback is only up to four characters of punctuation, nested markup included.

    ``sizes`` caches capped subtree lengths, so nested ruby elements take linear
    work. Five denotes a longer run, other text, an image or a link.
    """
    stack = [(root, False)]
    while stack:
        node, visited = stack.pop()
        if node.mem_id in sizes:
            continue
        if not visited:
            stack.append((node, True))
        size = 5 if node.tag == "img" or (node.tag == "a" and "href" in node.attributes) else 0
        child = node.child
        while child is not None:
            tag = child.tag
            if tag == "-text":
                if visited:
                    text = child.text_content or ""
                    if len(text) > 4 or not all(
                        ch.isspace() or unicodedata.category(ch) in ("Ps", "Pe") for ch in text
                    ):
                        size = 5
                        break
                    size += len(text)
            elif tag and tag[0] not in "-!":
                if visited:
                    size += sizes[child.mem_id]
                else:
                    stack.append((child, False))
            child = child.next
        if visited:
            sizes[node.mem_id] = min(size, 5)
    return sizes[root.mem_id] <= 4


def _not_rendered(node: Any, tag: str, attrs: dict[str, str | None], style: _Style, ruby_sizes: dict[int, int]) -> bool:
    """Whether the client's own style leaves the element out of the page."""
    if tag in _NON_RENDERED_TAGS:
        return True
    if style.display not in (None, "revert"):
        return False
    if tag == "dialog":
        return "open" not in attrs
    return tag == "datalist" or (tag == "rp" and not _ruby_brackets(node, ruby_sizes))


def _carries_text(node: Any, reason: str) -> bool:
    """Whether removing a hidden node removes text the Markdown would show."""
    if not _is_blank(node.text_content if node.tag == "-text" else node.text(deep=True, separator="")):
        return True
    return node.tag != "-text" and any(
        not _is_blank(found.attributes.get(attr))
        for selector, attr in (("img[alt]", "alt"), ("img[title]", "title"), ("a[title]", "title"), ("a[href]", "href"))
        # The address of a link without a label shows only where the client drops the element.
        if attr != "href" or reason == REASON_NOT_RENDERED
        for found in node.css(selector)
    )


def _with_ancestors(nodes: Iterable[Any]) -> set[int]:
    """The ``mem_id`` of each node and its ancestors, each visited once."""
    found: set[int] = set()
    for node in nodes:
        while node is not None and node.mem_id not in found:
            found.add(node.mem_id)
            node = node.parent
    return found


def _img_has_label(node: Any) -> bool:
    """Whether an ``<img>`` survives sanitization and Markdown conversion as a link label."""
    attrs = node.attributes
    if not _is_blank(attrs.get("alt")):
        return True
    src = (attrs.get("src") or "").strip(_ASCII_WHITESPACE)
    if not src:
        return False
    scheme, sep, _ = src.partition(":")
    if sep and not any(ch in "/?#" for ch in scheme):
        clean_scheme = "".join(ch for ch in scheme if ord(ch) > 0x20)
        return clean_scheme.isascii() and clean_scheme.lower() in _SAFE_IMAGE_SCHEMES
    return True


def _labelled_anchors(root: Any) -> set[int]:
    """The ``mem_id`` of each ``<a>`` that directly owns visible text or a surviving image.

    Labels belong only to their nearest enclosing ``<a>``: nested anchors do not
    label an outer anchor in the converted Markdown.
    """
    labelled: set[int] = set()
    stack: list[tuple[Any, int | None]] = [(root, None)]
    while stack:
        node, anchor_id = stack.pop()
        tag = node.tag
        if tag in _SKIP_TAGS:
            continue
        if tag == "img":
            if anchor_id is not None and _img_has_label(node):
                labelled.add(anchor_id)
            continue
        next_anchor = node.mem_id if tag == "a" else anchor_id
        child = node.child
        while child is not None:
            child_tag = child.tag
            if child_tag == "-text":
                if next_anchor is not None and not _is_blank(child.text_content):
                    labelled.add(next_anchor)
            elif child_tag and child_tag[0] != "-" and child_tag[0] != "!":
                stack.append((child, next_anchor))
            child = child.next
    return labelled


def _box_reason(
    tag: str, attrs: dict[str, str | None], style: _Style, inherited: _WalkState, state: _WalkState
) -> str | None:
    """Apply opacity, scale and zoom; why the element's whole subtree is hidden, if it is."""
    boxed = state.display != "contents"  # display: contents makes no box of its own
    transformable = _transformable(tag, style, state.display, inherited.blockifies)
    own_opacity = inherited.parent_opacity if style.opacity is _INHERIT else style.opacity
    if own_opacity is not None:
        state.parent_opacity = own_opacity
    own_filter = inherited.parent_filter_opacity if style.filter_opacity is _INHERIT else style.filter_opacity
    state.parent_filter_opacity = own_filter
    if boxed:
        applied = _opacity_product(state.parent_opacity, own_filter)
        if applied != _ONE:
            # A child never raises the opacity its ancestors leave it.
            state.opacity = _opacity_product(state.opacity, applied)
            if state.opacity <= _MAX_LOW_OPACITY:
                return REASON_OPACITY_ZERO if state.opacity == 0 else REASON_OPACITY_LOW

    own_zoom = inherited.parent_zoom if style.zoom is _INHERIT else style.zoom
    if own_zoom is not None and own_zoom != _UNIT_SCALE:
        state.parent_zoom = own_zoom
        state.axes = _multiply_axes(state.axes, (own_zoom, own_zoom))
    if transformable:
        for factors, mixes in style.scale_steps:
            state.axes = _multiply_axes(state.axes, factors)
            if mixes and all(state.axes):
                # A later step along either axis can shrink the other one here.
                state.axes = (max(state.axes), max(state.axes))
        if not all(state.axes):
            return REASON_TRANSFORM_SCALE_ZERO

    hidden = attrs.get("hidden") or ""
    until_found = hidden.isascii() and hidden.lower() == "until-found"
    # Size containment does not apply to table boxes other than captions (CSS Containment 2).
    containable = transformable and ("table" not in state.display or state.display == "table-caption")
    author_override = style.content_visibility if until_found else style.display
    if "hidden" in attrs and author_override is None and (not until_found or containable):
        return REASON_HIDDEN_ATTR
    if style.content_visibility == "hidden" and containable:
        return REASON_CONTENT_VISIBILITY
    return None


def _apply_layout(tag: str, style: _Style, inherited: _WalkState, state: _WalkState) -> None:
    """Resolve the element's position and the clip its content is under."""
    if style.visibility is not None:
        state.vis_hidden = style.visibility
    if state.display == "contents":
        # The children take part in the parent's layout.
        state.blockifies = inherited.blockifies
        return
    state.blockifies = _blockifies_children(state.display)
    transformable = _transformable(tag, style, state.display, inherited.blockifies)
    transformed = style.transform and transformable
    if style.position == "relative":
        state.x = _clamp_px(state.x + style.left)
        state.y = _clamp_px(state.y + style.top)
    elif style.position in ("absolute", "fixed"):
        fixed = style.position == "fixed"
        # Without an offset the box stays at its static position on that axis.
        origin = state.fixed_cb if fixed else state.abs_cb
        if style.has_x_offset:
            state.x = _clamp_px(origin[0] + style.left)
        if style.has_y_offset:
            state.y = _clamp_px(origin[1] + style.top)
        # It also escapes every clip inside its containing block.
        if fixed:
            state.positioned_clip = state.fixed_clip
        state.clipped = state.positioned_clip
    if transformable and (style.translate_x or style.translate_y):
        state.tx = _clamp_px(state.tx + style.translate_x)
        state.ty = _clamp_px(state.ty + style.translate_y)
    state.x = _clamp_px(state.x + style.margin_left)
    if not _non_atomic_inline(state.display) or tag in _TRANSFORM_REPLACED_TAGS:
        state.y = _clamp_px(state.y + style.margin_top)
    if transformable and (style.clips_to_zero or (style.clips_to_pixel and "table" not in state.display)):
        state.clipped = True
    if style.position is not None or transformed:
        state.abs_cb = (state.x, state.y)
        state.positioned_clip = state.clipped
    if transformed:
        state.fixed_cb = (state.x, state.y)
        state.fixed_clip = state.clipped
    # Absolute descendants are placed from the padding edge, the content after it.
    state.x = _clamp_px(state.x + style.pad_left)
    state.y = _clamp_px(state.y + style.pad_top)


def _apply_font(style: _Style, inherited: _WalkState, state: _WalkState) -> None:
    """Resolve the element's font size against its parent's."""
    size = style.font_size
    fs_px = state.fs_px
    if isinstance(size, _ParentMath):
        parent_px = fs_px if fs_px is not None else 16 * state.fs_factor
        # Under a parent of uncertain size, tiny means tiny at each of these.
        px = max(size.pixels(parent_px * k) for k in ((1.0,) if inherited.fs_exact else _PARENT_SCALES))
        size = ("px", px) if px <= _MAX_TINY_FONT_PX or (inherited.fs_exact and math.isfinite(px)) else False
    if size is None:
        return
    if size is False:
        state.fs_px, state.fs_factor, state.fs_exact = None, 1.0, False
        return
    state.fs_exact = inherited.fs_exact
    kind, number = size
    if kind == "px":
        state.fs_px, state.fs_factor, state.fs_exact = min(number, _MAX_CSS_LENGTH), 1.0, True
    elif fs_px is not None:
        fs_px = min(fs_px * number, _MAX_CSS_LENGTH)
        # Tiny for any parent size when the factor alone is.
        state.fs_px = min(fs_px, number * 16.0) if number <= _MAX_TINY_FONT_FACTOR else fs_px
    else:
        state.fs_factor = min(state.fs_factor * number, _MAX_CSS_LENGTH)
        if number <= _MAX_TINY_FONT_FACTOR or state.fs_factor <= _MAX_TINY_FONT_FACTOR:
            # Tiny against any parent a client renders, whatever the relative
            # sizes declared above it.
            state.fs_px, state.fs_factor = min(state.fs_factor, number) * 16.0, 1.0


def _apply_paint(
    tag: str, attrs: dict[str, str | None], style: _Style, link_color: Color | None, state: _WalkState
) -> None:
    """Resolve the text colours and the background behind them."""
    if style.fill is not _NOCHANGE:
        state.fill = style.fill
    if style.stroke_width is not None:
        if isinstance(style.stroke_width, tuple):
            state.stroke_width = True if state.fs_px is None else state.fs_px * style.stroke_width[1] >= _MIN_STROKE_PX
        else:
            state.stroke_width = style.stroke_width
    if style.stroke_color is not None:
        state.stroke_color = style.stroke_color
    if style.shadow is not None:
        state.shadow = style.shadow

    fg = style.fg
    if fg is _NOCHANGE and not style.author_color:
        if tag == "a" and "href" in attrs:
            fg = link_color  # the client's own link colour when the body sets none
        elif tag == "mark":
            fg = _UNKNOWN_TEXT
        else:
            attr = attrs.get("color") if tag == "font" else attrs.get("text") if tag == "body" else None
            fg = _parse_legacy_color(attr or "") or _NOCHANGE
    if fg is not _NOCHANGE:
        if state.bg is _CURRENT_COLOR:
            state.bg = _UNKNOWN  # The inherited background refers to the ancestor's colour.
        state.fg = fg
    if state.display == "contents":
        return  # no box, so no background
    fg = state.fg

    bg = style.bg
    if bg is _CURRENT_COLOR:
        if fg is not None:
            bg = _UNKNOWN if fg is _UNKNOWN_TEXT else _painted_background(fg)
    elif bg is _NOCHANGE and not style.author_background:
        if tag == "mark":
            bg = _UNKNOWN
        elif tag in _BACKGROUND_TAGS:
            bg = _parse_legacy_color(attrs.get("bgcolor") or "") or _NOCHANGE
    fg_visible = fg is None or fg is _UNKNOWN_TEXT or fg[3] > _MAX_LOW_ALPHA
    image = style.bg_image or (style.bg_current_color and fg_visible) or bool(attrs.get("background"))
    # Unresolved var()/env() backgrounds may resolve to transparent, so they do not wipe an ancestor's glyph clip.
    paints_definite = image or (bg is not _NOCHANGE and not style.bg_uncertain)

    glyph: Any = _NOCHANGE
    if style.clip_solid:
        # Painted on the glyphs only, so the surface behind them stays the parent's.
        if bg is not _NOCHANGE:
            glyph = _UNKNOWN_TEXT if bg is _UNKNOWN or bg is _CURRENT_COLOR else bg
        bg = _NOCHANGE
    if style.clip_color is not _NOCHANGE:
        glyph = style.clip_color
    if style.clip_image or (style.clip_current_color and fg_visible):
        glyph = _UNKNOWN_TEXT
    if glyph is not _NOCHANGE or paints_definite:
        state.glyph = glyph
    if image or style.bg_uncertain:
        bg = _UNKNOWN  # background image or unresolved background: effective colour unknown
    if bg is not _NOCHANGE:
        state.bg, state.canvas = bg, False


def strip_hidden_from_tree(tree: Any, stats: HiddenTextStats, sheet_styles: SheetStyles | None = None) -> bool:
    """Remove hidden text from a parsed Lexbor tree in place.

    Iterative O(N) pre-order walk with an explicit stack (deeply nested mail
    must not hit the Python recursion limit). Returns True if the tree changed.
    """
    root = tree.root
    if root is None:
        return False

    if sheet_styles is None:
        sheet_styles = matched_sheet_styles(tree)
    reader = _StyleReader(parser=_parsed_properties, validator=_valid_declaration)
    body = tree.body
    link_color = _parse_legacy_color(body.attributes.get("link") or "") if body is not None else None
    ruby_sizes: dict[int, int] = {}
    text_remove: list[Any] = []
    subtree_remove: list[Any] = []
    # Elements whose own text is hidden, and whether they are clipped or off screen.
    prune: list[tuple[Any, bool]] = []
    titled: list[tuple[Any, str]] = []  # hidden links with a title, and why
    bare_links: list[Any] = []  # hidden links with an href and no title
    recorded: list[Any] = []  # images counted by their alt or title text
    broken: set[int] | None = None  # the elements around a line break

    stack: list[tuple[Any, _WalkState]] = [(root, _WalkState())]
    while stack:
        node, inherited = stack.pop()
        tag = node.tag
        if tag in _SKIP_TAGS:
            # A mail client never shows <head> or <title> text, but nh3 keeps
            # title and noscript text: remove them so the output does not
            # depend on whether this walk ran.
            if tag == "head":
                child = node.child
                while child is not None:
                    if child.tag in _HEAD_TEXT_TAGS and not _is_blank(child.text(deep=True, separator="")):
                        subtree_remove.append(child)
                        if child.tag in _NON_RENDERED_TAGS:
                            stats.record(REASON_NOT_RENDERED)
                    child = child.next
            elif tag == "title" and not _is_blank(node.text(deep=True, separator="")):
                subtree_remove.append(node)
            continue
        attrs = node.attributes
        sheet_text = sheet_styles.get(node.mem_id) if sheet_styles else None
        styled = bool(attrs or sheet_text or tag in _UA_STYLE_TAGS)
        display = _default_display(tag)
        # The element's own state, which its children inherit. A state is never
        # changed once it is on the stack, so an element that adds nothing shares it.
        if (
            styled or tag in _SIZED_TAGS or display != inherited.display or inherited.blockifies
            or inherited.parent_opacity != _ONE or inherited.parent_filter_opacity != _ONE
            or inherited.parent_zoom != _UNIT_SCALE
        ):
            state = inherited.descend(display)
        else:
            state = inherited
        if tag in _SIZED_TAGS or (tag == "font" and "size" in attrs):
            state.fs_exact = False

        if styled:
            inline_style = attrs.get("style") or ""
            style = reader.read(inline_style, sheet_text or "") if inline_style or sheet_text else _EMPTY_STYLE
            state.display = _resolved_display(tag, style, inherited.display)
            if tag in _UA_STYLE_TAGS and _not_rendered(node, tag, attrs, style, ruby_sizes):
                subtree_reason = REASON_NOT_RENDERED
            else:
                subtree_reason = style.subtree_reason
                if subtree_reason == REASON_OFFSCREEN_INDENT:
                    if broken is None:
                        broken = _with_ancestors(tree.css("br"))
                    if node.mem_id in broken:
                        subtree_reason = None
            if subtree_reason is None:
                subtree_reason = _box_reason(tag, attrs, style, inherited, state)
            if subtree_reason is not None:
                if tag in ("html", "body"):
                    targets = []
                    child = node.child
                    while child is not None:
                        if child.tag not in _SKIP_TAGS:
                            targets.append(child)
                        child = child.next
                else:
                    targets = [node]
                for target in targets:
                    if _carries_text(target, subtree_reason):
                        stats.record(subtree_reason)
                    subtree_remove.append(target)
                continue
            _apply_layout(tag, style, inherited, state)
            _apply_font(style, inherited, state)
            _apply_paint(tag, attrs, style, link_color, state)

        if tag == "img":
            offscreen = state.x <= _OFFSCREEN_PX or state.y <= _OFFSCREEN_PX
            # Font size and text paint do not hide images; layout, visibility, and scale do.
            img_reason = (
                REASON_OFFSCREEN_POSITION if offscreen
                else REASON_ZERO_SIZE_CLIP if state.clipped
                else REASON_VISIBILITY_HIDDEN if state.vis_hidden
                else REASON_TRANSFORM_SCALE_LOW if min(state.axes) <= _SCALE_LIMIT
                else None
            )
            if img_reason is not None:
                if not (_is_blank(attrs.get("alt")) and _is_blank(attrs.get("title"))):
                    stats.record(img_reason)
                    recorded.append(node)
                subtree_remove.append(node)
                continue
            reason = None
        else:
            reason = _text_hidden_reason(state, tag)
        if reason is not None:
            offscreen = state.x <= _OFFSCREEN_PX or state.y <= _OFFSCREEN_PX
            unseen = offscreen or state.clipped
            if tag in _REPLACED_TAGS:
                if (tag == "hr" and (state.clipped or reason == REASON_VISIBILITY_HIDDEN)) or (
                    tag in _LEAF_REPLACED_TAGS and reason == REASON_VISIBILITY_HIDDEN
                ):
                    subtree_remove.append(node)
                    continue
                if unseen or reason in (REASON_VISIBILITY_HIDDEN, REASON_TRANSFORM_SCALE_LOW):
                    prune.append((node, unseen))
            elif tag not in _NO_PRUNE_TAGS:
                prune.append((node, unseen))
                if tag == "a":
                    if not _is_blank(attrs.get("title")):
                        titled.append((node, reason))
                    elif "href" in attrs:
                        bare_links.append(node)

        child = node.child
        while child is not None:
            child_tag = child.tag
            if child_tag == "-text":
                if reason is not None:
                    if not _is_blank(child.text_content):
                        stats.record(reason)
                        text_remove.append(child)
            elif child_tag and child_tag[0] != "-" and child_tag[0] != "!":
                stack.append((child, state))
            child = child.next

    # Links that already count through the text or images removed from them.
    counted = _with_ancestors(text_remove + recorded) if titled else set()
    for node in text_remove:
        node.decompose()
    for node in subtree_remove:
        node.decompose()
    labelled: set[int] | None = None
    if titled or bare_links:
        # The converter shows the title or address of a link that has no label left.
        labelled = _labelled_anchors(root)
        titled = [(node, reason) for node, reason in titled if node.mem_id not in labelled]
        for node, reason in titled:
            if node.mem_id not in counted:
                stats.record(reason)
        bare_links = [node for node in bare_links if node.mem_id not in labelled]
    if not text_remove and not subtree_remove and not titled and not bare_links:
        return False
    # Reverse pre-order visits descendants before ancestors, so wrappers that
    # held only hidden text collapse bottom-up in one linear pass.
    for node, unseen in reversed(prune):
        child = node.child
        while child is not None and (
            child.tag in ("-comment", "wbr") or (child.tag == "br" and unseen)
            or (child.tag == "-text" and _is_blank(child.text_content))
        ):
            child = child.next
        if child is None:
            node.decompose()
        elif node.tag == "a":
            # Without a label the converter writes the title or the address instead.
            if labelled is None:
                labelled = _labelled_anchors(root)
            if node.mem_id not in labelled:
                for name in ("href", "title"):
                    if name in node.attributes:
                        del node.attrs[name]
    return True
