"""Pre-sanitization removal of text hidden from human readers.

Hidden HTML text (``display:none``, zero font size, white-on-white, ...) and
Unicode Tag characters are invisible in a mail client but fully visible to a
model reading the converted Markdown, which makes them a prompt-injection
channel. This filter runs before ``sanitize_html`` because sanitization drops
the ``style`` and ``hidden`` attributes the detection depends on.

Inline ``style`` declarations, HTML attributes, and unconditional rules in
``<style>`` sheets are inspected. Sheet rules inside a conditional at-rule
(``@media`` with a feature query, ``@supports``, ...) never hide or reveal
text here, because they do not apply in every client. Sheets over the work
bounds below are not resolved at all rather than resolved in part.

Security invariant: this module reports a count and reason labels only. It
never records, logs, or returns the text it removed.
"""

from __future__ import annotations

import colorsys
import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Literal, cast

from selectolax.lexbor import SelectolaxError

from dead_letter.core import _html_parser
from dead_letter.core._unicode_hidden import (
    REASON_UNICODE_BIDI_CONTROL,
    REASON_UNICODE_INVISIBLE_FORMAT,
    REASON_UNICODE_TAG,
    REASON_UNICODE_VARIATION_SELECTOR,
)

REASON_DISPLAY_NONE = "css_display_none"
REASON_HIDDEN_ATTR = "html_hidden_attr"
REASON_MSO_HIDE = "css_mso_hide"
REASON_OPACITY_ZERO = "css_opacity_zero"
REASON_OPACITY_LOW = "css_opacity_low"
REASON_OFFSCREEN_POSITION = "css_offscreen_position"
REASON_TRANSFORM_SCALE_ZERO = "css_transform_scale_zero"
REASON_VISIBILITY_HIDDEN = "css_visibility_hidden"
REASON_FONT_SIZE_ZERO = "css_font_size_zero"
REASON_FONT_SIZE_TINY = "css_font_size_tiny"
REASON_ZERO_SIZE_CLIP = "css_zero_size_clip"
REASON_CLIP_HIDDEN = "css_clip_hidden"
REASON_OFFSCREEN_INDENT = "css_offscreen_indent"
REASON_COLOR_TRANSPARENT = "css_color_transparent"
REASON_MATCHING_BG_COLOR = "css_matching_bg_color"

__all__ = [
    "HiddenTextStats",
    "REASON_CLIP_HIDDEN",
    "REASON_COLOR_TRANSPARENT",
    "REASON_DISPLAY_NONE",
    "REASON_FONT_SIZE_TINY",
    "REASON_FONT_SIZE_ZERO",
    "REASON_HIDDEN_ATTR",
    "REASON_MATCHING_BG_COLOR",
    "REASON_MSO_HIDE",
    "REASON_OFFSCREEN_INDENT",
    "REASON_OFFSCREEN_POSITION",
    "REASON_OPACITY_LOW",
    "REASON_OPACITY_ZERO",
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

_MAX_COLOR_DISTANCE_SQUARED = 25  # Euclidean RGB distance <= 5
_MAX_PRECHECK_COLOR_PAIRS = 4096

# Text at or below this size is unreadable in a mail client. Legitimate small
# print starts around 8px; spammers hide salt at 1px.
_MAX_TINY_FONT_PX = 2.0
# A size relative to the parent at or below this factor (0.1em, 10%) is tiny
# for any parent size a mail client renders.
_MAX_TINY_FONT_FACTOR = 0.1
_ABSOLUTE_FONT_UNIT_PX = {
    "": 1.0,  # quirks-mode mail treats a unitless length as px
    "px": 1.0,
    "pt": 96 / 72,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96 / 2.54,
    "mm": 96 / 25.4,
    "q": 96 / 101.6,
    "rem": 16.0,  # the root size is the client default in mail
}
_RELATIVE_FONT_UNIT_FACTOR = {"em": 1.0, "%": 0.01, "ex": 0.5, "ch": 0.5, "cap": 0.7, "ic": 1.0, "lh": 1.2}
_ABSOLUTE_FONT_UNIT_PX.update({"r" + u: 16 * f for u, f in _RELATIVE_FONT_UNIT_FACTOR.items() if u != "%"})
_VIEWPORT_PX = {
    prefix + suffix: pixels
    for prefix in ("v", "sv", "lv", "dv", "cq")
    for suffix, pixels in (("w", 19.2), ("i", 19.2), ("max", 19.2), ("h", 10.8), ("b", 10.8), ("min", 10.8))
}

# Effective opacity (the product of an element's and its ancestors') at or
# below this is unreadable. Opacities are exact Fractions, so 0.05 itself
# (5%, 0.2 * 0.25) and every exact product below it is hidden without rounding
# drift; only at extreme denominator bit-lengths is the product rounded up so
# visible text is never stripped and memory stays bounded.
_MAX_LOW_OPACITY = Fraction(1, 20)
_ZERO = Fraction(0)
_ONE = Fraction(1)
_MAX_OPACITY_DENOM_BITS = 2048
_OPACITY_ROUND_SCALE = 10**100
# Significant digits read from an opacity number; any further nonzero digit
# rounds it up, so a hostile digit count costs linear time and never strips.
_OPACITY_DIGITS = 60
# A box offset this far up or left of its containing block is off screen.
_OFFSCREEN_PX = -1000.0
# CSS clamps an out-of-range number instead of dropping it; lengths saturate here.
_MAX_CSS_LENGTH = 1e30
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
_TABLE_COLUMN_TAGS = frozenset({"col", "colgroup"})
_BLOCKIFYING_DISPLAYS = frozenset({
    "flex", "inline-flex", "grid", "inline-grid",
    "-webkit-box", "-webkit-inline-box", "-webkit-flex", "-webkit-inline-flex",
})
# ``display`` values CSS Display 3 (and MathML Core's ``math``) accepts.
_DISPLAY_KEYWORDS = frozenset({
    "block", "inline", "flow", "flow-root", "table", "flex", "grid",
    "ruby", "math", "list-item", "contents", "none", "inline-block",
    "inline-table", "inline-flex", "inline-grid", "table-row-group",
    "table-header-group", "table-footer-group", "table-row", "table-cell",
    "table-column-group", "table-column", "table-caption", "ruby-text",
    "-webkit-box", "-webkit-inline-box", "-webkit-flex", "-webkit-inline-flex",
})
_DISPLAY_OUTSIDE = frozenset({"block", "inline"})
_DISPLAY_INSIDE = frozenset({"flow", "flow-root", "table", "flex", "grid", "ruby", "math"})
_FLOAT_SIDES = frozenset({"left", "right", "inline-start", "inline-end"})

# Sheet resolution bounds. Past any of them the sheets are ignored as a whole,
# so a truncated cascade can never strip text a complete one would keep.
_MAX_SHEET_SELECTORS = 2000
_MAX_SELECTOR_LENGTH = 256
# Estimated matching cost, in rough nanoseconds: per selector, elements times
# (a flat per-element check plus the ancestor/sibling choices Lexbor may retry).
_MAX_SHEET_WORK = 200_000_000
_SHEET_ELEMENT_COST = 16
_MAX_SHEET_MATCHES = 100_000
# Declaration text copied to (and parsed for) matching elements, summed over
# every match: one long rule matching many elements must not cost gigabytes.
_MAX_SHEET_DECL_BYTES = 2_000_000

# Stage 1 pre-check: any inline construct the DOM walk could act on, plus the
# encodings (entities, CSS escapes, CSS comments) that could disguise one.
# Colour-based hiding is covered by the stage 2 scan below. Possessive
# quantifiers keep the ``style`` branch linear on unterminated quotes.
# ``title``, ``noscript``, ``template``: the walk removes their text from
# ``<head>``, where nh3 would keep it although a mail client never shows it.
_MAY_CONTAIN_HIDDEN_RE = re.compile(
    r"display\s*:\s*none"
    r"|<(?:title|noscript|template)\b"
    r"|\bhidden\b"
    r"|visibility\s*:\s*collapse"
    r"|mso-hide"
    r"|opacity\s*:"
    r"|(?<![\w-])(?:left|top)\s*:\s*(?:-|[a-z]+\()"
    r"|scale"
    r"|\bclip(?:-path)?\b"
    r"|text-indent\s*:\s*(?:-|[a-z]+\()"
    r"|(?:transparent|currentcolor)\b"
    r"|(?:rgba|hsla)\s*\("
    r"|style\s*=\s*(?:[^\"'\s>]|\"(?:[^\"&\\/]|/(?!\*))*+(?:[&\\]|/\*)|'(?:[^'&\\/]|/(?!\*))*+(?:[&\\]|/\*))",
    re.IGNORECASE,
)
_COLOR_DECL_RE = re.compile(
    r"(?<![\w-])(?:(background(?:-color)?)|color)\s*:\s*([^;\"'<>]{1,200})"
    # An attribute value, then the character after it: the pre-check uses the
    # value only when that character shows it is complete (see _colors_may_hide).
    r"|(?<![\w-])(bgcolor|color|text)\s*=\s*([\"']?)([^\"'\s>&]{0,64})(.?)",
    re.IGNORECASE | re.DOTALL,
)

# The open tag's end is found with ``str.find``, so its attributes have no length cap.
_STYLE_OPEN_RE = re.compile(r"<style\b", re.IGNORECASE)
# ASCII only, as in HTML: "</ſtyle>" and a no-break space do not close the sheet.
_STYLE_CLOSE_RE = re.compile(r"</style[ \t\n\r\f]*>", re.IGNORECASE | re.ASCII)
# ``&``: a sheet inside <svg>/<math> has its character references decoded by
# the parser, so its raw text is not what the walk will see.
_STYLE_BLOCK_UNSAFE_RE = re.compile(r"[<>\"'&]")
# Font math and relative sizes can be tiny at any written magnitude.
_FONT_DECL_RE = re.compile(r"font(?:-size)?\s*:", re.IGNORECASE)
_ESCAPE = r"\\(?:[0-9a-fA-F]{1,6}(?:\r\n|[ \t\r\f\n])?|[^\r\n\f])"
_NAME = rf"(?:[\w\-\x80-\U0010ffff]++|{_ESCAPE})++"
_STRING_BODY = {quote: rf"(?:[^{quote}\\\r\n\f]++|\\(?:\r\n|.))*+" for quote in ("'", '"')}
_STRING_TAIL = {quote: re.compile(body, re.DOTALL) for quote, body in _STRING_BODY.items()}
_CLOSED_STRING = "|".join(quote + body + quote for quote, body in _STRING_BODY.items())
_CSS_TOKEN = re.compile(rf"<!--|-->|/\*|{_NAME}|[ \t\r\n\f]++|{_CLOSED_STRING}|.", re.DOTALL)
# A run of tokens that _split_css copies as they are. A name before "(" may be url.
_PLAIN_TOKENS = re.compile(rf"(?:{_NAME}(?!\()|[^\w\-\x80-\U0010ffff\\()\[\]{{}},;/'\"<])++")
_URL_TAIL = re.compile(r"(?:[^)\\]++|\\.)*+(\))?", re.DOTALL)
_PSEUDO_ELEMENT = re.compile(r"::|:(?:before|after|first-line|first-letter)\b")
_MEDIA_TYPE_ONLY_RE = re.compile(r"(?:only )?(?:all|screen)", re.IGNORECASE | re.ASCII)
# Properties the hiding checks read; other sheet declarations are dropped.
_SHEET_PROPS = frozenset({
    "display", "mso-hide", "opacity", "visibility", "font", "font-size", "color",
    "background", "background-color", "background-image", "clip", "clip-path",
    "position", "text-indent", "white-space", "overflow", "overflow-x",
    "overflow-y", "max-height", "height", "width", "max-width", "left", "top",
    "transform", "scale", "translate", "rotate", "float",
})

_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\(.)", re.DOTALL)
# Tried only where a whitespace run starts, and possessive, so a long run in a
# value is scanned once rather than from each of its characters.
_IMPORTANT_RE = re.compile(r"(?<!\s)\s*+!\s*+important\s*+$")
# A CSS <number> (ASCII digits only), then its unit. Possessive: a unit holds
# no digit or dot, so no shorter split of the number can match instead.
_CSS_NUMBER = r"[+-]?+(?:[0-9]++(?:\.[0-9]++)?+|\.[0-9]++)(?:e[+-]?+[0-9]++)?+"
_INITIAL_NUMBER = re.compile(_CSS_NUMBER)
_SCALE_FACTOR = re.compile(rf"{_CSS_NUMBER}%?")
_CSS_DIMENSION_RE = re.compile(rf"^({_CSS_NUMBER})([a-z]*+|%)$")
# Top-level structure of a declaration value: parentheses, CSS whitespace, and the
# end of a percentage.
_VALUE_BREAK_RE = re.compile(r"[()%]|[ \t\n\r\f]++")
_COMMA_OR_PAREN_RE = re.compile(r"[(),]")
# var() and env() are substituted at computed-value time: a value using one
# is accepted at parse time whatever else it holds (CSS Variables 1).
_SUBSTITUTION_RE = re.compile(r"(?<![\w-])(?:var|env)\(")
_VAR_ARGUMENT = re.compile(r"[ \t\n\r\f]*--[\w-]++[ \t\n\r\f]*[,)]")
_ENV_ARGUMENT = re.compile(r"[ \t\n\r\f]*[-_a-z][\w-]*+(?:[ \t\n\r\f]++[0-9]++)*+[ \t\n\r\f]*[,)]")
# CSS Values 4 math functions; a nested call to anything else is invalid.
_MATH_FUNCTIONS = frozenset({
    "calc", "-webkit-calc", "min", "max", "clamp", "round", "mod", "rem",
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "pow", "sqrt",
    "hypot", "log", "exp", "abs", "sign",
})
_ROUND_STRATEGIES = frozenset({"nearest", "up", "down", "to-zero"})
_LENGTH_UNITS = frozenset({
    "px", "pt", "pc", "in", "cm", "mm", "q", "em", "rem", "ex", "rex", "ch",
    "rch", "cap", "rcap", "ic", "ric", "lh", "rlh", "vw", "vh", "vi", "vb",
    "vmin", "vmax", "svw", "svh", "svi", "svb", "svmin", "svmax", "lvw", "lvh",
    "lvi", "lvb", "lvmin", "lvmax", "dvw", "dvh", "dvi", "dvb", "dvmin",
    "dvmax", "cqw", "cqh", "cqi", "cqb", "cqmin", "cqmax",
})
_ANGLE_UNITS = frozenset({"deg", "grad", "rad", "turn"})
_POSITION_KEYWORDS = frozenset({"static", "relative", "absolute", "fixed", "sticky"})
_OFFSET_UNIT_PX = {
    unit: pixels for unit, pixels in _ABSOLUTE_FONT_UNIT_PX.items() if unit
} | {"em": 16.0}
_INVALID: Any = object()  # a declaration CSS drops at parse time
_INHERIT: Any = object()  # ``opacity: inherit``: the parent's own opacity
_FUNC_COLOR_RE = re.compile(r"^(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\((.*)\)$", re.DOTALL)
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_ASCII_WHITESPACE = " \t\n\f\r"
_ATTR_VALUE_END = frozenset(("", ">", *_ASCII_WHITESPACE))
_MAX_NAMED_COLOR_LEN = 20  # "lightgoldenrodyellow"
_INHERIT_KEYWORDS = frozenset({"inherit", "unset", "revert", "revert-layer"})
_HIDDEN_OVERFLOW = frozenset({"hidden", "clip"})
_SIZE_PROPS = ("max-height", "height", "width", "max-width")
_OVERFLOW_PROPS = ("overflow", "overflow-x", "overflow-y")

# Not rendered as body text; nh3 owns their removal, except that the walk
# removes <head> and <title> text nh3 would keep.
_SKIP_TAGS = frozenset({"head", "style", "script", "title", "template"})
_HEAD_TEXT_TAGS = frozenset({"title", "noscript", "template"})
# Replaced/visible-in-their-own-right elements: never pruned as "empty".
_REPLACED_TAGS = frozenset({
    "img", "hr", "svg", "video", "audio", "picture", "canvas", "iframe",
    "object", "embed", "input", "button", "select", "textarea",
})
# xx-small, small, large and <font size=7> relative to the default size.
_PARENT_SCALES = tuple(px / 16 for px in (9, 13, 18, 48))
# A font size that depends on the parent is evaluated again for each parent size,
# so one with more operands and operations than this is not computed.
_MAX_PARENT_MATH_STEPS = 32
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
_BLANK_CHARS = " \t\r\n\f\v ­͏​‌‍⁠﻿"

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    name: (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
    for name, value in (
        pair.split(":")
        for pair in (
            "aliceblue:f0f8ff antiquewhite:faebd7 aqua:00ffff aquamarine:7fffd4 azure:f0ffff "
            "beige:f5f5dc bisque:ffe4c4 black:000000 blanchedalmond:ffebcd blue:0000ff "
            "blueviolet:8a2be2 brown:a52a2a burlywood:deb887 cadetblue:5f9ea0 chartreuse:7fff00 "
            "chocolate:d2691e coral:ff7f50 cornflowerblue:6495ed cornsilk:fff8dc crimson:dc143c "
            "cyan:00ffff darkblue:00008b darkcyan:008b8b darkgoldenrod:b8860b darkgray:a9a9a9 "
            "darkgreen:006400 darkgrey:a9a9a9 darkkhaki:bdb76b darkmagenta:8b008b "
            "darkolivegreen:556b2f darkorange:ff8c00 darkorchid:9932cc darkred:8b0000 "
            "darksalmon:e9967a darkseagreen:8fbc8f darkslateblue:483d8b darkslategray:2f4f4f "
            "darkslategrey:2f4f4f darkturquoise:00ced1 darkviolet:9400d3 deeppink:ff1493 "
            "deepskyblue:00bfff dimgray:696969 dimgrey:696969 dodgerblue:1e90ff firebrick:b22222 "
            "floralwhite:fffaf0 forestgreen:228b22 fuchsia:ff00ff gainsboro:dcdcdc "
            "ghostwhite:f8f8ff gold:ffd700 goldenrod:daa520 gray:808080 green:008000 "
            "greenyellow:adff2f grey:808080 honeydew:f0fff0 hotpink:ff69b4 indianred:cd5c5c "
            "indigo:4b0082 ivory:fffff0 khaki:f0e68c lavender:e6e6fa lavenderblush:fff0f5 "
            "lawngreen:7cfc00 lemonchiffon:fffacd lightblue:add8e6 lightcoral:f08080 "
            "lightcyan:e0ffff lightgoldenrodyellow:fafad2 lightgray:d3d3d3 lightgreen:90ee90 "
            "lightgrey:d3d3d3 lightpink:ffb6c1 lightsalmon:ffa07a lightseagreen:20b2aa "
            "lightskyblue:87cefa lightslategray:778899 lightslategrey:778899 "
            "lightsteelblue:b0c4de lightyellow:ffffe0 lime:00ff00 limegreen:32cd32 linen:faf0e6 "
            "magenta:ff00ff maroon:800000 mediumaquamarine:66cdaa mediumblue:0000cd "
            "mediumorchid:ba55d3 mediumpurple:9370db mediumseagreen:3cb371 "
            "mediumslateblue:7b68ee mediumspringgreen:00fa9a mediumturquoise:48d1cc "
            "mediumvioletred:c71585 midnightblue:191970 mintcream:f5fffa mistyrose:ffe4e1 "
            "moccasin:ffe4b5 navajowhite:ffdead navy:000080 oldlace:fdf5e6 olive:808000 "
            "olivedrab:6b8e23 orange:ffa500 orangered:ff4500 orchid:da70d6 palegoldenrod:eee8aa "
            "palegreen:98fb98 paleturquoise:afeeee palevioletred:db7093 papayawhip:ffefd5 "
            "peachpuff:ffdab9 peru:cd853f pink:ffc0cb plum:dda0dd powderblue:b0e0e6 "
            "purple:800080 rebeccapurple:663399 red:ff0000 rosybrown:bc8f8f royalblue:4169e1 "
            "saddlebrown:8b4513 salmon:fa8072 sandybrown:f4a460 seagreen:2e8b57 seashell:fff5ee "
            "sienna:a0522d silver:c0c0c0 skyblue:87ceeb slateblue:6a5acd slategray:708090 "
            "slategrey:708090 snow:fffafa springgreen:00ff7f steelblue:4682b4 tan:d2b48c "
            "teal:008080 thistle:d8bfd8 tomato:ff6347 turquoise:40e0d0 violet:ee82ee "
            "wheat:f5deb3 white:ffffff whitesmoke:f5f5f5 yellow:ffff00 yellowgreen:9acd32"
        ).split()
    )
}

# Sentinels for inherited colour state.
_CURRENT_COLOR: Any = object()
_NOCHANGE: Any = object()  # declaration absent / inherits
_UNKNOWN = None  # declared but not a colour we can reason about
# A valid text colour that is not computed; None is the initial colour, which is opaque.
_UNKNOWN_TEXT: Any = object()

Color = tuple[int, int, int, float]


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


@dataclass(slots=True, frozen=True)
class _Style:
    subtree_reason: str | None = None
    visibility: bool | None = None  # True hidden, False visible, None inherit
    # ("px", size) in pixels, ("rel", factor of the parent size), False a
    # size this module cannot compute (keywords, calc()), None inherit.
    font_size: tuple[str, float] | _ParentMath | Literal[False] | None = None
    fg: Any = _NOCHANGE
    bg: Any = _NOCHANGE
    # The element's own opacity, an exact Fraction in [0, 1]; _INHERIT for
    # ``inherit``; None when it declares none (or one not computed here).
    opacity: Any = None
    # "absolute" or "fixed"; None for any other (or no) position.
    position: str | None = None
    left: float = 0.0  # px; 0 when not an absolute length
    top: float = 0.0
    # A valid display value, space-normalised; _INHERIT for ``inherit``; None for default.
    display: Any = None
    floated: bool = False
    transform: bool = False  # a transform, scale, translate or rotate applies
    scale_zero: bool = False  # it collapses the x or y axis to zero


_EMPTY_STYLE = _Style()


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


def _without_style_sheets(html: str) -> str | None:
    """Reduce ``<style>`` sheets to their unconditional declarations in O(N).

    Returns ``None`` on any ambiguous or malformed ``<style>`` boundary so the
    caller routes conservatively to the linear DOM walk without quadratic copies.
    """
    pieces: list[str] = []
    sheets: list[str] = []
    position = 0
    while True:
        opening = _STYLE_OPEN_RE.search(html, position)
        if opening is None:
            break
        tag_end = html.find(">", opening.end())
        if tag_end < 0:
            return None
        close = _STYLE_CLOSE_RE.search(html, tag_end + 1)
        if close is None:
            return None
        inner = html[tag_end + 1:close.start()].strip(_ASCII_WHITESPACE)
        if inner.startswith("<!--"):
            inner = inner[4:]
        if inner.endswith("-->"):
            inner = inner[:-3]
        if _STYLE_BLOCK_UNSAFE_RE.search(inner) is not None:
            return None
        pieces.append(html[position:opening.start()])
        sheets.append(inner)
        position = close.end()
    if not pieces:
        return html
    pieces.append(html[position:])
    # Unconditional sheet declarations stay in the scan: they can hide text.
    for sheet in sheets:
        rules = _sheet_rules(sheet)
        if rules is None:
            return None
        for _prelude, block in rules:
            declarations = _relevant_declarations(block)
            if declarations:
                pieces.append(_CSS_ESCAPE_RE.sub(_css_unescape, declarations) + ";")
    return " ".join(pieces)


def strip_hidden_html(html: str, stats: HiddenTextStats) -> str:
    """Remove hidden text from raw HTML; returns ``html`` untouched if nothing matched."""
    if not may_contain_hidden_html(html):
        return html
    tree = _html_parser.parse_html(html)
    if not strip_hidden_from_tree(tree, stats):
        return html
    body = tree.body
    return (body.html if body else tree.html) or ""


def _is_blank(text: str | None) -> bool:
    return not text or not text.strip(_BLANK_CHARS)


def _parse_legacy_color(value: str) -> Color | None:
    """Parse an HTML colour attribute (``font color``, ``body text``, ``bgcolor``).

    Follows the HTML "rules for parsing a legacy colour value": there is no
    alpha channel, ``""`` and ``transparent`` are ignored (None, so the
    attribute changes nothing), and every other value is an opaque colour, so
    ``#ffffff00`` is yellow, not transparent white.
    """
    if not value:
        return None
    value = value.strip(_ASCII_WHITESPACE)
    # Later steps read at most the first 128 characters.
    value = value[:128]
    key = value.lower() if len(value) <= _MAX_NAMED_COLOR_LEN and value.isascii() else ""
    if key == "transparent":
        return None
    named = _NAMED_COLORS.get(key)
    if named is not None:
        return (*named, 1.0)
    if len(value) == 4 and value[0] == "#" and _HEX_RE.match(key[1:]):
        return (int(key[1], 16) * 17, int(key[2], 16) * 17, int(key[3], 16) * 17, 1.0)
    digits = "".join("00" if ord(ch) > 0xFFFF else ch for ch in value)[:128]
    if digits.startswith("#"):
        digits = digits[1:]
    digits = "".join(ch if ch in _HEX_DIGITS else "0" for ch in digits)
    if not digits or len(digits) % 3:
        digits += "0" * (3 - len(digits) % 3)
    length = len(digits) // 3
    parts = [digits[i * length:(i + 1) * length] for i in range(3)]
    if length > 8:
        parts = [part[length - 8:] for part in parts]
        length = 8
    while length > 2 and all(part[0] == "0" for part in parts):
        parts = [part[1:] for part in parts]
        length -= 1
    return (int(parts[0][:2], 16), int(parts[1][:2], 16), int(parts[2][:2], 16), 1.0)


# Transfer curves, white points and matrices from the CSS Color 4 sample conversion code.
_RGB_TO_XYZ = {
    "display-p3": ((0.486570949, 0.265667693, 0.198217285),
                   (0.228974564, 0.691738522, 0.079286914), (0., 0.045113382, 1.043944369)),
    "a98-rgb": ((0.576669043, 0.185558238, 0.188228646),
                (0.297344975, 0.627363566, 0.075291458), (0.027031361, 0.070688853, 0.991337537)),
    "prophoto-rgb": ((0.797766645, 0.135181297, 0.031347734),
                     (0.288074829, 0.711835234, 0.000089937), (0., 0., 0.825104603)),
    "rec2020": ((0.636958048, 0.144616904, 0.168880975),
                (0.262700212, 0.677998072, 0.059301716), (0., 0.028072693, 1.060985058)),
}
_XYZ_TO_SRGB = ((3.240969942, -1.537383178, -0.498610760),
                (-0.969243636, 1.875967502, 0.041555057), (0.055630080, -0.203976959, 1.056971514))
_D50_TO_D65 = ((0.955473422, -0.023098454, 0.063259243),
               (-0.028369709, 1.009995398, 0.021041442), (0.012314015, -0.020507650, 1.330365926))


def _matrix_product(matrix: Sequence[Sequence[float]], values: Sequence[float]) -> list[float]:
    return [sum(c * v for c, v in zip(row, values, strict=True)) for row in matrix]


def _linear_channel(space: str, value: float) -> float:
    n = abs(value)
    if space == "display-p3":
        linear = n / 12.92 if n <= 0.04045 else ((n + 0.055) / 1.055) ** 2.4
    elif space == "a98-rgb":
        linear = n ** (563 / 256)
    elif space == "prophoto-rgb":
        linear = n / 16 if n <= 1 / 32 else n ** 1.8
    else:
        linear = n / 4.5 if n < 0.081242858 else ((n + 0.099296827) / 1.099296827) ** (1 / 0.45)
    return math.copysign(linear, value)


def _unit_interval(value: float) -> float:
    return max(0., min(value, 1.))


def _srgb_channels(space: str, values: list[float]) -> list[float]:
    if space == "srgb":
        return values
    if space == "srgb-linear":
        linear = values
    else:
        if space == "display-p3-linear":
            xyz = _matrix_product(_RGB_TO_XYZ["display-p3"], values)
        elif space in _RGB_TO_XYZ:
            xyz = _matrix_product(_RGB_TO_XYZ[space], [_linear_channel(space, v) for v in values])
        elif space in ("xyz", "xyz-d65", "xyz-d50"):
            xyz = values
        else:
            raise ValueError
        if space in ("prophoto-rgb", "xyz-d50"):
            xyz = _matrix_product(_D50_TO_D65, xyz)
        linear = _matrix_product(_XYZ_TO_SRGB, xyz)
    return [12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055 for v in linear]


def _channel(token: str, percent_scale: float = 1.) -> float:
    if token == "none":
        return 0.
    match = _CSS_DIMENSION_RE.fullmatch(token)
    if match is None or match.group(2) not in ("", "%"):
        raise ValueError
    n = _clamped_length(match.group(1))
    return n * (percent_scale / 100) if match.group(2) else n


def _hue(token: str) -> float:
    if token == "none":
        return 0.
    match = _CSS_DIMENSION_RE.fullmatch(token)
    if match is None:
        raise ValueError
    factor = {"": 1., "deg": 1., "grad": 0.9, "turn": 360., "rad": 180 / math.pi}.get(match.group(2))
    if factor is None:
        raise ValueError
    return (_clamped_length(match.group(1)) * factor % 360) / 360


def _lab_rgb(name: str, parts: list[str]) -> list[float]:
    ok = name.startswith("ok")
    light_max = 1 if ok else 100
    light = _unit_interval(_channel(parts[0], light_max) / light_max) * light_max
    if name.endswith("lch"):
        chroma = max(0., _channel(parts[1], 0.4 if ok else 150))
        angle = _hue(parts[2]) * math.tau
        a, b = chroma * math.cos(angle), chroma * math.sin(angle)
    else:
        a, b = (_channel(part, 0.4 if ok else 125) for part in parts[1:])
    if ok:
        lms = [(light + 0.3963377774 * a + 0.2158037573 * b) ** 3,
               (light - 0.1055613458 * a - 0.0638541728 * b) ** 3,
               (light - 0.0894841775 * a - 1.2914855480 * b) ** 3]
        xyz = _matrix_product(((1.226879876, -0.557814994, 0.281391046),
                               (-0.040575745, 1.112286803, -0.071711058),
                               (-0.076372937, -0.421493332, 1.586924020)), lms)
        return _srgb_channels("xyz", xyz)
    fy = (light + 16) / 116
    xyz = [white * (f ** 3 if f > 6 / 29 else (116 * f - 16) / (24389 / 27))
           for f, white in zip((fy + a / 500, fy, fy - b / 200), (0.964295676, 1., 0.825104603))]
    return _srgb_channels("xyz-d50", xyz)


def _functional_color(name: str, inner: str) -> Color:
    if inner.lstrip(_ASCII_WHITESPACE).startswith("from"):
        raise ValueError
    if "(" in inner:
        words = _component_words(inner)
        for i, word in enumerate(words):
            if "(" not in word:
                continue
            result = _constant_math(word)
            if result is None or result[1] not in ("", "%", "deg"):
                raise ValueError
            words[i] = str(float(max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, result[0])))) + result[1]
        inner = " ".join(words)
    legacy = "," in inner
    if legacy:
        parts = [s.strip(_ASCII_WHITESPACE) for s in inner.split(",")]
        if name not in ("rgb", "rgba", "hsl", "hsla") or len(parts) not in (3, 4) or "none" in parts:
            raise ValueError
        alpha = _channel(parts.pop()) if len(parts) == 4 else 1.
    else:
        components = inner.split("/")
        if len(components) > 2:
            raise ValueError
        parts = _component_words(components[0])
        alpha = _channel(components[1].strip(_ASCII_WHITESPACE)) if len(components) == 2 else 1.
    space = parts.pop(0) if name == "color" and parts else ""
    if len(parts) != 3:
        raise ValueError
    if name == "color":
        rgb = _srgb_channels(space, [_channel(s) for s in parts])
    elif name in ("rgb", "rgba"):
        if legacy and len({s.endswith("%") for s in parts}) != 1:
            raise ValueError
        rgb = [_channel(s, 255.) / 255. for s in parts]
    elif name in ("hsl", "hsla", "hwb"):
        if legacy and not all(s.endswith("%") for s in parts[1:]):
            raise ValueError
        hue = _hue(parts[0])
        a, b = (_unit_interval(_channel(s, 100.) / 100.) for s in parts[1:])
        if name != "hwb":
            rgb = list(colorsys.hls_to_rgb(hue, b, a))
        elif a + b >= 1:
            rgb = [a / (a + b)] * 3
        else:
            rgb = [v * (1 - a - b) + a for v in colorsys.hls_to_rgb(hue, 0.5, 1.)]
    else:
        rgb = _lab_rgb(name, parts)
    r, g, b = (round(255 * _unit_interval(v)) for v in rgb)
    return r, g, b, _unit_interval(alpha)


def _parse_color(value: str) -> Color | None:
    """Parse a CSS colour to ``(r, g, b, alpha)``; None when not understood."""
    value = value.strip(_ASCII_WHITESPACE)
    if not value:
        return None
    if value == "transparent":
        return (0, 0, 0, 0.0)
    named = _NAMED_COLORS.get(value)
    if named is not None:
        return (*named, 1.0)
    if value[0] == "#":
        digits = value[1:]
        if not _HEX_RE.match(digits):
            return None
        if len(digits) in (3, 4):
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) == 6:
            return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), 1.0)
        if len(digits) == 8:
            return (
                int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16),
                int(digits[6:8], 16) / 255.0,
            )
        return None
    match = _FUNC_COLOR_RE.match(value)
    if match is None:
        return None
    try:
        return _functional_color(match.group(1), match.group(2))
    except ValueError:
        return None


def _colors_match(fg: Color, bg: Color) -> bool:
    return (
        (fg[0] - bg[0]) ** 2 + (fg[1] - bg[1]) ** 2 + (fg[2] - bg[2]) ** 2
    ) <= _MAX_COLOR_DISTANCE_SQUARED


def _background_color(value: str) -> Any:
    """Resolve a ``background``/``background-color`` value to a colour state."""
    if "url(" in value or "gradient" in value or "image(" in value:
        return _UNKNOWN
    if value in _INHERIT_KEYWORDS or value in ("none", "transparent", ""):
        return _NOCHANGE
    color = _parse_color(value)
    if color is None:
        saw_unknown = False
        for token in _component_words(value):
            if token == "currentcolor":
                return _CURRENT_COLOR
            color = _parse_color(token)
            if color is not None:
                break
            if "(" in token or token in _SYSTEM_COLORS:
                saw_unknown = True
        if color is None:
            return _UNKNOWN if saw_unknown else _NOCHANGE
    return _painted_background(color)


def _painted_background(color: Color) -> Any:
    if color[3] <= 0.0:
        return _NOCHANGE
    if color[3] < 1.0:
        return _UNKNOWN  # translucent: the composite colour is not knowable here
    return color


def _foreground_color(value: str) -> Any:
    if value in _INHERIT_KEYWORDS or value == "currentcolor" or not value:
        return _NOCHANGE
    if value == "initial":
        return None
    return _parse_color(value) or _UNKNOWN_TEXT


def _colors_may_hide(html: str) -> bool:
    """Stage 2 pre-check: could any declared colour pair hide text?"""
    foregrounds: set[Color] = set()
    backgrounds: set[Color] = set()
    for bg_prop, css_value, attr_name, quote, attr_value, after in _COLOR_DECL_RE.findall(html):
        if attr_name:
            # A legacy colour depends on the whole value (a whitespace-only
            # value is black), so a value seen only in part (inner or only
            # whitespace, empty quotes, a character reference, or cut at 64
            # characters) leaves the decision to the DOM walk.
            complete = after == quote if quote else after in _ATTR_VALUE_END
            if not attr_value or not complete:
                return True
            color = _parse_legacy_color(attr_value)
            if color is None:
                continue
            if attr_name.lower() == "bgcolor":
                backgrounds.add(color)
            else:
                foregrounds.add(color)
            continue
        if len(css_value) >= 200:
            return True
        value = _IMPORTANT_RE.sub("", css_value.lower()).strip(_ASCII_WHITESPACE)
        if "(" in value and (not value.endswith(")") or value.count("(") != value.count(")")):
            return True
        if bg_prop:
            for token in _component_words(value):
                color = _parse_color(token)
                if color is not None and color[3] > 0.0:
                    backgrounds.add(color)
        else:
            color = _parse_color(value)
            if color is None:
                continue
            if color[3] <= 0.05:
                return True
            foregrounds.add(color)
    if not foregrounds or not backgrounds:
        return False
    if len(foregrounds) * len(backgrounds) > _MAX_PRECHECK_COLOR_PAIRS:
        return True
    return any(_colors_match(fg, bg) for fg in foregrounds for bg in backgrounds)


def _css_unescape(match: re.Match[str]) -> str:
    if match.group(1):
        try:
            return chr(int(match.group(1), 16))
        except (ValueError, OverflowError):
            return ""
    return match.group(2)


def _css_tokens(css: str, *, runs: bool = False) -> Iterator[tuple[str, str]]:
    """Yield token kinds and original spelling. Strings and unquoted URLs are atomic.

    With ``runs``, tokens that only need copying come together as one "plain".
    """
    i = 0
    while i < len(css):
        if runs and (plain := _PLAIN_TOKENS.match(css, i)):
            yield "plain", plain.group()
            i = plain.end()
            continue
        match = _CSS_TOKEN.match(css, i)
        assert match is not None
        raw = kind = match.group()
        end = match.end()
        suffix = ""
        if raw == "/*":
            end = _comment_end(css, i)
            kind = "comment"
        elif raw[0] in _STRING_TAIL and len(raw) > 1:
            kind = "string"
        elif raw in _STRING_TAIL:
            tail = _STRING_TAIL[raw].match(css, end)
            assert tail is not None
            end = tail.end()
            if css.startswith(raw, end):
                end += 1
            elif end == len(css) or (end + 1 == len(css) and css[end] == "\\"):
                suffix = raw
                if end < len(css):
                    yield "string", css[i:end] + raw
                    return
            kind = "string"
        elif raw[0] in _ASCII_WHITESPACE:
            kind = "space"
        elif raw[0].isalnum() or raw[0] in "_-\\" or ord(raw[0]) >= 128:
            if raw != "-->":
                kind = "name"
            if css.startswith("(", end) and _CSS_ESCAPE_RE.sub(_css_unescape, raw).lower() == "url":
                j = end + 1
                while j < len(css) and css[j] in _ASCII_WHITESPACE:
                    j += 1
                if j == len(css) or css[j] not in _STRING_TAIL:
                    tail = _URL_TAIL.match(css, j)
                    assert tail is not None
                    end = tail.end()
                    if not tail.group(1):
                        if end < len(css):
                            yield "url", css[i:end] + "\ufffd)"
                            return
                        suffix = ")"
                    kind = "url"
        if kind == "name" and raw == "\\" and end == len(css):
            suffix = "fffd "
        yield kind, css[i:end] + suffix
        i = end


_CLOSER = {"(": ")", "[": "]", "{": "}"}


def _split_css(css: str, separator: str) -> list[str]:
    parts: list[str] = []
    stack: list[str] = []
    current: list[str] = []
    for kind, raw in _css_tokens(css, runs=True):
        if kind == separator and not stack:
            parts.append("".join(current))
            current.clear()
            continue
        if kind in _CLOSER:
            stack.append(_CLOSER[kind])
        elif stack and kind == stack[-1]:
            stack.pop()
        current.append(" " if kind == "comment" else raw)
    if separator == ";":
        current.extend(reversed(stack))
    parts.append("".join(current))
    return parts


def _ascii_lower(text: str) -> str:
    """CSS compares ASCII letters without case; str.lower() also turns U+212A into "k"."""
    return text.lower() if text.isascii() else re.sub("[A-Z]+", lambda match: match.group().lower(), text)


def _decode_css_names(value: str) -> str:
    """Preserve syntactic escapes when serializing a name for the property parsers."""
    pieces = []
    after_hash = False
    for kind, raw in _css_tokens(value):
        if kind == "name" and "\\" in raw:
            number = _INITIAL_NUMBER.match(raw)
            if after_hash:
                decoded = _CSS_ESCAPE_RE.sub(_css_unescape, raw)
                if re.fullmatch(r"[\w-]+", decoded):
                    raw = decoded
            elif number:
                unit = _ascii_lower(_CSS_ESCAPE_RE.sub(_css_unescape, raw[number.end():]))
                if unit in _LENGTH_UNITS or unit in _ANGLE_UNITS:
                    raw = number.group() + unit
            else:
                decoded = _CSS_ESCAPE_RE.sub(_css_unescape, raw)
                if re.fullmatch(r"-?[_a-z][\w-]*", decoded, re.I):
                    raw = decoded
        elif kind == "url":
            raw = "url(" + raw.partition("(")[2]
        pieces.append(raw)
        after_hash = kind == "#"
    return _ascii_lower("".join(pieces))


def _split_declarations(style: str) -> list[str]:
    if not any(ch in style for ch in "([{'\"\\/"):
        return style.split(";")
    return _split_css(style, ";")


def _is_zero(value: str) -> bool:
    match = _CSS_DIMENSION_RE.fullmatch(value)
    if match is not None:
        return _zero_mantissa(match.group(1))
    return all((r := _constant_math(value, em=16., percent=base)) is not None and r[1] == "px" and r[0] <= 0
               for base in (0., 1e6))


def _number_unit(token: str) -> tuple[float, str] | None:
    match = _CSS_DIMENSION_RE.fullmatch(token)
    if match is not None:
        return _clamped_length(match.group(1)), match.group(2)
    computed = _constant_math(token)
    if computed is None:
        return None
    value, unit = computed
    return float(max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, value))), unit


def _font_size_state(value: str) -> tuple[str, float] | _ParentMath | Literal[False] | None:
    """``("px", n)``: n pixels. ``("rel", f)``: f times the parent. False: not computed. None: inherits."""
    if value in _INHERIT_KEYWORDS or not value:
        return None
    if value in ("larger", "smaller"):
        return ("rel", 1.2 if value == "larger" else 1 / 1.2)
    if "(" in value:
        computed = _constant_math(value, relative=True)
        if computed is None:
            return False
        if isinstance(computed, _ParentMath):
            return computed
        n, unit = computed
        parsed = (float(max(0, min(n, _MAX_CSS_LENGTH))), unit)
    else:
        parsed = _number_unit(value)
    if parsed is None:
        return False  # keyword sizes, calc(), var(), initial: assume visible
    number, unit = parsed
    if number == 0:
        return ("px", 0.0)
    if number < 0:
        return ("px", 0.0) if "(" in value else None
    relative = _RELATIVE_FONT_UNIT_FACTOR.get(unit)
    if relative is not None:
        return ("rel", number * relative)  # resolved against the parent in the walk
    if unit in _VIEWPORT_PX:
        size = number * _VIEWPORT_PX[unit]
        return ("px", size) if size <= _MAX_TINY_FONT_PX else False
    pixels = _ABSOLUTE_FONT_UNIT_PX.get(unit)
    if pixels is not None:
        return ("px", number * pixels)
    return False


def _coord_le(a: float, a_unit: str, b: float, b_unit: str) -> bool:
    """Return True iff length ``a`` is guaranteed <= length ``b``."""
    if a == 0:
        return b >= 0
    if b == 0:
        return a <= 0
    return a_unit == b_unit and a <= b


def _clip_rect_hidden(value: str) -> bool:
    arguments = value[5:-1] if value.startswith("rect(") and value.endswith(")") else None
    if arguments is None:
        return False
    tokens = [part.strip(_ASCII_WHITESPACE) for part in _split_arguments(arguments)]
    if len(tokens) == 1:
        tokens = _value_components(arguments.strip(_ASCII_WHITESPACE)) or []
    if len(tokens) != 4:
        return False
    coords: list[tuple[float, str]] = []
    for token in tokens:
        parsed = _number_unit(token)
        if parsed is None:
            return False
        coords.append(parsed)
    (top, top_u), (right, right_u), (bottom, bottom_u), (left, left_u) = coords
    return _coord_le(right, right_u, left, left_u) or _coord_le(bottom, bottom_u, top, top_u)


def _clip_path_hidden(value: str) -> bool:
    parts = _value_components(value) or []
    arguments = next((p[6:-1] for p in parts if p.startswith("inset(") and p.endswith(")")), None)
    if arguments is None:
        return False
    tokens = _value_components(arguments) or []
    if "round" in tokens:
        tokens = tokens[:tokens.index("round")]
    if not 1 <= len(tokens) <= 4:
        return False
    numbers = []
    for token in tokens:
        parsed = _number_unit(token)
        if parsed is None or (parsed[1] != "%" and parsed[0] != 0):
            return False
        numbers.append(parsed[0])
    top = numbers[0]
    right = numbers[1] if len(numbers) > 1 else top
    bottom = numbers[2] if len(numbers) > 2 else top
    left = numbers[3] if len(numbers) > 3 else right
    return top + bottom >= 100 or left + right >= 100


def _offset_math(value: str) -> float:
    values = [_constant_math(value, em=16., percent=base) for base in (0., 1e6)]
    return max(float(max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, r[0]))) if r and r[1] == "px" else 0.
               for r in values)


def _offscreen_indent(value: str) -> bool:
    lengths = [v for v in (_value_components(value) or []) if v not in ("hanging", "each-line")]
    if lengths and "(" in lengths[0]:
        return _offset_math(lengths[0]) <= _OFFSCREEN_PX
    parsed = _number_unit(lengths[0]) if lengths else None
    if parsed is None:
        return False
    number, unit = parsed
    if unit in ("px", "pt", ""):
        return number <= -1000
    if unit in ("em", "rem"):
        return number <= -100
    return False


def _zero_mantissa(number: str) -> bool:
    """Whether a CSS number is exactly zero: its mantissa holds only zero digits.

    Read from the text, so a tiny nonzero number (``1e-400``) never counts as
    zero although it underflows a float.
    """
    return not number.partition("e")[0].strip("+-.0")


def _clamped_length(number: str) -> float:
    return max(min(float(number), _MAX_CSS_LENGTH), -_MAX_CSS_LENGTH)


def _value_components(value: str) -> list[str] | None:
    """Split a value at top-level CSS whitespace and token ends; a function call stays whole.

    A call left open at the end is closed there, as CSS closes it. Returns
    None for an unmatched ``)``, which no property accepts.
    """
    components: list[str] = []
    depth = 0
    start = 0
    for match in _VALUE_BREAK_RE.finditer(value):
        char = value[match.start()]
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                return None
            depth -= 1
            if not depth:
                components.append(value[start:match.end()])
                start = match.end()
        elif not depth:
            components.extend(_joined_tokens(value[start:match.end() if char == "%" else match.start()]))
            start = match.end()
    if depth:
        components.append(value[start:] + ")" * depth)
    else:
        components.extend(_joined_tokens(value[start:]))
    return components


def _split_arguments(text: str) -> list[str]:
    """Split function arguments at top-level commas."""
    if "(" not in text:
        return text.split(",")
    parts: list[str] = []
    depth = 0
    start = 0
    for match in _COMMA_OR_PAREN_RE.finditer(text):
        char = match.group()
        if char == "(":
            depth += 1
        elif char == ")":
            if depth:
                depth -= 1
        elif not depth:
            parts.append(text[start:match.start()])
            start = match.end()
    parts.append(text[start:])
    return parts


def _substituted(value: str) -> bool:
    """A balanced value using var()/env(): valid at parse time, its result unknown here."""
    found = False
    for call in _SUBSTITUTION_RE.finditer(value):
        found = True
        pattern = _VAR_ARGUMENT if call.group().startswith("var") else _ENV_ARGUMENT
        if not pattern.match(value, call.end()):
            return False
    return found and _value_components(value) is not None


def _valid_unresolved(value: str, *, kind: str | None = None) -> bool:
    """A value CSS accepts but this module does not compute: var()/env(), or one math call."""
    if "(" not in value:
        return False
    components = _value_components(value)
    if components is None:
        return False
    if _substituted(value):
        return True
    return len(components) == 1 and _math_call(components[0], kind=kind)


# Arithmetic stays rational until a transcendental function requires a float.
_Quantity = tuple[Fraction | float, str]


def _math_literal(value: str, em: float | None, percent: float | None, relative: bool) -> _Quantity:
    if value in ("nan", "infinity", "-infinity"):
        return float(value), ""
    if value in ("pi", "e"):
        return Fraction.from_float(math.pi if value == "pi" else math.e), ""
    match = _CSS_DIMENSION_RE.fullmatch(value)
    if match is None:
        raise ValueError
    number, unit = match.groups()
    mantissa, _, exponent = number.partition("e")
    exp = exponent.lstrip("+-0")
    if len(mantissa) > 600 or len(exp) > 3 or int(exp or "0") > 600:
        n = Fraction(_clamped_length(number))
    else:
        if exponent:
            number = mantissa + "e" + ("-" if exponent.startswith("-") else "") + (exp or "0")
        n = Fraction(number)
    if unit in ("x", "dppx", "dpi", "dpcm"):
        return n * {"x": 1, "dppx": 1, "dpi": 1/96, "dpcm": 2.54/96}[unit], "dppx"
    if unit == "%" and percent is not None:
        return n * Fraction(percent) / 100, "px"
    if unit in _VIEWPORT_PX:
        return n * Fraction(str(_VIEWPORT_PX[unit])), "px"
    if unit in _ABSOLUTE_FONT_UNIT_PX and unit:
        return n * Fraction(str(_ABSOLUTE_FONT_UNIT_PX[unit])), "px"
    if unit in _RELATIVE_FONT_UNIT_FACTOR and (unit != "%" or relative):
        factor = n * Fraction(str(_RELATIVE_FONT_UNIT_FACTOR[unit]))
        return (factor, "em") if em is None else (factor * Fraction(em), "px")
    if unit in _ANGLE_UNITS:
        factor = {"deg": 1, "turn": 360, "grad": 0.9, "rad": 180 / math.pi}[unit]
        return n * Fraction(str(factor)), "deg"
    if unit not in ("", "%"):
        raise ValueError
    return n, unit


def _math_apply(name: str, args: list[_Quantity], strategy: str) -> _Quantity:
    x, unit = args[0]
    if name in ("+", "-", "*", "/"):
        y, other = args[1]
        if name in ("+", "-") and unit == other:
            return (x + y if name == "+" else x - y), unit
        if name == "*" and (not unit or not other):
            return x * y, unit or other
        if name == "/" and (not other or unit == other):
            result = x / y if y else (math.copysign(math.inf, x) if x else math.nan)
            return result, "" if unit == other else unit
        raise ValueError
    if name == "clamp" and len(args) == 3:
        mid, unit = args[1]
        if unit == "none" or any(u not in (unit, "none") for _, u in args):
            raise ValueError
        lo, hi = args[0], args[2]
        return max(lo[0] if lo[1] != "none" else -math.inf,
                   min(mid, hi[0] if hi[1] != "none" else math.inf)), unit
    if any(u != unit for _, u in args):
        raise ValueError
    values = [v for v, _ in args]
    if name in ("calc", "-webkit-calc", "") and len(args) == 1:
        return x, unit
    if name in ("min", "max", "hypot"):
        if any(isinstance(v, float) and math.isnan(v) for v in values):
            return math.nan, unit
        if name == "hypot":
            if len(values) <= 4 and all(isinstance(v, Fraction) for v in values):
                squared = sum((v*v for v in values), Fraction())
                if isinstance(squared, Fraction):
                    a, b = math.isqrt(squared.numerator), math.isqrt(squared.denominator)
                    if a*a == squared.numerator and b*b == squared.denominator:
                        return Fraction(a, b), unit
            return math.hypot(*values), unit
        return (min(values) if name == "min" else max(values)), unit
    if name == "round" and len(args) == 1 and not unit:
        args.append((_ONE, ""))
        values.append(_ONE)
    if name in ("mod", "rem", "round") and len(args) == 2:
        step = values[1]
        if name == "round":
            step = abs(step)
        if not step or any(isinstance(v, float) and math.isnan(v) for v in values):
            return math.nan, unit
        if name == "mod":
            return x % step, unit
        q = x / step
        if name == "rem":
            return x - int(q) * step, unit
        rounding = {"to-zero": int, "up": math.ceil, "down": math.floor, "nearest": math.floor}[strategy]
        return rounding(q + (Fraction(1, 2) if strategy == "nearest" else 0)) * step, unit
    if name in ("sin", "cos", "tan") and len(args) == 1 and unit in ("", "deg"):
        return getattr(math, name)(math.radians(x) if unit else x), ""
    if name == "atan2" and len(args) == 2:
        return math.degrees(math.atan2(*values)), "deg"
    if name == "abs" and len(args) == 1:
        return abs(x), unit
    if name == "sign" and len(args) == 1:
        return Fraction((x > 0) - (x < 0)), ""
    if unit:
        raise ValueError
    if name in ("asin", "acos", "atan") and len(args) == 1:
        return math.degrees(getattr(math, name)(x)), "deg"
    if ((name in ("sqrt", "exp") and len(args) == 1) or (name == "log" and len(args) <= 2)
            or (name == "pow" and len(args) == 2)):
        try:
            return getattr(math, name)(*values), ""
        except ValueError:
            return math.nan, ""
        except OverflowError:
            return math.inf, ""
    raise ValueError


class _ParentMath:
    """Font-size math that depends on the parent's size, parsed once for all elements."""

    def __init__(self, steps: list[tuple]) -> None:
        # Constants become floats; an exact one beyond the float range is clamped.
        self.steps = [
            step if len(step) == 3 or isinstance(step[0], float)
            else (float(max(-_MAX_MATH_FLOAT, min(_MAX_MATH_FLOAT, step[0]))), step[1])
            for step in steps
        ]
        self.sizes: dict[float, float] = {}

    def pixels(self, parent: float) -> float:
        """The size under a parent of ``parent`` pixels; infinite when it is not computed."""
        if parent not in self.sizes:
            stack: list[_Quantity] = []
            try:
                for step in self.steps:
                    if len(step) == 3:
                        name, count, strategy = step
                        args = stack[-count:]
                        del stack[-count:]
                        stack.append(_math_apply(name, args, strategy))
                    else:
                        stack.append((step[0] * parent, "px") if step[1] == "em" else step)
                size = stack[0][0]
                self.sizes[parent] = 0.0 if math.isnan(size) else float(max(0.0, min(size, _MAX_CSS_LENGTH)))
            except (ValueError, ArithmeticError):
                self.sizes[parent] = math.inf
        return self.sizes[parent]


_MAX_MATH_FLOAT = 1e300
_MATH_TOKEN = re.compile(rf"[ \r\n\t\f]++|{_CSS_NUMBER}(?:[a-z]++|%)?|[-a-z][-a-z0-9]*|.", re.DOTALL)


def _constant_math(value: str, *, em: float | None = None, percent: float | None = None,
                   relative: bool = False, angle_percent: bool = False) -> Any:
    """Evaluate one component with a shared token cursor and CSS operator precedence.

    Returns a quantity, or None. With ``relative``, math that needs the parent's
    size comes back as a _ParentMath, or None when it has too many steps.
    """
    if value.partition("(")[0] not in _MATH_FUNCTIONS:
        return None
    tokens = iter(_MATH_TOKEN.finditer(value))
    token = ""
    place: Any = None
    literals: dict[str, _Quantity] = {}  # a long value repeats its numbers

    def advance() -> None:
        nonlocal token, place
        for place in tokens:
            token = place.group()
            if token[0] not in _ASCII_WHITESPACE:
                return
        token = ""

    def apply(name: str, args: list[Any], strategy: str = "") -> Any:
        if not relative:
            return _math_apply(name, args, strategy)
        units = {unit for _, unit in args}
        if "steps" not in units:
            try:
                return _math_apply(name, args, strategy)
            except ValueError:
                if "em" not in units:
                    raise
        # Postfix order: the operands' steps, then the operation.
        steps = []
        for i, arg in enumerate(args):
            part = arg[0] if arg[1] == "steps" else [arg]
            if i:
                steps.extend(part)
            else:
                steps = part
        steps.append((name, len(args), strategy))
        if len(steps) > _MAX_PARENT_MATH_STEPS:
            raise ValueError
        return steps, "steps"

    def expr(depth: int, precedence: int = 1) -> Any:
        if depth > 100:
            raise ValueError
        atom, atom_place = token, place
        advance()
        if atom == "(" or (atom in _MATH_FUNCTIONS and token == "(" and atom_place.end() == place.start()):
            name = "" if atom == "(" else atom
            if name:
                advance()
            strategy = "nearest"
            if name == "round" and token in _ROUND_STRATEGIES:
                strategy = token
                advance()
                if token != ",":
                    raise ValueError
                advance()
            args = []
            while True:
                if name == "clamp" and token == "none":
                    args.append((_ZERO, "none"))
                    advance()
                else:
                    args.append(expr(depth + 1))
                if token != ",":
                    break
                advance()
            if token != ")":
                raise ValueError
            advance()
            lhs = apply(name, args, strategy)
        else:
            if atom not in literals:
                literals[atom] = _math_literal(atom, em, percent, relative)
            lhs = literals[atom]
            if angle_percent and lhs[1] == "%":
                lhs = lhs[0] * Fraction(18, 5), "deg"
        while token in ("+", "-", "*", "/"):
            op = token
            priority = 1 if op in ("+", "-") else 2
            if priority < precedence:
                break
            if priority == 1 and (value[place.start()-1] not in _ASCII_WHITESPACE or
                                  value[place.end():place.end()+1] not in tuple(_ASCII_WHITESPACE)):
                raise ValueError
            advance()
            lhs = apply(op, [lhs, expr(depth, priority + 1)])
            n = lhs[0]
            if isinstance(n, Fraction) and max(n.numerator.bit_length(), n.denominator.bit_length()) > 4096:
                raise ValueError
        return lhs

    try:
        advance()
        n, unit = expr(0, 3)
        if token:
            return None
        if unit == "steps":
            return _ParentMath(n)
        return (Fraction() if isinstance(n, float) and math.isnan(n) else n), unit
    except (ValueError, ArithmeticError):
        return None


def _math_call(token: str, *, kind: str | None = None) -> bool:
    result = _constant_math(token, em=16., percent=100. if kind in (None, "length-percentage") else None)
    if result is None:
        return False
    return kind is None or result[1] in {
        "length": ("px",), "length-percentage": ("px", "%"), "number": ("",),
        "number-percentage": ("", "%"), "percentage": ("%",), "resolution": ("dppx",), "angle": ("deg",),
    }[kind]


def _exact_opacity_number(number: str, *, percent: bool) -> Fraction:
    """A CSS opacity number clamped to [0, 1] (or [0, 100] for %) as a Fraction.

    Exact up to ``_OPACITY_DIGITS`` significant digits; a longer number is
    rounded up. Work is linear in the length of the text, whatever its digit
    or exponent length.
    """
    mantissa, sep, exponent = number.partition("e")
    if _zero_mantissa(mantissa) or mantissa.startswith("-"):
        return _ZERO
    limit = Fraction(100) if percent else _ONE
    # Strictly positive and far below _MAX_LOW_OPACITY (0.05) without huge denominators.
    tiny = Fraction(1, 10**50)
    exp = 0
    if sep:
        negative = exponent.startswith("-")
        exp_digits = exponent.lstrip("+-").lstrip("0")
        if len(exp_digits) > 9:
            # Beyond any digit count a message can hold: CSS clamps a huge
            # number to the limit, and a huge negative exponent leaves a tiny one.
            return tiny if negative else limit
        exp = -int(exp_digits or "0") if negative else int(exp_digits or "0")
    whole, _, fraction = mantissa.lstrip("+").partition(".")
    digits = (whole + fraction).lstrip("0")
    # value == int(digits) * 10**scale; it has ``magnitude`` digits before the point.
    scale = exp - len(fraction)
    magnitude = len(digits) + scale
    if magnitude > 3:
        return limit  # at least 1000
    if magnitude < -50:
        return tiny
    if len(digits) > _OPACITY_DIGITS:
        rest = digits[_OPACITY_DIGITS:]
        scale += len(rest)
        significant = int(digits[:_OPACITY_DIGITS]) + (1 if rest.strip("0") else 0)
    else:
        significant = int(digits)
    value = Fraction(significant * 10**scale) if scale >= 0 else Fraction(significant, 10**-scale)
    return limit if value >= limit else value


def _opacity_value(value: str) -> Any:
    """Own opacity as an exact Fraction in [0, 1].

    _INHERIT for ``inherit``; None for other keywords and values not computed
    here (math functions, var()); _INVALID when CSS drops the declaration.
    """
    if value == "inherit":
        return _INHERIT
    if value in _INHERIT_KEYWORDS or value == "initial":
        return None  # unset, revert, initial: opacity is not inherited, so 1
    match = _CSS_DIMENSION_RE.match(value)
    if match is None:
        if not _valid_unresolved(value, kind="number-percentage"):
            return _INVALID
        computed = _constant_math(value, em=16.)
        if computed is None or computed[1] not in ("", "%"):
            return None
        n = computed[0] / 100 if computed[1] else computed[0]
        return Fraction(max(_ZERO, min(_ONE, n)))
    unit = match.group(2)
    if unit not in ("", "%"):
        return _INVALID
    number = _exact_opacity_number(match.group(1), percent=bool(unit))
    return number / 100 if unit else number


def _position_value(value: str) -> Any:
    if value in _POSITION_KEYWORDS:
        return value if value in ("absolute", "fixed") else None
    if value in _INHERIT_KEYWORDS or value == "initial" or _substituted(value):
        return None
    return _INVALID


def _offset_value(value: str) -> Any:
    """``left``/``top`` in px; 0.0 for any valid value whose length is not absolute."""
    if value in _INHERIT_KEYWORDS or value in ("auto", "initial"):
        return 0.0
    match = _CSS_DIMENSION_RE.match(value)
    if match is None:
        if not _valid_unresolved(value, kind="length-percentage"):
            return _INVALID
        return _offset_math(value)
    number, unit = match.groups()
    if not unit:
        # Only a unitless zero is a <length>; ``left: -1000`` is dropped.
        return 0.0 if _zero_mantissa(number) else _INVALID
    pixels = _OFFSET_UNIT_PX.get(unit)
    if pixels is not None:
        return _clamped_length(number) * pixels
    if unit == "%" or unit in _LENGTH_UNITS:
        return 0.0
    return _INVALID


def _display_value(value: str) -> Any:
    """A valid display, space-normalised; _INHERIT for inherit; None for default; _INVALID when dropped."""
    if value == "inherit":
        return _INHERIT
    if value in ("initial", "unset"):
        return "inline"  # display is not inherited: its initial value
    if value in _INHERIT_KEYWORDS:
        return None  # revert, revert-layer: approximated by the element's default
    tokens = _component_words(value)
    if len(tokens) == 1:
        if value in _DISPLAY_KEYWORDS:
            return value
    elif tokens and len(tokens) <= 3 and len(set(tokens)) == len(tokens):
        outside = [token for token in tokens if token in _DISPLAY_OUTSIDE]
        inside = [token for token in tokens if token in _DISPLAY_INSIDE]
        list_item = "list-item" in tokens
        if len(outside) <= 1 and len(inside) <= 1 and len(outside) + len(inside) + list_item == len(tokens):
            if list_item:
                if not inside or inside[0] in ("flow", "flow-root"):
                    return " ".join(tokens)
            elif len(tokens) == 2 and outside and inside:
                return " ".join(tokens)
    return None if _substituted(value) else _INVALID


def _float_value(value: str) -> Any:
    if value in _FLOAT_SIDES:
        return True
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS or _substituted(value):
        return False
    return _INVALID


def _plain_or_math(token: str) -> bool:
    """A token that is no call, or a syntactically valid math call."""
    return "(" not in token or _math_call(token)


def _is_number(token: str) -> bool:
    if "(" in token:
        return _math_call(token, kind="number")
    match = _CSS_DIMENSION_RE.match(token)
    return match is not None and not match.group(2)


def _is_length(token: str, *, percentage: bool) -> bool:
    if "(" in token:
        return _math_call(token, kind="length-percentage" if percentage else "length")
    match = _CSS_DIMENSION_RE.match(token)
    if match is None:
        return False
    number, unit = match.groups()
    return unit in _LENGTH_UNITS or (percentage and unit == "%") or (not unit and _zero_mantissa(number))


def _is_angle(token: str, *, unitless_zero: bool = True) -> bool:
    """An <angle>; transform functions also take a bare 0, the ``rotate`` property does not."""
    if "(" in token:
        return "%" not in token and _math_call(token, kind="angle")
    match = _CSS_DIMENSION_RE.match(token)
    if match is None:
        return False
    number, unit = match.groups()
    return unit in _ANGLE_UNITS or (unitless_zero and not unit and _zero_mantissa(number))


def _scale_argument(token: str) -> tuple[bool, bool]:
    """``(valid, exactly zero)`` for a scale factor: a number or a percentage."""
    if "(" in token:
        computed = _constant_math(token, em=16.)
        valid = computed is not None and computed[1] in ("", "%")
        return valid, bool(valid and computed and computed[0] == 0)
    match = _CSS_DIMENSION_RE.match(token)
    if match is None or match.group(2) not in ("", "%"):
        return False, False
    return True, _zero_mantissa(match.group(1))


def _call_arguments_list(inner: str) -> list[str] | None:
    """Arguments of one transform function, each a single token or math call."""
    arguments: list[str] = []
    for part in _split_arguments(inner):
        components = _value_components(part)
        if components is None or len(components) != 1 or not _plain_or_math(components[0]):
            return None
        arguments.append(components[0])
    return arguments


def _transform_function(name: str, args: list[str]) -> tuple[bool, bool]:
    """``(valid, collapses x or y to zero)`` for one transform function."""
    count = len(args)
    if name in ("scale", "scalex", "scaley", "scalez", "scale3d"):
        parsed = [_scale_argument(arg) for arg in args]
        if not all(valid for valid, _zero in parsed):
            return False, False
        zeros = [zero for _valid, zero in parsed]
        if name == "scale" and count in (1, 2):
            return True, zeros[0] or zeros[-1]
        if name == "scale3d" and count == 3:
            return True, zeros[0] or zeros[1]
        if name in ("scalex", "scaley", "scalez") and count == 1:
            return True, name != "scalez" and zeros[0]
        return False, False
    if name == "translate":
        valid = count in (1, 2) and all(_is_length(arg, percentage=True) for arg in args)
    elif name in ("translatex", "translatey"):
        valid = count == 1 and _is_length(args[0], percentage=True)
    elif name == "translatez":
        valid = count == 1 and _is_length(args[0], percentage=False)
    elif name == "translate3d":
        valid = (
            count == 3
            and _is_length(args[0], percentage=True)
            and _is_length(args[1], percentage=True)
            and _is_length(args[2], percentage=False)
        )
    elif name in ("rotate", "rotatex", "rotatey", "rotatez", "skewx", "skewy"):
        valid = count == 1 and _is_angle(args[0])
    elif name == "skew":
        valid = count in (1, 2) and all(_is_angle(arg) for arg in args)
    elif name == "rotate3d":
        valid = count == 4 and all(_is_number(arg) for arg in args[:3]) and _is_angle(args[3])
    elif name in ("matrix", "matrix3d"):
        valid = count == (6 if name == "matrix" else 16) and all(_is_number(arg) for arg in args)
    elif name == "perspective":
        valid = count == 1 and (args[0] == "none" or (
            _is_length(args[0], percentage=False) and not args[0].startswith("-")
        ))
    else:
        valid = False
    return valid, False


def _transform_value(value: str) -> Any:
    """``(applies, scale_zero)``; None for ``none`` or unresolved var()/env(); _INVALID for a dropped list.

    The whole list is tokenized with balanced parentheses and every function
    is checked, so one invalid function drops the list even after a nested
    call, and an exact zero scale is kept beside a valid ``calc()``.
    A declaration using ``var()``/``env()`` is accepted at parse time (so it
    overrides earlier declarations), but its computed value is unknown (it may
    compute to ``none`` if a variable is undefined), so it never triggers
    removal or fixed-child containment.
    """
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS:
        return None
    components = _value_components(value)
    if not components:
        return _INVALID
    if _substituted(value):
        return None
    collapses = False
    for component in components:
        paren = component.find("(")
        name = component[:paren] if paren > 0 else ""
        args = _call_arguments_list(component[paren + 1:-1]) if name else None
        valid, zero = _transform_function(name, args) if args is not None else (False, False)
        if not valid:
            return _INVALID
        collapses = collapses or zero
    return True, collapses


def _scale_value(value: str) -> Any:
    """The standalone ``scale`` property, as ``_transform_value``."""
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS:
        return None
    components = _value_components(value)
    if not components:
        return _INVALID
    if _substituted(value):
        return None
    factors = []
    for component in components:
        if "(" in component:
            factors.append(component)
            continue
        end = 0
        for match in _SCALE_FACTOR.finditer(component):
            if match.start() != end or len(factors) == 3:
                return _INVALID
            factors.append(match.group())
            end = match.end()
        if end != len(component):
            return _INVALID
    if len(factors) > 3:
        return _INVALID
    parsed = [_scale_argument(component) for component in factors]
    if not parsed or not all(valid for valid, _zero in parsed):
        return _INVALID
    return True, any(zero for _, zero in parsed[:2])


def _rotate_value(value: str) -> Any:
    """``rotate``: none | <angle> | [x | y | z | <number>{3}] && <angle>."""
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS:
        return None
    components = _value_components(value)
    if not components:
        return _INVALID
    if _substituted(value):
        return None
    count = len(components)
    first, last = components[0], components[-1]
    if count == 1:
        valid = _is_angle(first, unitless_zero=False)
    elif count == 2:
        valid = (_is_angle(first, unitless_zero=False) and last in ("x", "y", "z")) or (
            first in ("x", "y", "z") and _is_angle(last, unitless_zero=False)
        )
    elif count == 4:
        valid = (_is_angle(first, unitless_zero=False) and all(map(_is_number, components[1:]))) or (
            all(map(_is_number, components[:3])) and _is_angle(last, unitless_zero=False)
        )
    else:
        valid = False
    return (True, False) if valid else _INVALID


def _translate_value(value: str) -> Any:
    """``translate``: none | <length-percentage> [<length-percentage> <length>?]?."""
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS:
        return None
    components = _value_components(value)
    if not components:
        return _INVALID
    if _substituted(value):
        return None
    if len(components) > 3:
        return _INVALID
    valid = all(
        _is_length(component, percentage=index < 2) for index, component in enumerate(components)
    )
    return (True, False) if valid else _INVALID


_FONT_SIZES = frozenset("-webkit-xxx-large xx-small x-small small medium large x-large xx-large xxx-large math larger smaller".split())
_SYSTEM_FONTS = frozenset("caption icon menu message-box small-caption status-bar".split())
_GENERIC_FAMILIES = frozenset("serif sans-serif monospace cursive fantasy system-ui math -webkit-body".split())
_IDENT_START = rf"(?:[a-z_\x80-\U0010ffff]|{_ESCAPE})"
_FAMILY_IDENT = re.compile(rf"(?:--|-?{_IDENT_START})(?:[\w\-\x80-\U0010ffff]++|{_ESCAPE})*+", re.I)
_FONT_PREFIXES = (
    {"italic", "oblique"}, {"small-caps"}, {"bold", "bolder", "lighter"},
    set("ultra-condensed extra-condensed condensed semi-condensed semi-expanded expanded extra-expanded ultra-expanded".split()),
)
_OVERFLOW_VALUES = {"visible", "hidden", "clip", "scroll", "auto", "overlay"}
_SYSTEM_COLORS = frozenset(
    "-webkit-link -webkit-activelink accentcolor accentcolortext activetext buttonborder buttonface buttontext canvas canvastext field "
    "fieldtext graytext highlight highlighttext linktext mark marktext selecteditem selecteditemtext "
    "visitedtext activeborder activecaption appworkspace background buttonhighlight buttonshadow captiontext "
    "inactiveborder inactivecaption inactivecaptiontext infobackground infotext menu menutext scrollbar "
    "threeddarkshadow threedface threedhighlight threedlightshadow threedshadow window windowframe windowtext".split()
)


def _nonnegative_size(value: str) -> bool:
    if not _is_length(value, percentage=True):
        return False
    match = _CSS_DIMENSION_RE.fullmatch(value)
    return match is None or not value.startswith("-") or _zero_mantissa(match.group(1))


def _valid_font_size(value: str, *, quirks: bool = False) -> bool:
    if value in _FONT_SIZES or _nonnegative_size(value):
        return True
    return quirks and _CSS_DIMENSION_RE.fullmatch(value) is not None and _is_number(value) and 0 <= float(value) <= 2


def _font_size_component(value: str) -> str | None:
    # Slash and comma delimit components only outside family strings and functions.
    value = _ascii_lower(value)
    words = _component_words(_decode_css_names(value) if "\\" in value else value)
    seen: set[int] = set()
    normal = 0
    for i, word in enumerate(words):
        if i and words[i - 1] == "oblique" and _is_angle(word, unitless_zero=False):
            if "(" not in word and abs(_math_literal(word, None, None, False)[0]) > 90:
                return None
            continue
        if word == "normal":
            normal += 1
        elif _is_number(word) and ("(" in word or 1 <= float(word) <= 1000):
            if 2 in seen:
                return None
            seen.add(2)
        elif _valid_font_size(word):
            family = words[i + 1:]
            if family and family[0] == "/":
                if len(family) < 3:
                    return None
                height = family[1]
                if height != "normal" and not (_nonnegative_size(height) or
                        (_is_number(height) and not height.startswith("-"))):
                    return None
                family = family[2:]
            item: list[str] = []
            for token in [*family, ","]:
                if token != ",":
                    item.append(token)
                    continue
                if not item:
                    return None
                first = item[0]
                if first[0] in _STRING_TAIL:
                    if len(item) != 1 or not _one_string(first):
                        return None
                else:
                    if not all(_FAMILY_IDENT.fullmatch(w) for w in item):
                        return None
                    first = _ascii_lower(_CSS_ESCAPE_RE.sub(_css_unescape, first))
                    if len(item) > 1 and first in _GENERIC_FAMILIES:
                        return None
                    if len(item) == 1 and first in (*_INHERIT_KEYWORDS, "initial", "default", "revert-rule"):
                        return None
                item.clear()
            return word
        else:
            group = next((i for i, options in enumerate(_FONT_PREFIXES) if word in options), None)
            if group is None or group in seen:
                return None
            seen.add(group)
        if normal + len(seen) > 4:
            return None
    return None


def _nonempty_arguments(inner: str) -> bool:
    stack = []
    content = False
    for kind, _ in _css_tokens(inner):
        if kind in _CLOSER:
            stack.append(_CLOSER[kind])
        elif kind in (")", "]", "}") and (not stack or stack.pop() != kind):
            return False
        content |= kind not in ("space", "comment")
    return content and not stack


def _one_string(value: str) -> bool:
    return bool(value and value[0] in _STRING_TAIL and
                _STRING_TAIL[value[0]].fullmatch(value, 1, len(value) - 1) and value[-1] == value[0])


# A number with its unit or "%", a hash, or a name.
_JOINED_TOKEN = re.compile(rf"{_CSS_NUMBER}(?:%|{_FAMILY_IDENT.pattern})?+|#?{_NAME}")


def _joined_tokens(text: str) -> list[str]:
    """The tokens of text without white space or strings: "0+5px" holds two, "0px-5px" one. A call stays whole."""
    if "(" in text:
        return [text]
    tokens = _JOINED_TOKEN.findall(text)
    return tokens if sum(map(len, tokens)) == len(text) else [text]


def _component_words(value: str) -> list[str]:
    """Components, commas and slashes of a value. A component ends where its token ends."""
    words: list[str] = []
    current: list[str] = []
    depth = 0
    for kind, raw in _css_tokens(value):
        if not depth and kind in ("space", ",", "/", "string", "url"):
            words.extend(_joined_tokens("".join(current)))
            current.clear()
            if kind != "space":
                words.append(raw)
        else:
            current.append(raw)
            depth += (kind == "(") - (kind == ")")
            if not depth and kind in (")", "%"):
                words.extend(_joined_tokens("".join(current)))
                current.clear()
    words.extend(_joined_tokens("".join(current)))
    return words


_COLOR_CALLS = frozenset("rgb rgba hsl hsla hwb lab lch oklab oklch color color-mix light-dark contrast-color alpha".split())


def _valid_color(value: str) -> bool:
    if value.count("(") < 2 or value.partition("(")[0] not in _COLOR_CALLS:
        return _color_component(value)
    # Collapse completed colour operands so ancestors only inspect their own arguments.
    pieces: list[str] = []
    parents: list[tuple[int, list[str]]] = []
    depth = 0
    prev = ""
    for kind, raw in _css_tokens(value):
        if kind == "(":
            if prev in _COLOR_CALLS:
                pieces.pop()
                parents.append((depth, pieces))
                pieces = [prev]
            depth += 1
        pieces.append(raw)
        if kind == ")":
            depth -= 1
            if depth < 0:
                return False
            if parents and parents[-1][0] == depth:
                if not _color_component("".join(pieces)):
                    return False
                _, pieces = parents.pop()
                pieces.append("currentcolor ")  # the space ends the operand: "rgb(0 0 0)5%"
        prev = raw if kind == "name" else ""
    return depth == 0 and pieces == ["currentcolor "]


def _color_component(value: str) -> bool:
    if _parse_color(value) is not None or value == "currentcolor" or value in _SYSTEM_COLORS:
        return True
    if not value.endswith(")"):
        return False
    name, _, inner = value[:-1].partition("(")
    if name in ("alpha", "contrast-color"):
        return _nonempty_arguments(inner)
    if name == "light-dark":
        parts = _split_arguments(inner)
        return len(parts) == 2 and all(_color_component(part.strip(_ASCII_WHITESPACE)) for part in parts)
    if name == "color-mix":
        parts = _split_arguments(inner)
        if len(parts) == 2:
            parts.insert(0, "in oklab")
        if len(parts) != 3 or not re.fullmatch(
            r"in (?:srgb(?:-linear)?|display-p3(?:-linear)?|a98-rgb|prophoto-rgb|rec2020|xyz(?:-d50|-d65)?|"
            r"(?:hsl|hwb|lch|oklch)(?: (?:shorter|longer|increasing|decreasing) hue)?|lab|oklab)",
            " ".join(_component_words(parts[0])),
        ):
            return False
        for part in parts[1:]:
            components = _value_components(part.strip(_ASCII_WHITESPACE)) or []
            if len(components) == 2:
                percentages = [c for c in components if (
                    c.endswith("%") and _CSS_DIMENSION_RE.fullmatch(c) and 0 <= float(c[:-1]) <= 100
                    or _math_call(c, kind="percentage"))]
                if len(percentages) != 1:
                    return False
                components.remove(percentages[0])
            if len(components) != 1 or not _color_component(components[0]):
                return False
        return True
    if name not in ("rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color"):
        return False
    words = _component_words(inner)
    relative = bool(words and words[0] == "from")
    if relative:
        if len(words) < 5 or not _color_component(words[1]):
            return False
        words = words[2:]
    elif not any("(" in w for w in words):
        return False  # Plain channels were checked by _parse_color.
    space = ""
    if name == "color":
        space = words.pop(0) if words else ""
        if space not in _RGB_TO_XYZ and space not in ("srgb", "srgb-linear", "display-p3-linear", "xyz", "xyz-d50", "xyz-d65"):
            return False
    if len(words) not in (3, 5) or (len(words) == 5 and words[3] != "/"):
        return False
    hue_index = 0 if name in ("hsl", "hsla", "hwb") else (2 if name.endswith("lch") else -1)
    channel_names = {
        "rgb": "rgb", "rgba": "rgb", "hsl": "hsl", "hsla": "hsl", "hwb": "hwb",
        "lab": "lab", "oklab": "lab", "lch": "lch", "oklch": "lch",
        "color": "xyz" if space.startswith("xyz") else "rgb",
    }[name]
    for i, token in enumerate(words):
        if i == 3:
            continue
        if token == "none" or relative and (token == "alpha" or token in tuple(channel_names)):
            continue
        if "(" in token:
            if relative:
                token = re.sub(r"(?<![\w-])(?:" + "|".join([*channel_names, "alpha"]) + r")(?![\w-])", "1", token)
            if _math_call(token, kind="number-percentage") or (i == hue_index and _math_call(token, kind="angle")):
                continue
            return False
        match = _CSS_DIMENSION_RE.fullmatch(token)
        if match is None:
            return False
        unit = match.group(2)
        if unit and not (unit in _ANGLE_UNITS if i == hue_index else unit == "%"):
            return False
    return True


def _gradient_heading(kind: str, words: list[str], legacy: bool) -> bool:
    if not words:
        return False
    if "in" in words and (not legacy or kind == "linear-gradient"):
        i = words.index("in")
        if i + 1 >= len(words) or words[i+1] not in {
            "srgb", "srgb-linear", "display-p3", "display-p3-linear", "a98-rgb", "prophoto-rgb", "rec2020",
            "xyz", "xyz-d50", "xyz-d65", "hsl", "hwb", "lab", "lch", "oklab", "oklch",
        }:
            return False
        end = i + 2
        if words[i+1] in ("hsl", "hwb", "lch", "oklch") and end + 1 < len(words):
            if words[end] in ("longer", "shorter", "increasing", "decreasing") and words[end+1] == "hue":
                end += 2
        if i and end != len(words):
            return False
        words = words[:i] + words[end:]
        if not words:
            return True
    if kind == "linear-gradient":
        if len(words) == 1 and _is_angle(words[0]):
            return True
        if not legacy and words[0] != "to":
            return False
        sides = words if legacy else words[1:]
        return (1 <= len(sides) <= 2 and all(w in ("left", "right", "top", "bottom") for w in sides)
                and _position_words(sides))
    if "at" in words:
        at = words.index("at")
        if len(words[at+1:]) == 3 or not _position_words(words[at + 1:]):
            return False
        words = words[:at]
        if not words:
            return True
    if kind == "conic-gradient":
        return len(words) == 2 and words[0] == "from" and _is_angle(words[1])
    shape = next((w for w in words if w in ("ellipse", "circle")), "")
    sizes = words.copy()
    if shape:
        sizes.remove(shape)
    if not sizes or sizes in (["closest-side"], ["closest-corner"], ["farthest-side"], ["farthest-corner"]):
        return True
    if len(sizes) == 1:
        return shape != "ellipse" and _nonnegative_size(sizes[0]) and _is_length(sizes[0], percentage=False)
    return shape != "circle" and len(sizes) == 2 and all(_nonnegative_size(s) for s in sizes)


def _gradient(name: str, args: list[str]) -> bool:
    kind = name.removeprefix("-webkit-").removeprefix("repeating-")
    legacy = name.startswith("-webkit-")
    if kind not in ("radial-gradient", "linear-gradient", "conic-gradient") or (legacy and kind == "conic-gradient"):
        return False
    old_radial = legacy and kind == "radial-gradient"
    if old_radial:
        position = _component_words(args[0])
        if len(position) <= 2 and _position_words(position):
            args = args[1:]
        if args:
            words = _component_words(args[0])
            shapes = {"circle", "ellipse"}
            extents = {"contain", "cover", "closest-side", "closest-corner", "farthest-side", "farthest-corner"}
            if ((1 <= len(words) <= 2 and all(w in shapes | extents for w in words)
                 and sum(w in shapes for w in words) <= 1 and sum(w in extents for w in words) <= 1)
                    or len(words) == 2 and all(_nonnegative_size(w) for w in words)):
                args = args[1:]
    have_stop = hint = False
    for i, arg in enumerate(args):
        words = _component_words(arg)
        if not words:
            return False
        if i == 0 and not old_radial and _gradient_heading(kind, words, legacy):
            continue
        stop = _valid_color(words[0])
        positions = words[1:] if stop else words
        if stop:
            if len(positions) > 2:
                return False
        elif legacy or not have_stop or hint or len(positions) != 1:
            return False
        for pos in positions:
            if kind == "conic-gradient":
                angle = _constant_math(pos, angle_percent=True)
                if not (_is_angle(pos) or pos.endswith("%") and _CSS_DIMENSION_RE.fullmatch(pos) or angle and angle[1] == "deg"):
                    return False
            elif not _is_length(pos, percentage=True):
                return False
        have_stop |= stop
        hint = not stop
    return have_stop and not hint


_URL_VALUE = re.compile(rf"""(?:[^()\x00-\x20"'\\\x7f]++|{_ESCAPE})*+""")
_RESOLUTION = re.compile(rf"({_CSS_NUMBER})(?:x|dppx|dpi|dpcm)")


# Each level is split again; no mail nests -webkit-cross-fade() or image-set() deeper.
_MAX_IMAGE_DEPTH = 4
_IMAGE_CALL = re.compile(r"(?:url|image|gradient|image-set|cross-fade)\(")


def _image_token(value: str, depth: int = 0) -> bool:
    if value == "none":
        return True
    if not value.endswith(")") or depth > _MAX_IMAGE_DEPTH:
        return False
    name, _, inner = value[:-1].partition("(")
    if name == "url":
        arg = inner.strip(_ASCII_WHITESPACE)
        if arg[:1] in _STRING_TAIL:
            return _one_string(arg)
        return _URL_VALUE.fullmatch(arg) is not None
    if name in ("image", "light-dark"):
        return _nonempty_arguments(inner)
    args = [arg.strip(_ASCII_WHITESPACE) for arg in _split_css(inner, ",")]
    if name == "-webkit-gradient":
        count = {"linear": 3, "radial": 5}.get(args[0], 0)
        if not count or len(args) < count:
            return False
        for i, arg in enumerate(args[1:count], 1):
            if count == 5 and i % 2 == 0:
                if not _CSS_DIMENSION_RE.fullmatch(arg) or not _is_number(arg) or float(arg) < 0:
                    return False
                continue
            point = _component_words(arg)
            if len(point) != 2 or not all(
                w in axis or _is_number(w) or w.endswith("%") and _CSS_DIMENSION_RE.fullmatch(w)
                for w, axis in zip(point, (("left", "center", "right"), ("top", "center", "bottom")))
            ):
                return False
        for stop in args[count:]:
            func, _, color = stop[:-1].partition("(")
            if not stop.endswith(")") or func not in ("from", "to", "color-stop"):
                return False
            if func == "color-stop":
                pos, sep, color = color.partition(",")
                if not sep or not (_is_number(pos.strip(_ASCII_WHITESPACE)) or pos.strip(_ASCII_WHITESPACE).endswith("%") and _CSS_DIMENSION_RE.fullmatch(pos.strip(_ASCII_WHITESPACE))):
                    return False
            if color.strip(_ASCII_WHITESPACE) == "currentcolor" or not _valid_color(color.strip(_ASCII_WHITESPACE)):
                return False
        return True
    if name.endswith("gradient"):
        return _gradient(name, args)
    if name == "-webkit-cross-fade" and len(args) == 3:
        n = _CSS_DIMENSION_RE.fullmatch(args[2])
        return bool(n and n.group(2) in ("", "%") and all(_image_token(a, depth + 1) for a in args[:2]))
    if name in ("image-set", "-webkit-image-set"):
        for arg in args:
            words = _component_words(arg)
            if not words or len(words) > 3 or words[0].startswith(("image-set(", "-webkit-image-set(")):
                return False
            if not (_one_string(words[0]) or words[0] != "none" and _image_token(words[0], depth + 1)):
                return False
            types = sum(w.startswith("type(") and w.endswith(")") and _one_string(w[5:-1].strip(_ASCII_WHITESPACE))
                        for w in words[1:])
            resolutions = sum(bool((m := _RESOLUTION.fullmatch(w)) and float(m[1]) >= 0 or
                                   _math_call(w, kind="resolution")) for w in words[1:])
            if max(types, resolutions) > 1 or types + resolutions != len(words) - 1:
                return False
        return True
    return False


def _position_words(words: list[str]) -> bool:
    if not 1 <= len(words) <= 4:
        return False
    axes = []
    for word in words:
        if word in ("left", "right"):
            axes.append("x")
        elif word in ("top", "bottom"):
            axes.append("y")
        elif word == "center":
            axes.append("c")
        elif _is_length(word, percentage=True):
            axes.append("v")
        else:
            return False
    if len(axes) <= 2:
        return "".join(axes) not in ("xx", "yy", "yv", "vx")
    edges = []
    for axis in axes:
        if axis == "v":
            if not edges or edges[-1] not in ("x", "y"):
                return False
            edges[-1] += "v"
        else:
            edges.append(axis)
    return len(edges) == 2 and (edges[0][0] != edges[1][0] or edges[0][0] == "c")


_BACKGROUND_BOXES = frozenset({"border-box", "padding-box", "content-box", "text", "border-area"})


def _valid_background(value: str) -> bool:
    layers = _split_css(_ascii_lower(value), ",")
    repeats = {"repeat", "no-repeat", "space", "round"}
    positions = {"left", "right", "top", "bottom", "center"}
    for layer_index, layer in enumerate(layers):
        words = _component_words(layer)
        if not words:
            return False
        seen: set[str] = set()
        boxes = 0
        i = 0
        while i < len(words):
            word = words[i]
            i += 1
            if word in _BACKGROUND_BOXES:
                boxes += 1
                if boxes > 2:
                    return False
                continue
            if _valid_color(word):
                prop = "color"
                if layer_index != len(layers) - 1:
                    return False
            elif _image_token(word):
                prop = "image"
            elif word in ("scroll", "fixed", "local"):
                prop = "attachment"
            elif word in repeats or word in ("repeat-x", "repeat-y"):
                prop = "repeat"
                if word in repeats and i < len(words) and words[i] in repeats:
                    i += 1
            elif word in positions or _is_length(word, percentage=True):
                prop = "position"
                start = i - 1
                while i < len(words) and (words[i] in positions or _is_length(words[i], percentage=True)):
                    i += 1
                if not _position_words(words[start:i]):
                    return False
                if i < len(words) and words[i] == "/":
                    i += 1
                    if i < len(words) and words[i] in ("cover", "contain"):
                        i += 1
                    else:
                        start = i
                        while i < len(words) and (words[i] == "auto" or _nonnegative_size(words[i])):
                            i += 1
                        if not 1 <= i - start <= 2:
                            return False
            else:
                return False
            if prop in seen:
                return False
            seen.add(prop)
    return True


def _valid_declaration(name: str, value: str) -> bool:
    if name == "mso-hide":
        return True
    if not value:
        return False
    if name == "background-clip":
        return all(v.strip(_ASCII_WHITESPACE) in _BACKGROUND_BOXES for v in value.split(","))
    if name not in _SHEET_PROPS:
        return False
    if _SUBSTITUTION_RE.search(value):
        return _substituted(value)
    if value in _INHERIT_KEYWORDS or value == "initial":
        return True
    if name in ("color", "background-color"):
        return _valid_color(value)
    if name == "background-image":
        return all(_image_token(layer.strip(_ASCII_WHITESPACE)) for layer in _split_css(value, ","))
    if name == "background":
        return _valid_background(value)
    if name == "visibility":
        return value in ("visible", "hidden", "collapse")
    if name == "font-size":
        return _valid_font_size(value, quirks=True)
    if name == "font":
        return value in _SYSTEM_FONTS or _font_size_component(value) is not None
    if name in _SIZE_PROPS:
        if value in ("min-content", "max-content", "fit-content", "stretch"):
            return True
        if value.startswith("-webkit-") and "(" not in value:
            return value[8:] in ("min-content", "max-content", "fit-content", "fill-available")
        return value == ("none" if name.startswith("max-") else "auto") or _nonnegative_size(value)
    if name in _OVERFLOW_PROPS:
        words = _component_words(value)
        return 1 <= len(words) <= (2 if name == "overflow" else 1) and all(w in _OVERFLOW_VALUES for w in words)
    if name == "clip":
        if value == "auto":
            return True
        if not value.startswith("rect(") or not value.endswith(")"):
            return False
        args = value[5:-1]
        coords = _split_arguments(args)
        if len(coords) == 1:
            coords = _value_components(args) or []
        return bool(coords and len(coords) == 4 and all(c.strip(_ASCII_WHITESPACE) == "auto" or _is_length(c.strip(_ASCII_WHITESPACE), percentage=False) for c in coords))
    if name == "clip-path":
        if value == "none" or (value.startswith("url(") and _image_token(value)):
            return True
        parts = _value_components(value) or []
        boxes = {"margin-box", "border-box", "padding-box", "content-box", "fill-box", "stroke-box", "view-box"}
        shapes = [part for part in parts if part not in boxes]
        if len(parts) - len(shapes) > 1 or len(shapes) > 1:
            return False
        if not shapes:
            return bool(parts)
        shape, _, args = shapes[0].partition("(")
        if not args.endswith(")"):
            return False
        if shape in ("circle", "ellipse"):
            tokens = _component_words(args[:-1])
            if "at" in tokens:
                at = tokens.index("at")
                if len(tokens[at+1:]) == 3 or not _position_words(tokens[at + 1:]):
                    return False
                tokens = tokens[:at]
            return not tokens or (len(tokens) == (1 if shape == "circle" else 2) and
                                   all(t in ("closest-side", "farthest-side") or _nonnegative_size(t) for t in tokens))
        if shape in ("shape", "path", "rect", "xywh"):
            return _nonempty_arguments(args[:-1])
        if shape == "polygon":
            points = _split_arguments(args[:-1])
            if points and "round" in _component_words(points[0]):
                return True
            if points and points[0].strip(_ASCII_WHITESPACE) in ("evenodd", "nonzero"):
                points.pop(0)
            return bool(points) and all(len(coords) == 2 and all(_is_length(c, percentage=True) for c in coords)
                                        for coords in (_component_words(point) for point in points))
        if shape == "inset":
            lengths = _component_words(args[:-1])
            if "round" in lengths:
                i = lengths.index("round")
                radii, lengths = lengths[i+1:], lengths[:i]
                slash = radii.index("/") if "/" in radii else len(radii)
                if not 1 <= slash <= 4 or slash < len(radii) and not 1 <= len(radii) - slash - 1 <= 4:
                    return False
                if not all(_nonnegative_size(x) for x in radii[:slash] + radii[slash+1:]):
                    return False
            return 1 <= len(lengths) <= 4 and all(_is_length(x, percentage=True) for x in lengths)
        return False
    if name == "white-space":
        if value in {"normal", "pre", "pre-wrap", "pre-line", "nowrap", "break-spaces"}:
            return True
        words = _component_words(value)
        collapse = {"collapse", "preserve", "preserve-breaks", "break-spaces"}
        return len(words) <= 2 and sum(w in collapse for w in words) <= 1 and sum(
            w in ("wrap", "nowrap") for w in words) <= 1 and all(w in collapse | {"wrap", "nowrap"} for w in words)
    if name == "text-indent":
        parts = _value_components(value) or []
        lengths = [word for word in parts if word not in ("hanging", "each-line")]
        return len(lengths) == 1 and len(set(parts)) == len(parts) and _is_length(lengths[0], percentage=True)
    if name == "position":
        return _position_value(value) is not _INVALID
    return True  # The remaining properties validate while computing their values.


_VALUE_PARSERS = {
    "display": _display_value, "position": _position_value, "opacity": _opacity_value,
    "float": _float_value, "left": _offset_value, "top": _offset_value, "color": _foreground_color,
    "background-color": _background_color, "font-size": _font_size_state, "clip": _clip_rect_hidden,
    "clip-path": _clip_path_hidden, "text-indent": _offscreen_indent, "transform": _transform_value,
    "scale": _scale_value, "rotate": _rotate_value, "translate": _translate_value,
    **dict.fromkeys(_SIZE_PROPS, _is_zero),
}


def _parsed_properties(name: str, value: str) -> tuple:
    if name == "font" and not _SUBSTITUTION_RE.search(value):
        if value in _INHERIT_KEYWORDS:
            return (("font-size", None),)
        if value in _SYSTEM_FONTS or value == "initial":
            return (("font-size", False),)
        size = _font_size_component(value)
        return (("font-size", _font_size_state(size)),) if size is not None else ()
    if not _valid_declaration(name, value):
        return ()
    if name == "font":
        return (("font-size", False),)
    if name == "background":
        words = _component_words(value)
        plain = [word for word in words if not _IMAGE_CALL.search(word)]
        return (("background-image", len(plain) < len(words)), ("background-color", _background_color(" ".join(plain))))
    if name == "background-image":
        image = value not in ("", "initial", *_INHERIT_KEYWORDS)
        return ((name, image and any(layer.strip(_ASCII_WHITESPACE) != "none" for layer in value.split(","))),)
    parse = _VALUE_PARSERS.get(name)
    result = parse(value) if parse else value
    return () if result is _INVALID else ((name, result),)


class _StyleReader:
    """Reuse parsed declarations and cascade results within one document."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], tuple] = {}
        self.sources: dict[str, tuple] = {"": ()}
        self.styles: dict[tuple, _Style] = {(): _EMPTY_STYLE}

    def declarations(self, source: str) -> tuple:
        if source in self.sources:
            return self.sources[source]
        props = {}
        for part in _split_declarations(_ascii_lower(source)):
            name, sep, val = part.partition(":")
            name = _ascii_lower(_CSS_ESCAPE_RE.sub(_css_unescape, name).strip(_ASCII_WHITESPACE))
            if not sep or name not in _SHEET_PROPS:
                continue
            val = val.strip(_ASCII_WHITESPACE)
            if "\\" in val:
                val = _decode_css_names(val)
            marker = _IMPORTANT_RE.search(val)
            bang = val.index("!", marker.start()) if marker else -1
            imp = bang >= 0 and val[bang+1:].strip(_ASCII_WHITESPACE) == "important"
            raw = val[:bang] if imp else val
            key = (name, raw.strip(_ASCII_WHITESPACE))
            if key not in self.values:
                self.values[key] = _parsed_properties(*key)
            for prop, parsed in self.values[key]:
                if imp or prop not in props or not props[prop][0]:
                    props[prop] = (imp, parsed)
        self.sources[source] = tuple(props.items())
        return self.sources[source]

    def read(self, style: str, sheet: str | tuple[str, ...]) -> _Style:
        sources = (sheet,) if isinstance(sheet, str) else sheet
        key = tuple(entry for source in (*sources, style) for entry in self.declarations(source))
        if key not in self.styles:
            props = {}
            for prop, entry in key:
                if entry[0] or prop not in props or not props[prop][0]:
                    props[prop] = entry
            self.styles[key] = _resolved_style({p: v for p, (_, v) in props.items()})
        return self.styles[key]


def _parse_style(style: str, sheet: str = "") -> _Style:
    return _StyleReader().read(style, sheet)


def _resolved_style(props: dict[str, Any]) -> _Style:
    get = props.get
    overflow = any(token in _HIDDEN_OVERFLOW for p in _OVERFLOW_PROPS for token in get(p, "").split())
    reason = None
    if get("display") == "none":
        reason = REASON_DISPLAY_NONE
    elif get("mso-hide") == "all":
        reason = REASON_MSO_HIDE
    elif overflow and any(get(p) for p in _SIZE_PROPS):
        reason = REASON_ZERO_SIZE_CLIP
    elif (get("clip") and get("position") in ("absolute", "fixed")) or get("clip-path"):
        reason = REASON_CLIP_HIDDEN
    elif get("text-indent") and overflow and get("white-space") == "nowrap":
        reason = REASON_OFFSCREEN_INDENT
    transforms = [state for p in ("transform", "scale", "rotate", "translate") if (state := get(p))]
    return _Style(
        subtree_reason=reason, visibility={"hidden": True, "collapse": True, "visible": False}.get(get("visibility", "")),
        font_size=get("font-size"), fg=get("color", _NOCHANGE),
        bg=_UNKNOWN if get("background-image") else get("background-color", _NOCHANGE),
        opacity=get("opacity"), position=get("position"), left=get("left", 0.), top=get("top", 0.),
        display=get("display"), floated=bool(get("float")), transform=bool(transforms),
        scale_zero=any(t[1] for t in transforms),
    )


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
    if display is not None:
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
    return style.position is not None or style.floated or parent_blockifies


def _blockifies_children(own_display: str) -> bool:
    return any(token in _BLOCKIFYING_DISPLAYS for token in own_display.split())


def _text_hidden_reason(
    vis_hidden: bool, offscreen: bool, fs_px: float | None, fg: Any, bg: Any
) -> str | None:
    if vis_hidden:
        return REASON_VISIBILITY_HIDDEN
    if offscreen:
        return REASON_OFFSCREEN_POSITION
    if fs_px is not None:  # a size at or below the tiny limit
        return REASON_FONT_SIZE_ZERO if fs_px == 0 else REASON_FONT_SIZE_TINY
    if fg is None and bg is _CURRENT_COLOR:
        return REASON_MATCHING_BG_COLOR
    if fg is not None and fg is not _UNKNOWN_TEXT:
        if fg[3] <= 0.05:
            return REASON_COLOR_TRANSPARENT
        # A background is never assumed: both colours must be declared.
        if bg is not None and bg is not _CURRENT_COLOR and _colors_match(fg, bg):
            return REASON_MATCHING_BG_COLOR
    return None


def _comment_end(css: str, index: int) -> int:
    closing = css.find("*/", index + 2)
    return len(css) if closing < 0 else closing + 2


def _unconditional_at_rule(prelude: str) -> bool:
    """True for ``@media`` whose query list names a bare ``all`` / ``screen`` type."""
    prelude = re.sub(r"[ \t\n\r\f]+", " ", prelude).strip(" ")
    name, _, queries = prelude.partition(" ")
    if name.lower() != "@media":
        return False
    return any(_MEDIA_TYPE_ONLY_RE.fullmatch(query.strip(" ")) is not None for query in queries.split(","))


def _sheet_rules(css: str) -> list[tuple[str, str]] | None:
    """Unconditional style rules of one sheet as ``(selector list, declarations)``.

    One linear pass that skips strings and comments. A rule counts as
    unconditional at the top level or inside ``@media`` blocks that apply to
    every screen; every other at-rule block is skipped, including the rules
    nested in it. Returns None for a sheet that nests rules inside style
    rules, which this parser does not model.
    """
    rules: list[tuple[str, str]] = []
    active = [True]
    stack: list[str] = []
    pieces: list[str] = []
    declaration_start = 0
    custom_block = False
    selector: str | None = None
    between = True
    at_rule = False
    for kind, raw in _css_tokens(css):
        if not stack and selector is None and len(active) == 1 and between and kind in ("<!--", "-->"):
            continue
        if not stack and kind == "{":
            if selector is not None:
                # A custom property can hold a brace block as its value.
                if not custom_block:
                    name, sep, _ = "".join(pieces[declaration_start:]).partition(":")
                    if not sep or not _CSS_ESCAPE_RE.sub(_css_unescape, name.strip(_ASCII_WHITESPACE)).startswith("--"):
                        return None
                    custom_block = True
                pieces.append(raw)
                stack.append("}")
                continue
            declaration_start = 0
            custom_block = False
            prelude = "".join(pieces)
            pieces.clear()
            if prelude.lstrip(_ASCII_WHITESPACE).startswith("@"):
                active.append(active[-1] and _unconditional_at_rule(prelude))
            else:
                selector = prelude
            between = True
        elif not stack and kind == "}" and (selector is not None or len(active) > 1):
            if selector is not None:
                if active[-1] and selector:
                    rules.append((selector, "".join(pieces)))
                selector = None
            elif len(active) > 1:
                active.pop()
            pieces.clear()
            between = True
        elif selector is None and not between and at_rule and not stack and kind == ";":
            pieces.clear()
            between = True
        else:
            if not stack and kind == ";":
                declaration_start = len(pieces) + 1
                custom_block = False
            if kind in _CLOSER:
                stack.append(_CLOSER[kind])
            elif stack and kind == stack[-1]:
                stack.pop()
            if kind not in ("space", "comment"):
                if between:
                    at_rule = kind == "@"
                between = False
            pieces.append(" " if kind == "comment" else raw)
    if selector and active[-1]:
        rules.append((selector, "".join(pieces)))
    return rules


def _relevant_declarations(block: str) -> str:
    return ";".join(
        part.strip(_ASCII_WHITESPACE) for part in _split_declarations(block)
        if _CSS_ESCAPE_RE.sub(_css_unescape, part.partition(":")[0]).strip(_ASCII_WHITESPACE).lower() in _SHEET_PROPS
    )


def _split_selectors(prelude: str) -> list[str]:
    return _split_css(prelude, ",")


def _normalized_selector(selector: str) -> tuple[str, int]:
    """Collapse inter-token whitespace, preserving literal whitespace in strings and names."""
    pieces: list[str] = []
    length = 0
    space = False
    for kind, raw in _css_tokens(selector):
        if kind in ("space", "comment"):
            space = bool(pieces)
            continue
        if space:
            pieces.append(" ")
            length += 1
            space = False
        pieces.append(raw)
        length += len(_CSS_ESCAPE_RE.sub(_css_unescape, raw)) if kind in ("name", "string") else len(raw)
    return "".join(pieces), length


def _selector_shape(selector: str) -> str:
    """One word per identifier, one placeholder per attribute. Keep syntactic punctuation."""
    pieces: list[str] = []
    depth = 0
    for kind, raw in _css_tokens(selector):
        if kind == "[":
            if not depth:
                pieces.append("[a]")
            depth += 1
        elif depth:
            depth -= kind == "]"
        elif kind == "name":
            name = _CSS_ESCAPE_RE.sub(_css_unescape, raw).lower()
            pieces.append(name if name.isascii() and re.fullmatch(r"[\w-]+", name) else "a")
        elif kind in ("comment", "space"):
            pieces.append(" ")
        elif kind in ("url", "string"):
            pieces.append("a")
        else:
            pieces.append(raw)
    return "".join(pieces)


def _specificity(selector: str) -> tuple[int, int, int]:
    return _selector_specificity(_selector_shape(selector))


def _selector_specificity(text: str) -> tuple[int, int, int]:
    ids = classes = types = 0
    i = 0
    tokens = re.findall(r"[-\w]+|\s+|.", text)
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token in (".", "#", "["):
            ids += token == "#"
            classes += token != "#"
            i += 2 if token == "[" else 1
        elif token == ":" and i < len(tokens):
            name = tokens[i]
            i += 1
            if i >= len(tokens) or tokens[i] != "(":
                classes += 1
                continue
            start = i + 1
            depth = 1
            of = None
            i = start
            while i < len(tokens) and depth:
                if depth == 1 and tokens[i] == "of" and of is None and i > start and tokens[i - 1].isspace():
                    of = i + 1
                depth += (tokens[i] == "(") - (tokens[i] == ")")
                i += 1
            classes += name not in ("is", "not", "has", "where", "matches", "-webkit-any", "-moz-any")
            if name in ("nth-child", "nth-last-child") and of is not None:
                start = of
            elif name not in ("is", "not", "has", "matches", "-webkit-any", "-moz-any"):
                continue
            inner = "".join(tokens[start:i - 1])
            a, b, c = max(_selector_specificity(part) for part in _split_selectors(inner))
            ids += a
            classes += b
            types += c
        elif re.fullmatch(r"[-\w]+", token):
            types += 1
    return ids, classes, types


def _backtracking_combinators(selector: str) -> tuple[int, int]:
    shape = _selector_shape(selector)
    text = re.sub(r"\s*([>+~,()])\s*", r"\1", shape.strip(_ASCII_WHITESPACE))
    return len(re.findall(r"\s+", text)) + text.count(":has("), text.count("~")


def _tree_span(tree: Any) -> tuple[int, int]:
    """Maximum element depth and maximum child count, in one iterative walk."""
    root = tree.root
    if root is None:
        return 0, 0
    max_depth = 1
    max_children = 0
    stack: list[tuple[Any, int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
        children = 0
        child = node.child
        while child is not None:
            tag = child.tag
            if tag and tag[0] != "-" and tag[0] != "!":
                children += 1
                stack.append((child, depth + 1))
            child = child.next
        if children > max_children:
            max_children = children
    return max_depth, max_children


def _sheet_context(parent: Any, contexts: dict[int, str]) -> str:
    """Cache ancestor contexts so adjacent sheets in a deep tree share the walk."""
    path = []
    while parent is not None and parent.mem_id not in contexts:
        path.append(parent)
        parent = parent.parent
    context = contexts[parent.mem_id] if parent is not None else "html"
    for node in reversed(path):
        tag = node.tag
        if context == "template" or tag == "template":
            context = "template"
        elif tag == "math":
            context = "math"
        elif tag == "svg" or (context == "math" and (
            tag in ("mi", "mo", "mn", "ms", "mtext") or (
                tag == "annotation-xml" and (node.attributes.get("encoding") or "").lower()
                in ("text/html", "application/xhtml+xml")
            )
        )):
            context = "html"
        contexts[node.mem_id] = context
    return context


def matched_sheet_styles(tree: Any) -> dict[int, str | tuple[str, ...]]:
    """Map element ``mem_id`` to its sheet declarations in cascade order.

    Selector matching is Lexbor's, so combinators, attribute selectors and
    static pseudo-classes resolve as written; dynamic pseudo-classes match
    nothing and pseudo-element selectors are skipped (they style generated
    boxes, not the element's text). A rule with a selector Lexbor cannot parse
    is dropped whole, as a browser drops it. Returns ``{}`` when a sheet nests
    rules or any work bound is exceeded (the aggregate declaration bytes
    included). Declarations retain their original escape sequences.
    """
    rules: list[tuple[list[str], str]] = []
    selector_count = 0
    contexts: dict[int, str] = {}
    preferred = None
    for sheet in tree.css("style"):
        attrs = sheet.attributes
        mime = attrs.get("type")
        if mime and not (mime.isascii() and mime.lower() == "text/css"):
            continue
        if _sheet_context(sheet.parent, contexts) != "html":
            continue
        title = attrs.get("title")
        if title:
            preferred = preferred or title
            if title != preferred:
                continue
        media = sheet.attributes.get("media")
        if media and not _unconditional_at_rule("@media " + media):
            continue
        css = sheet.text(deep=True, separator="")
        if not css:
            continue
        parsed = _sheet_rules(css)
        if parsed is None:
            return {}
        for prelude, block in parsed:
            declarations = _relevant_declarations(block)
            if not declarations:
                continue
            raw_selectors = _split_selectors(prelude)
            available = _MAX_SHEET_SELECTORS - selector_count
            if len(raw_selectors) > available:
                # Empty lists void only this rule. Pseudo-elements use no match budget.
                if all(s.strip(_ASCII_WHITESPACE) and not s.lstrip(_ASCII_WHITESPACE).startswith("}")
                       for s in raw_selectors):
                    for raw_selector in raw_selectors:
                        if ":" not in raw_selector or not _PSEUDO_ELEMENT.search(_selector_shape(raw_selector)):
                            available -= 1
                            if available < 0:
                                return {}
            normalized = [_normalized_selector(selector) for selector in raw_selectors]
            if any(length > _MAX_SELECTOR_LENGTH for _, length in normalized):
                return {}  # skipping one rule could drop the override that reveals text
            selectors = [selector for selector, _ in normalized]
            if not all(selectors) or any(s.startswith("}") for s in selectors):
                continue  # an empty selector voids the rule
            selectors = [s for s in selectors if not _PSEUDO_ELEMENT.search(_selector_shape(s))]
            if not selectors:
                continue
            selector_count += len(selectors)
            if selector_count > _MAX_SHEET_SELECTORS:
                return {}
            rules.append((selectors, declarations))
    if not rules:
        return {}

    elements = len(tree.css("*"))
    span: tuple[int, int] | None = None
    work = 0
    for selectors, _declarations in rules:
        for selector in selectors:
            retries = 0
            descendants, siblings = _backtracking_combinators(selector)
            if descendants or siblings:
                if span is None:
                    span = _tree_span(tree)
                retries = max(1, math.comb(span[0], descendants)) * max(1, math.comb(span[1], siblings))
            work += elements * (_SHEET_ELEMENT_COST + retries)
            if work > _MAX_SHEET_WORK:
                return {}

    matched: dict[int, list[tuple[tuple[int, int, int, int], str]]] = {}
    matches = 0
    declaration_bytes = 0
    for order, (selectors, declarations) in enumerate(rules):
        found: list[tuple[tuple[int, int, int, int], Any]] = []
        try:
            for selector in selectors:
                key = (*_specificity(selector), order)
                found.extend((key, node) for node in tree.css(selector))
        except SelectolaxError:
            continue  # one unparseable selector voids the whole rule
        matches += len(found)
        # Bound the total declaration bytes represented by the matches.
        declaration_bytes += len(found) * len(declarations.encode("utf-8"))
        if matches > _MAX_SHEET_MATCHES or declaration_bytes > _MAX_SHEET_DECL_BYTES:
            return {}
        for key, node in found:
            matched.setdefault(node.mem_id, []).append((key, declarations))
    return {
        mem_id: items[0][1] if len(items) == 1 else tuple(declarations for _key, declarations in sorted(items))
        for mem_id, items in matched.items()
    }


def strip_hidden_from_tree(tree: Any, stats: HiddenTextStats, sheet_styles: dict[int, str | tuple[str, ...]] | None = None) -> bool:
    """Remove hidden text from a parsed Lexbor tree in place.

    Iterative O(N) pre-order walk with an explicit stack (deeply nested mail
    must not hit the Python recursion limit). Returns True if the tree changed.
    """
    root = tree.root
    if root is None:
        return False

    if sheet_styles is None:
        sheet_styles = matched_sheet_styles(tree)
    reader = _StyleReader()
    text_remove: list[Any] = []
    subtree_remove: list[Any] = []
    prune: list[Any] = []

    # Stack entries: (element, vis_hidden, fs_px, fs_factor, fs_exact, fg, bg, opacity,
    # parent_opacity, x, y, fixed_cb, blockifies, parent_display) inherited from the parent.
    # fs_px is the computed font size in pixels, or None when it is not known;
    # fs_factor is then the product of the relative sizes declared since the
    # last size that was known or not computable. fs_exact is False once a size
    # that is not computed, or an element with its own default size, stands
    # between. opacity is the ancestors'
    # product and parent_opacity the parent's own (``opacity: inherit``), both
    # exact Fractions; (x, y) the parent's position from summed left/top
    # offsets; fixed_cb the position of the box that contains position:fixed
    # descendants (the viewport, or the nearest transformed ancestor);
    # blockifies whether the parent lays its children out as flex/grid items;
    # parent_display the parent's resolved display value (for ``display: inherit``).
    stack: list[tuple[
        Any, bool, float | None, float, bool, Any, Any, Fraction, Fraction, float, float, tuple[float, float], bool, str,
    ]] = [(root, False, None, 1.0, True, None, None, _ONE, _ONE, 0.0, 0.0, (0.0, 0.0), False, "block")]
    while stack:
        (
            node, vis_hidden, fs_px, fs_factor, fs_exact, fg, bg, opacity, parent_opacity, x, y, fixed_cb, blockifies,
            parent_display,
        ) = stack.pop()
        own_opacity = _ONE
        tag = node.tag
        own_display = _default_display(tag)
        child_blockifies = False
        if tag in _SKIP_TAGS:
            # A mail client never shows <head> or <title> text, but nh3 keeps
            # title and noscript text: remove them so the output does not
            # depend on whether this walk ran.
            if tag == "head":
                child = node.child
                while child is not None:
                    if child.tag in _HEAD_TEXT_TAGS and not _is_blank(child.text(deep=True, separator="")):
                        subtree_remove.append(child)
                    child = child.next
            elif tag == "title" and not _is_blank(node.text(deep=True, separator="")):
                subtree_remove.append(node)
            continue
        attrs = node.attributes
        sheet_text = sheet_styles.get(node.mem_id) if sheet_styles else None
        parent_exact = fs_exact
        if tag in _SIZED_TAGS or (tag == "font" and "size" in attrs):
            fs_exact = False

        subtree_reason: str | None = None
        if attrs or sheet_text:
            inline_style = attrs.get("style") or ""
            if inline_style or sheet_text:
                style = reader.read(inline_style, sheet_text or "")
            else:
                style = _EMPTY_STYLE
            own_display = _resolved_display(tag, style, parent_display)
            subtree_reason = style.subtree_reason
            if subtree_reason == REASON_OFFSCREEN_INDENT and node.css_first("br") is not None:
                subtree_reason = None
            if subtree_reason is None and style.opacity is not None:
                own_opacity = parent_opacity if style.opacity is _INHERIT else style.opacity
                if own_opacity != _ONE:
                    # A child never raises the opacity its ancestors leave it.
                    opacity = cast(Fraction, opacity * own_opacity)
                    if opacity.denominator.bit_length() > _MAX_OPACITY_DENOM_BITS:
                        # Bound denominator growth on extreme nesting by rounding up (conservative).
                        ceil_num = (opacity.numerator * _OPACITY_ROUND_SCALE + opacity.denominator - 1) // opacity.denominator
                        opacity = Fraction(ceil_num, _OPACITY_ROUND_SCALE)
                    if opacity <= _MAX_LOW_OPACITY:
                        subtree_reason = REASON_OPACITY_ZERO if opacity == 0 else REASON_OPACITY_LOW
            if subtree_reason is None and style.scale_zero and _transformable(tag, style, own_display, blockifies):
                subtree_reason = REASON_TRANSFORM_SCALE_ZERO
            if subtree_reason is None and "hidden" in attrs:
                subtree_reason = REASON_HIDDEN_ATTR

            if subtree_reason is None:
                if style.position == "fixed":
                    x, y = fixed_cb[0] + style.left, fixed_cb[1] + style.top
                elif style.position is not None:
                    x, y = x + style.left, y + style.top
                if style.transform and _transformable(tag, style, own_display, blockifies):
                    fixed_cb = (x, y)  # a transformed box contains fixed descendants
                # A display: contents box passes its children to its parent's layout.
                child_blockifies = blockifies if own_display == "contents" else _blockifies_children(own_display)
                if style.visibility is not None:
                    vis_hidden = style.visibility
                size = style.font_size
                if isinstance(size, _ParentMath):
                    parent_px = fs_px if fs_px is not None else 16 * fs_factor
                    # Under a parent of uncertain size, tiny means tiny at each of these.
                    px = max(size.pixels(parent_px * k) for k in ((1.0,) if parent_exact else _PARENT_SCALES))
                    size = ("px", px) if px <= _MAX_TINY_FONT_PX or (parent_exact and math.isfinite(px)) else False
                if size is False:
                    fs_px, fs_factor, fs_exact = None, 1.0, False
                elif size is not None:
                    fs_exact = parent_exact
                    kind, number = size
                    if kind == "px":
                        fs_px, fs_factor, fs_exact = number, 1.0, True
                    elif fs_px is not None:
                        fs_px *= number
                        if number <= _MAX_TINY_FONT_FACTOR:
                            fs_px = min(fs_px, number * 16.0)  # tiny for any parent size
                    else:
                        fs_factor *= number
                        if number <= _MAX_TINY_FONT_FACTOR or fs_factor <= _MAX_TINY_FONT_FACTOR:
                            # Tiny against any parent a client renders, whatever
                            # the relative sizes declared above it.
                            fs_px, fs_factor = min(fs_factor, number) * 16.0, 1.0
                new_fg = style.fg
                if new_fg is _NOCHANGE:
                    attr_fg = attrs.get("color") if tag == "font" else (
                        attrs.get("text") if tag == "body" else None
                    )
                    if attr_fg:
                        parsed_fg = _parse_legacy_color(attr_fg)
                        if parsed_fg is not None:
                            new_fg = parsed_fg
                if new_fg is not _NOCHANGE:
                    if bg is _CURRENT_COLOR:
                        bg = _UNKNOWN  # The inherited background refers to the ancestor's colour.
                    fg = new_fg
                new_bg = style.bg
                if new_bg is _CURRENT_COLOR:
                    if fg is not None:
                        new_bg = _UNKNOWN if fg is _UNKNOWN_TEXT else _painted_background(fg)
                elif new_bg is _NOCHANGE and tag in ("body", "table", "thead", "tbody", "tfoot", "tr", "td", "th"):
                    attr_bg = attrs.get("bgcolor")
                    if attr_bg:
                        parsed_bg = _parse_legacy_color(attr_bg)
                        if parsed_bg is not None:
                            new_bg = parsed_bg
                if "background" in attrs and attrs.get("background"):
                    new_bg = _UNKNOWN  # background image: effective colour unknown
                if new_bg is not _NOCHANGE:
                    bg = new_bg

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
                has_text = not _is_blank(
                    target.text_content if target.tag == "-text" else target.text(deep=True, separator="")
                )
                if has_text:
                    stats.record(subtree_reason)
                subtree_remove.append(target)
            continue

        tiny_px = fs_px if fs_px is not None and fs_px <= _MAX_TINY_FONT_PX else None
        offscreen = x <= _OFFSCREEN_PX or y <= _OFFSCREEN_PX
        reason = _text_hidden_reason(vis_hidden, offscreen, tiny_px, fg, bg)
        if reason is not None:
            if tag in _REPLACED_TAGS:
                if tag == "img" and offscreen:
                    # The image's own box is off screen, but the Markdown would
                    # still carry its alt and title text (even if visibility:hidden also applies).
                    if not (_is_blank(attrs.get("alt")) and _is_blank(attrs.get("title"))):
                        stats.record(REASON_OFFSCREEN_POSITION)
                    subtree_remove.append(node)
                    continue
                if reason == REASON_VISIBILITY_HIDDEN:
                    subtree_remove.append(node)
                    continue
            elif tag not in _NO_PRUNE_TAGS:
                prune.append(node)

        child = node.child
        while child is not None:
            child_tag = child.tag
            if child_tag == "-text":
                if reason is not None:
                    if not _is_blank(child.text_content):
                        stats.record(reason)
                        text_remove.append(child)
            elif child_tag and child_tag[0] != "-" and child_tag[0] != "!":
                stack.append((
                    child, vis_hidden, fs_px, fs_factor, fs_exact, fg, bg, opacity, own_opacity, x, y, fixed_cb,
                    child_blockifies, own_display,
                ))
            child = child.next

    if not text_remove and not subtree_remove:
        return False
    for node in text_remove:
        node.decompose()
    for node in subtree_remove:
        node.decompose()
    # Reverse pre-order visits descendants before ancestors, so wrappers that
    # held only hidden text collapse bottom-up in one linear pass.
    for node in reversed(prune):
        child = node.child
        while child is not None and child.tag == "-text" and _is_blank(child.text_content):
            child = child.next
        if child is None:
            node.decompose()
    return True
