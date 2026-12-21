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
_RELATIVE_FONT_UNIT_FACTOR = {"em": 1.0, "%": 0.01}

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
# Nesting depth of math calls and groups the checker follows; a deeper value
# is accepted as unresolved (never computed, so it keeps text).
_MAX_MATH_DEPTH = 32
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
    "block", "inline", "run-in", "flow", "flow-root", "table", "flex", "grid",
    "ruby", "math", "list-item", "contents", "none", "inline-block",
    "inline-table", "inline-flex", "inline-grid", "table-row-group",
    "table-header-group", "table-footer-group", "table-row", "table-cell",
    "table-column-group", "table-column", "table-caption", "ruby-base",
    "ruby-text", "ruby-base-container", "ruby-text-container",
    "-webkit-box", "-webkit-inline-box", "-webkit-flex", "-webkit-inline-flex",
})
_DISPLAY_OUTSIDE = frozenset({"block", "inline", "run-in"})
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
    r"|(?<![\w-])(?:left|top)\s*:\s*-"
    r"|scale"
    r"|\bclip(?:-path)?\b"
    r"|text-indent\s*:\s*-"
    r"|transparent\b"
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
_STYLE_CLOSE_RE = re.compile(r"</style\s*>", re.IGNORECASE)
# ``&``: a sheet inside <svg>/<math> has its character references decoded by
# the parser, so its raw text is not what the walk will see.
_STYLE_BLOCK_UNSAFE_RE = re.compile(r"[<>\"'&]")
# A font or font-size declaration, then (in its value) a size that could be
# zero or unreadably small: an absolute size up to 2, or any relative size
# below 1em / 100%, since nested relative sizes compound. Scanned declaration
# by declaration so the value length is unbounded without quadratic rescans.
_FONT_DECL_RE = re.compile(r"font(?:-size)?\s*:", re.IGNORECASE)
_FONT_VALUE_RE = re.compile(r"[^;\"'<>]*+")
_FONT_SMALL_RE = re.compile(r"(?<![\w.#/])[+-]?(?:0|[12](?!\d)|\.\d|\d{1,2}(?:\.\d*)?%)")
_SHEET_TOKEN_RE = re.compile(r"[{};\"']|/\*")
_SHEET_BLOCK_END_RE = re.compile(r"[{}\"']|/\*")
_STRING_END_RES = {'"': re.compile(r'["\n]'), "'": re.compile(r"['\n]")}
_MEDIA_TYPE_ONLY_RE = re.compile(r"^(?:only\s+)?(?:all|screen)$", re.IGNORECASE)
_FUNCTIONAL_PSEUDO_RE = re.compile(r":([\w-]+)\(")
_COMBINATOR_SPACE_RE = re.compile(r"\s*([>+~,()])\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_PSEUDO_ELEMENT_RE = re.compile(r"::|:(?:before|after|first-line|first-letter)\b", re.IGNORECASE)
_ATTR_SELECTOR_RE = re.compile(r"\[[^\]]*\]")
_ID_SELECTOR_RE = re.compile(r"#[\w-]+")
_CLASS_SELECTOR_RE = re.compile(r"\.[\w-]+")
_PSEUDO_CLASS_RE = re.compile(r":[\w-]+")
_TYPE_SELECTOR_RE = re.compile(r"(?:^|[\s>+~(,])[a-z][\w-]*", re.IGNORECASE)
# Properties the hiding checks read; other sheet declarations are dropped.
_SHEET_PROPS = frozenset({
    "display", "mso-hide", "opacity", "visibility", "font", "font-size", "color",
    "background", "background-color", "background-image", "clip", "clip-path",
    "position", "text-indent", "white-space", "overflow", "overflow-x",
    "overflow-y", "max-height", "height", "width", "max-width", "left", "top",
    "transform", "scale", "translate", "rotate", "float",
})

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/|/\*.*\Z", re.DOTALL)
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\(.)", re.DOTALL)
# Tried only where a whitespace run starts, and possessive, so a long run in a
# value is scanned once rather than from each of its characters.
_IMPORTANT_RE = re.compile(r"(?<!\s)\s*+!\s*+important\s*+$")
# A CSS <number> (ASCII digits only), then its unit. Possessive: a unit holds
# no digit or dot, so no shorter split of the number can match instead.
_CSS_NUMBER = r"[+-]?+(?:[0-9]++(?:\.[0-9]++)?+|\.[0-9]++)(?:e[+-]?+[0-9]++)?+"
_CSS_DIMENSION_RE = re.compile(rf"^({_CSS_NUMBER})([a-z]*+|%)$")
# Top-level structure of a declaration value: parentheses and CSS whitespace.
_VALUE_BREAK_RE = re.compile(r"[()]|[ \t\n\r\f]++")
_COMMA_OR_PAREN_RE = re.compile(r"[(),]")
# var() and env() are substituted at computed-value time: a value using one
# is accepted at parse time whatever else it holds (CSS Variables 1).
_SUBSTITUTION_RE = re.compile(r"(?<![\w-])(?:var|env)\(")
# CSS Values 4 math functions; a nested call to anything else is invalid.
_MATH_FUNCTIONS = frozenset({
    "calc", "-webkit-calc", "min", "max", "clamp", "round", "mod", "rem",
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "pow", "sqrt",
    "hypot", "log", "exp", "abs", "sign",
})
_MATH_CONSTANTS = frozenset({"pi", "e", "infinity", "-infinity", "nan"})
_ROUND_STRATEGIES = frozenset({"nearest", "up", "down", "to-zero"})
_TRIG_TO_NUMBER = frozenset({"sin", "cos", "tan", "atan2"})
_INVERSE_TRIG_TO_ANGLE = frozenset({"asin", "acos", "atan"})
_NUMBER_MATH_FUNCTIONS = frozenset({"pow", "sqrt", "log", "exp", "sign"})
_MATH_ATOM_RE = re.compile(rf"(?:{_CSS_NUMBER}(?:[a-z]++|%)?|-?infinity\b|[a-z_-][a-z0-9_-]*|[+\-*/])")
_LENGTH_UNITS = frozenset({
    "px", "pt", "pc", "in", "cm", "mm", "q", "em", "rem", "ex", "rex", "ch",
    "rch", "cap", "rcap", "ic", "ric", "lh", "rlh", "vw", "vh", "vi", "vb",
    "vmin", "vmax", "svw", "svh", "svi", "svb", "svmin", "svmax", "lvw", "lvh",
    "lvi", "lvb", "lvmin", "lvmax", "dvw", "dvh", "dvi", "dvb", "dvmin",
    "dvmax", "cqw", "cqh", "cqi", "cqb", "cqmin", "cqmax",
})
_ANGLE_UNITS = frozenset({"deg", "grad", "rad", "turn"})
_POSITION_KEYWORDS = frozenset({"static", "relative", "absolute", "fixed", "sticky", "-webkit-sticky"})
_OFFSET_UNIT_PX = {
    unit: pixels for unit, pixels in _ABSOLUTE_FONT_UNIT_PX.items() if unit
} | {"em": 16.0}
_INVALID: Any = object()  # a declaration CSS drops at parse time
_INHERIT: Any = object()  # ``opacity: inherit``: the parent's own opacity
_ZERO_LENGTH_RE = re.compile(r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:[a-z]{1,4}|%)?$")
# Possessive digit runs: the unit has no digit or dot, so the number must take
# every digit and dot it can, and trying shorter splits only costs time.
_NUMBER_UNIT_RE = re.compile(r"^([+-]?(?:\d++(?:\.\d*+)?|\.\d++))([a-z]{0,4}|%)$")
_FUNC_COLOR_RE = re.compile(r"^(rgba?|hsla?)\(([^)]*)\)$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_ASCII_WHITESPACE = " \t\n\f\r"
_ATTR_VALUE_END = frozenset(("", ">", *_ASCII_WHITESPACE))
_MAX_NAMED_COLOR_LEN = 20  # "lightgoldenrodyellow"
# Tokens of a background value: ``name(...)`` or a run without separators.
# ``_background_tokens`` reads them in one pass.
_BG_FUNCTION_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz-")
_BG_SEPARATOR_CHARS = frozenset(",/")

_RELATIVE_FONT_UNITS = frozenset({"em", "%", "ex", "ch", "lh", "cap", "ic"})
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
_NOCHANGE: Any = object()  # declaration absent / inherits
_UNKNOWN = None  # declared but not a colour we can reason about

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
    font_size: tuple[str, float] | Literal[False] | None = None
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
    if _font_may_hide(scan_text):
        return True
    return _colors_may_hide(scan_text)


def _font_may_hide(text: str) -> bool:
    """Pre-check: could any font or font-size declaration set a zero or tiny size?"""
    position = 0
    while True:
        declaration = _FONT_DECL_RE.search(text, position)
        if declaration is None:
            return False
        value = _FONT_VALUE_RE.match(text, declaration.end())
        assert value is not None  # the pattern matches the empty string
        if _FONT_SMALL_RE.search(text, declaration.end(), value.end()) is not None:
            return True
        position = max(value.end(), declaration.end())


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
        inner = html[tag_end + 1:close.start()].strip()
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
                pieces.append(declarations + ";")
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


def _parse_color(value: str) -> Color | None:
    """Parse a CSS colour to ``(r, g, b, alpha)``; None when not understood."""
    value = value.strip()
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
    parts = [part for part in re.split(r"[\s,/]+", match.group(2).strip()) if part]
    if len(parts) not in (3, 4):
        return None
    try:
        alpha = 1.0
        if len(parts) == 4:
            raw_alpha = parts[3]
            alpha = float(raw_alpha[:-1]) / 100.0 if raw_alpha.endswith("%") else float(raw_alpha)
            if not math.isfinite(alpha):
                return None
            alpha = min(max(alpha, 0.0), 1.0)
        if match.group(1).startswith("rgb"):
            channels = []
            for part in parts[:3]:
                number = float(part[:-1]) * 2.55 if part.endswith("%") else float(part)
                if not math.isfinite(number):
                    return None
                channels.append(int(round(min(max(number, 0.0), 255.0))))
            return (channels[0], channels[1], channels[2], alpha)
        hue_text = parts[0]
        for suffix in ("deg", "turn", "rad", "grad"):
            if hue_text.endswith(suffix):
                if suffix != "deg":
                    return None
                hue_text = hue_text[:-3]
                break
        hue_raw = float(hue_text)
        sat_raw = float(parts[1].rstrip("%"))
        lit_raw = float(parts[2].rstrip("%"))
        if not (math.isfinite(hue_raw) and math.isfinite(sat_raw) and math.isfinite(lit_raw)):
            return None
        hue = (hue_raw % 360.0) / 360.0
        saturation = min(max(sat_raw / 100.0, 0.0), 1.0)
        lightness = min(max(lit_raw / 100.0, 0.0), 1.0)
        red, green, blue = colorsys.hls_to_rgb(hue, lightness, saturation)
        return (round(red * 255), round(green * 255), round(blue * 255), alpha)
    except ValueError:
        return None


def _colors_match(fg: Color, bg: Color) -> bool:
    return (
        (fg[0] - bg[0]) ** 2 + (fg[1] - bg[1]) ** 2 + (fg[2] - bg[2]) ** 2
    ) <= _MAX_COLOR_DISTANCE_SQUARED


def _background_tokens(value: str) -> list[str]:
    r"""Split a background value into tokens in linear time.

    Same result as ``re.findall(r"[a-z-]+\([^)]*\)|[^\s,/]+", value)``. That
    pattern rescanned to the end of the value from every ``name(`` with no
    ``)`` after it; here the next ``)`` is looked up once and reused.
    """
    tokens: list[str] = []
    length = len(value)
    index = 0
    close: int | None = 0  # next ")" at or after the last lookup; None: no more
    while index < length:
        name_end = index
        while name_end < length and value[name_end] in _BG_FUNCTION_NAME_CHARS:
            name_end += 1
        if name_end > index and name_end < length and value[name_end] == "(":
            if close is not None and close <= name_end:
                found = value.find(")", name_end + 1)
                close = None if found == -1 else found
            if close is not None:
                tokens.append(value[index:close + 1])
                index = close + 1
                continue
        end = index
        while end < length and not (value[end].isspace() or value[end] in _BG_SEPARATOR_CHARS):
            end += 1
        if end > index:
            tokens.append(value[index:end])
            index = end
        else:
            index += 1
    return tokens


def _background_color(value: str) -> Any:
    """Resolve a ``background``/``background-color`` value to a colour state."""
    if "url(" in value or "gradient" in value or "image(" in value:
        return _UNKNOWN
    if value in _INHERIT_KEYWORDS or value in ("none", "transparent", ""):
        return _NOCHANGE
    color = _parse_color(value)
    if color is None:
        saw_unknown = False
        for token in _background_tokens(value):
            color = _parse_color(token)
            if color is not None:
                break
            if "(" in token:
                saw_unknown = True
        if color is None:
            return _UNKNOWN if saw_unknown else _NOCHANGE
    if color[3] <= 0.0:
        return _NOCHANGE
    if color[3] < 1.0:
        return _UNKNOWN  # translucent: the composite colour is not knowable here
    return color


def _foreground_color(value: str) -> Any:
    if value in _INHERIT_KEYWORDS or value == "currentcolor" or not value:
        return _NOCHANGE
    return _parse_color(value)  # None == _UNKNOWN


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
        value = _IMPORTANT_RE.sub("", css_value.lower()).strip()
        if bg_prop:
            for token in _background_tokens(value):
                color = _parse_color(token)
                if color is not None and color[3] > 0.0:
                    backgrounds.add(color)
        else:
            color = _parse_color(value)
            if color is None:
                continue
            if color[3] <= 0.0:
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


def _split_declarations(style: str) -> list[str]:
    if "(" not in style:
        return style.split(";")
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(style):
        if char == "(":
            depth += 1
        elif char == ")":
            if depth:
                depth -= 1
        elif char == ";" and depth == 0:
            parts.append(style[start:index])
            start = index + 1
    parts.append(style[start:])
    return parts


def _is_zero(value: str) -> bool:
    return _ZERO_LENGTH_RE.match(value) is not None


def _number_unit(token: str) -> tuple[float, str] | None:
    match = _NUMBER_UNIT_RE.match(token)
    if match is None:
        return None
    number = float(match.group(1))
    if not math.isfinite(number):
        return None
    return number, match.group(2)


def _font_size_state(value: str) -> tuple[str, float] | Literal[False] | None:
    """``("px", n)``: n pixels. ``("rel", f)``: f times the parent. False: not computed. None: inherits."""
    if value in _INHERIT_KEYWORDS or value in ("larger", "smaller") or not value:
        return None
    parsed = _number_unit(value)
    if parsed is None:
        return False  # keyword sizes, calc(), var(), initial: assume visible
    number, unit = parsed
    if number == 0:
        return ("px", 0.0)
    if number < 0:
        return None  # invalid: the declaration is dropped
    relative = _RELATIVE_FONT_UNIT_FACTOR.get(unit)
    if relative is not None:
        return ("rel", number * relative)  # resolved against the parent in the walk
    if unit in _RELATIVE_FONT_UNITS:
        return None
    pixels = _ABSOLUTE_FONT_UNIT_PX.get(unit)
    if pixels is not None:
        return ("px", number * pixels)
    return False


def _font_shorthand_state(value: str) -> tuple[str, float] | Literal[False] | None:
    for token in value.split():
        size_token = token.split("/", 1)[0] if "/" in token else token
        parsed = _number_unit(size_token)
        if parsed is None:
            continue
        number, unit = parsed
        if not unit and number >= 1 and "/" not in token:
            continue  # numeric font-weight
        return _font_size_state(size_token)
    return None


def _coord_le(a: float, a_unit: str, b: float, b_unit: str) -> bool:
    """Return True iff length ``a`` is guaranteed <= length ``b``."""
    if a == 0:
        return b >= 0
    if b == 0:
        return a <= 0
    return a_unit == b_unit and a <= b


def _call_arguments(value: str, name: str) -> str | None:
    r"""Text between the first ``name(`` in ``value`` and the next ``)``.

    Same result as ``re.search(name + r"\(([^)]*)\)", value).group(1)``, but
    found with two ``str.find`` calls: the pattern rescanned to the end of
    the value from every unclosed ``name(``.
    """
    start = value.find(name + "(")
    if start == -1:
        return None
    start += len(name) + 1
    end = value.find(")", start)
    return None if end == -1 else value[start:end]


def _clip_rect_hidden(value: str) -> bool:
    arguments = _call_arguments(value, "rect")
    if arguments is None:
        return False
    tokens = [token for token in re.split(r"[\s,]+", arguments.strip()) if token]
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
    arguments = _call_arguments(value, "inset")
    if arguments is None:
        return False
    tokens = arguments.split(" round", 1)[0].split()
    if not 1 <= len(tokens) <= 4:
        return False
    numbers = []
    for token in tokens:
        parsed = _number_unit(token)
        if parsed is None or parsed[1] != "%":
            return False
        numbers.append(parsed[0])
    top = numbers[0]
    right = numbers[1] if len(numbers) > 1 else top
    bottom = numbers[2] if len(numbers) > 2 else top
    left = numbers[3] if len(numbers) > 3 else right
    return top + bottom >= 100 or left + right >= 100


def _offscreen_indent(value: str) -> bool:
    parsed = _number_unit(value.split()[0]) if value else None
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
    """Split a value at top-level CSS whitespace; a function call stays whole.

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
            if match.start() > start:
                components.append(value[start:match.start()])
            start = match.end()
    if start < len(value):
        components.append(value[start:] + ")" * depth)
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


def _math_tokens(expr: str) -> list[tuple[str, Any]] | None:
    """Split one math argument into top-level operators, values, and nested calls/groups."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    length = len(expr)
    while i < length:
        if expr[i] in _ASCII_WHITESPACE:
            i += 1
            continue
        if expr[i] == "(":
            depth = 1
            j = i + 1
            while j < length and depth:
                if expr[j] == "(":
                    depth += 1
                elif expr[j] == ")":
                    depth -= 1
                j += 1
            if depth:
                return None
            tokens.append(("call", ("", expr[i + 1:j - 1])))
            i = j
            continue
        match = _MATH_ATOM_RE.match(expr, i)
        if match is None:
            return None
        atom = match.group()
        end = match.end()
        if end < length and expr[end] == "(":
            if atom not in _MATH_FUNCTIONS:
                return None
            depth = 1
            j = end + 1
            while j < length and depth:
                if expr[j] == "(":
                    depth += 1
                elif expr[j] == ")":
                    depth -= 1
                j += 1
            if depth:
                return None
            tokens.append(("call", (atom, expr[end + 1:j - 1])))
            i = j
            continue
        if atom in ("+", "-", "*", "/"):
            tokens.append(("op", atom))
        else:
            tokens.append(("val", atom))
        i = end
    return tokens


def _math_expr_check(expr: str, kind: str | None, depth: int = 0) -> tuple[bool, bool]:
    """Validate one math expression against an expected dimensional ``kind``.

    Returns ``(valid, has_target_dimension)``.
    """
    tokens = _math_tokens(expr)
    if not tokens:
        return False, False
    expect_operand = True
    has_dim = kind in (None, "number", "number-percentage", "any")
    for tok_kind, payload in tokens:
        if tok_kind == "op":
            if expect_operand:
                if payload in ("+", "-"):
                    continue  # unary sign before parenthesised group or call
                return False, False
            expect_operand = True
            continue
        if not expect_operand:
            return False, False
        expect_operand = False
        if tok_kind == "val":
            if payload in _MATH_CONSTANTS:
                continue
            dim = _CSS_DIMENSION_RE.match(payload)
            if dim is None:
                return False, False
            unit = dim.group(2)
            if kind == "length":
                if unit and unit not in _LENGTH_UNITS:
                    return False, False
                if unit in _LENGTH_UNITS:
                    has_dim = True
            elif kind == "length-percentage":
                if unit and unit != "%" and unit not in _LENGTH_UNITS:
                    return False, False
                if unit == "%" or unit in _LENGTH_UNITS:
                    has_dim = True
            elif kind == "angle":
                if unit and unit not in _ANGLE_UNITS:
                    return False, False
                if unit in _ANGLE_UNITS:
                    has_dim = True
            elif kind == "number":
                if unit:
                    return False, False
            elif kind == "number-percentage":
                if unit not in ("", "%"):
                    return False, False
            elif kind == "any":
                if unit and unit != "%" and unit not in _LENGTH_UNITS and unit not in _ANGLE_UNITS:
                    return False, False
        else:
            callee, inner = payload
            ok, sub_dim = _math_call_check(callee, inner, kind, depth)
            if not ok:
                return False, False
            has_dim = has_dim or sub_dim
    return (not expect_operand), has_dim


def _math_call_check(callee: str, inner: str, kind: str | None, depth: int = 0) -> tuple[bool, bool]:
    """Validate a parenthesised group (``callee == ""``) or math function call.

    Past ``_MAX_MATH_DEPTH`` nested calls and groups the value is accepted
    unchecked: it is never computed, so it can only keep text.
    """
    depth += 1
    if depth > _MAX_MATH_DEPTH:
        return True, True
    if not callee:
        return _math_expr_check(inner, kind, depth)
    args = _split_arguments(inner)
    if any(not arg.strip() for arg in args):
        return False, False
    count = len(args)
    if callee in ("calc", "-webkit-calc", "abs", "sign", "sin", "cos", "tan", "asin", "acos", "atan", "sqrt", "exp"):
        if count != 1:
            return False, False
    elif callee == "clamp":
        if count != 3:
            return False, False
    elif callee in ("pow", "atan2", "mod", "rem"):
        if count != 2:
            return False, False
    elif callee == "log":
        if count not in (1, 2):
            return False, False
    elif callee == "round":
        if count == 3:
            if args[0].strip() not in _ROUND_STRATEGIES:
                return False, False
            args = args[1:]
        elif count != 2:
            return False, False
    elif callee not in ("min", "max", "hypot"):
        return False, False

    if callee in _TRIG_TO_NUMBER:
        if all(_math_expr_check(arg, "any", depth)[0] for arg in args):
            return True, kind in (None, "number", "number-percentage", "any")
        return False, False
    if callee in _INVERSE_TRIG_TO_ANGLE:
        if kind not in (None, "angle", "any"):
            return False, False
        if all(_math_expr_check(arg, "number", depth)[0] for arg in args):
            return True, True
        return False, False
    if callee in _NUMBER_MATH_FUNCTIONS:
        arg_kind = "any" if callee == "sign" else "number"
        if all(_math_expr_check(arg, arg_kind, depth)[0] for arg in args):
            return True, kind in (None, "number", "number-percentage", "any")
        return False, False

    any_dim = kind in (None, "number", "number-percentage", "any")
    for arg in args:
        ok, sub_dim = _math_expr_check(arg, kind, depth)
        if not ok:
            return False, False
        any_dim = any_dim or sub_dim
    return True, any_dim


def _math_call(token: str, *, kind: str | None = None) -> bool:
    """One math function call (``calc()``, ``min()``, ...) with valid grammar and units."""
    paren = token.find("(")
    if paren <= 0 or token[:paren] not in _MATH_FUNCTIONS or not token.endswith(")"):
        return False
    ok, has_dim = _math_call_check(token[:paren], token[paren + 1:-1], kind)
    return ok and has_dim


def _substituted(value: str) -> bool:
    """A balanced value using var()/env(): valid at parse time, its result unknown here."""
    return _SUBSTITUTION_RE.search(value) is not None and _value_components(value) is not None


def _valid_unresolved(value: str, *, kind: str | None = None) -> bool:
    """A value CSS accepts but this module does not compute: var()/env(), or one math call."""
    if "(" not in value:
        return False
    components = _value_components(value)
    if components is None:
        return False
    if _SUBSTITUTION_RE.search(value) is not None:
        return True
    return len(components) == 1 and _math_call(components[0], kind=kind)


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
        return None if _valid_unresolved(value, kind="number-percentage") else _INVALID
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
        return 0.0 if _valid_unresolved(value, kind="length-percentage") else _INVALID  # calc(), var(): not computed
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
    tokens = value.split()
    if len(tokens) == 1:
        if value in _DISPLAY_KEYWORDS:
            return value
    elif len(tokens) <= 3 and len(set(tokens)) == len(tokens):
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
        return _math_call(token, kind="angle")
    match = _CSS_DIMENSION_RE.match(token)
    if match is None:
        return False
    number, unit = match.groups()
    return unit in _ANGLE_UNITS or (unitless_zero and not unit and _zero_mantissa(number))


def _scale_argument(token: str) -> tuple[bool, bool]:
    """``(valid, exactly zero)`` for a scale factor: a number or a percentage."""
    if "(" in token:
        return _math_call(token, kind="number-percentage"), False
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
    if _SUBSTITUTION_RE.search(value) is not None:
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
    if _SUBSTITUTION_RE.search(value) is not None:
        return None
    if len(components) > 3:
        return _INVALID
    parsed = [_scale_argument(component) for component in components]
    if not all(valid for valid, _zero in parsed):
        return _INVALID
    return True, parsed[0][1] or parsed[1 if len(parsed) > 1 else 0][1]


def _rotate_value(value: str) -> Any:
    """``rotate``: none | <angle> | [x | y | z | <number>{3}] && <angle>."""
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS:
        return None
    components = _value_components(value)
    if not components:
        return _INVALID
    if _SUBSTITUTION_RE.search(value) is not None:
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
    if _SUBSTITUTION_RE.search(value) is not None:
        return None
    if len(components) > 3:
        return _INVALID
    valid = all(
        _is_length(component, percentage=index < 2) for index, component in enumerate(components)
    )
    return (True, False) if valid else _INVALID


def _cascaded(ordered_decls: list[tuple[str, str, bool]], name: str, parse: Any) -> Any:
    """Parsed value of the winning declaration of ``name``, skipping invalid ones.

    A browser drops an invalid declaration at parse time, so it never
    overrides an earlier valid one. Returns None when no valid declaration exists.
    """
    result: Any = None
    important = False
    for decl_name, value, is_important in ordered_decls:
        if decl_name != name or (important and not is_important):
            continue
        parsed = parse(value)
        if parsed is _INVALID:
            continue
        result = parsed
        important = important or is_important
    return result


def _parse_style(style: str, sheet: str = "") -> _Style:
    """Resolve inline ``style`` text after the element's ``sheet`` declarations.

    ``sheet`` comes from ``_relevant_declarations``, which already removed its
    comments and resolved its escapes; only ``style`` is decoded here, so no
    text is unescaped twice (the pre-check decodes sheets once as well).
    """
    if "/*" in style:
        style = _CSS_COMMENT_RE.sub(" ", style)
    if "\\" in style:
        style = _CSS_ESCAPE_RE.sub(_css_unescape, style)
    if sheet:
        style = f"{sheet};{style}" if style else sheet
    decls: dict[str, str] = {}
    important: set[str] = set()
    ordered_decls: list[tuple[str, str, bool]] = []
    for part in _split_declarations(style.lower()):
        name, sep, value = part.partition(":")
        if not sep:
            continue
        name = name.strip()
        value = value.strip()
        stripped = _IMPORTANT_RE.sub("", value)
        is_important = stripped != value
        clean_val = stripped.strip()
        ordered_decls.append((name, clean_val, is_important))
        if name in important and not is_important:
            continue
        if is_important:
            important.add(name)
        decls[name] = clean_val
    if not decls:
        return _EMPTY_STYLE

    get = decls.get
    has_hidden_overflow = any(
        token in _HIDDEN_OVERFLOW
        for prop in _OVERFLOW_PROPS
        if prop in decls
        for token in decls[prop].split()
    )
    # Invalid display values are dropped, so they never displace a valid one.
    display = _cascaded(ordered_decls, "display", _display_value) if "display" in decls else None
    subtree_reason: str | None = None
    if display == "none":
        subtree_reason = REASON_DISPLAY_NONE
    elif get("mso-hide") == "all":
        subtree_reason = REASON_MSO_HIDE
    elif has_hidden_overflow and any(prop in decls and _is_zero(decls[prop]) for prop in _SIZE_PROPS):
        subtree_reason = REASON_ZERO_SIZE_CLIP
    elif (
        "clip" in decls
        and get("position") in ("absolute", "fixed")
        and _clip_rect_hidden(decls["clip"])
    ) or (
        "clip-path" in decls and _clip_path_hidden(decls["clip-path"])
    ):
        subtree_reason = REASON_CLIP_HIDDEN
    elif (
        "text-indent" in decls
        and has_hidden_overflow
        and get("white-space") == "nowrap"
        and _offscreen_indent(decls["text-indent"])
    ):
        subtree_reason = REASON_OFFSCREEN_INDENT
    # The walk cancels an off-screen indent on a box holding a <br>, so the
    # other hiding properties must still be resolved alongside it.
    if subtree_reason is not None and subtree_reason != REASON_OFFSCREEN_INDENT:
        return _Style(subtree_reason=subtree_reason)

    visibility: bool | None = None
    visibility_value = get("visibility")
    if visibility_value in ("hidden", "collapse"):
        visibility = True
    elif visibility_value == "visible":
        visibility = False

    # Resolve font-size, background-color, and background-image separately in
    # declaration + !important order so shorthands reset sub-properties properly
    # and a winning inherit/unset clears an earlier zero font-size.
    font_size: tuple[str, float] | Literal[False] | None = None
    font_size_imp = False
    bg_color: Any = _NOCHANGE
    bg_color_imp = False
    bg_image: bool | None = None  # True = active image/gradient, False = none
    bg_image_imp = False
    for name, val, is_imp in ordered_decls:
        if name == "font-size":
            if font_size_imp and not is_imp:
                continue
            if val in _INHERIT_KEYWORDS or val in ("larger", "smaller"):
                font_size = None
                if is_imp:
                    font_size_imp = True
            else:
                cand = _font_size_state(val)
                if cand is not None:
                    font_size = cand
                    if is_imp:
                        font_size_imp = True
        elif name == "font":
            if font_size_imp and not is_imp:
                continue
            if val in _INHERIT_KEYWORDS:
                font_size = None
                if is_imp:
                    font_size_imp = True
            else:
                cand = _font_shorthand_state(val)
                if cand is not None:
                    font_size = cand
                    if is_imp:
                        font_size_imp = True
        elif name == "background":
            has_img = "url(" in val or "gradient" in val or "image(" in val
            if not (bg_image_imp and not is_imp):
                bg_image = has_img
                if is_imp:
                    bg_image_imp = True
            if not (bg_color_imp and not is_imp):
                bg_color = _background_color(val)
                if is_imp:
                    bg_color_imp = True
        elif name == "background-color":
            if not (bg_color_imp and not is_imp):
                explicit_bg = _background_color(val)
                if explicit_bg is not _NOCHANGE:
                    bg_color = explicit_bg
                    if is_imp:
                        bg_color_imp = True
        elif name == "background-image":
            if not (bg_image_imp and not is_imp):
                bg_image = val not in ("none", "", *_INHERIT_KEYWORDS)
                if is_imp:
                    bg_image_imp = True

    bg: Any = _UNKNOWN if bg_image is True else bg_color

    fg = _foreground_color(decls["color"]) if "color" in decls else _NOCHANGE

    opacity = _cascaded(ordered_decls, "opacity", _opacity_value) if "opacity" in decls else None
    position = _cascaded(ordered_decls, "position", _position_value) if "position" in decls else None
    left = top = 0.0
    if position is not None:
        left = _cascaded(ordered_decls, "left", _offset_value) or 0.0
        top = _cascaded(ordered_decls, "top", _offset_value) or 0.0
    transform = scale_zero = False
    for name, parse in (
        ("transform", _transform_value),
        ("scale", _scale_value),
        ("translate", _translate_value),
        ("rotate", _rotate_value),
    ):
        if name in decls:
            applied = _cascaded(ordered_decls, name, parse)
            if applied is not None:
                transform = True
                scale_zero = scale_zero or applied[1]
    floated = bool(_cascaded(ordered_decls, "float", _float_value)) if "float" in decls else False

    if (
        subtree_reason is None and visibility is None and font_size is None and fg is _NOCHANGE
        and bg is _NOCHANGE and opacity is None and position is None and not transform
        and display is None and not floated
    ):
        return _EMPTY_STYLE
    return _Style(
        subtree_reason=subtree_reason, visibility=visibility, font_size=font_size, fg=fg, bg=bg,
        opacity=opacity, position=position, left=left, top=top, display=display, floated=floated,
        transform=transform, scale_zero=scale_zero,
    )


def _non_atomic_inline(display: str) -> bool:
    """Whether a valid display value makes a non-atomic inline box."""
    tokens = display.split()
    if len(tokens) == 1:
        return display in ("inline", "run-in", "ruby", "math")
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
    if fg is not None:
        if fg[3] <= 0.0:
            return REASON_COLOR_TRANSPARENT
        # A background is never assumed: both colours must be declared.
        if bg is not None and _colors_match(fg, bg):
            return REASON_MATCHING_BG_COLOR
    return None


def _string_end(css: str, index: int) -> int:
    """Index after the CSS string opened at ``index``; a newline ends a bad string."""
    closing = _STRING_END_RES[css[index]].search(css, index + 1)
    return len(css) if closing is None else closing.end()


def _comment_end(css: str, index: int) -> int:
    closing = css.find("*/", index + 2)
    return len(css) if closing < 0 else closing + 2


def _unconditional_at_rule(prelude: str) -> bool:
    """True for ``@media`` whose query list names a bare ``all`` / ``screen`` type."""
    name, _, queries = prelude.partition(" ")
    if name.lower() != "@media":
        return False
    return any(_MEDIA_TYPE_ONLY_RE.match(query.strip()) is not None for query in queries.split(","))


def _sheet_rules(css: str) -> list[tuple[str, str]] | None:
    """Unconditional style rules of one sheet as ``(selector list, declarations)``.

    One linear pass that skips strings and comments. A rule counts as
    unconditional at the top level or inside ``@media`` blocks that apply to
    every screen; every other at-rule block is skipped, including the rules
    nested in it. Returns None for a sheet that nests rules inside style
    rules, which this parser does not model.
    """
    css = css.replace("<!--", " ").replace("-->", " ")
    rules: list[tuple[str, str]] = []
    active = [True]
    length = len(css)
    start = 0
    position = 0
    while position < length:
        token = _SHEET_TOKEN_RE.search(css, position)
        if token is None:
            break
        index = token.start()
        char = css[index]
        if char == '"' or char == "'":
            position = _string_end(css, index)
            continue
        if char == "/":
            position = _comment_end(css, index)
            continue
        position = index + 1
        if char == ";":
            start = position
        elif char == "}":
            if len(active) > 1:
                active.pop()
            start = position
        else:
            prelude = css[start:index]
            if "/*" in prelude:
                prelude = _CSS_COMMENT_RE.sub(" ", prelude)
            prelude = " ".join(prelude.split())
            if prelude.startswith("@"):
                active.append(active[-1] and _unconditional_at_rule(prelude))
                start = position
                continue
            end = position
            while True:
                closing = _SHEET_BLOCK_END_RE.search(css, end)
                if closing is None:
                    end = length
                    break
                closer = css[closing.start()]
                if closer == "}":
                    end = closing.start()
                    break
                if closer == "{":
                    return None
                if closer == "/":
                    end = _comment_end(css, closing.start())
                else:
                    end = _string_end(css, closing.start())
            if active[-1] and prelude:
                rules.append((prelude, css[position:end]))
            start = position = min(end + 1, length)
    return rules


def _relevant_declarations(block: str) -> str:
    """Keep only the declarations the hiding checks read, CSS escapes resolved."""
    if "/*" in block:
        block = _CSS_COMMENT_RE.sub(" ", block)
    if "\\" in block:
        block = _CSS_ESCAPE_RE.sub(_css_unescape, block)
    kept = [
        part.strip()
        for part in _split_declarations(block)
        if part.partition(":")[0].strip().lower() in _SHEET_PROPS
    ]
    return ";".join(kept)


def _split_selectors(prelude: str) -> list[str]:
    if "(" not in prelude and "[" not in prelude:
        return prelude.split(",")
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(prelude):
        if char in "([":
            depth += 1
        elif char in ")]":
            if depth:
                depth -= 1
        elif char == "," and depth == 0:
            parts.append(prelude[start:index])
            start = index + 1
    parts.append(prelude[start:])
    return parts


def _specificity(selector: str) -> tuple[int, int, int]:
    """(ids, classes, types) specificity of one complex selector.

    ``:is()``, ``:not()`` and ``:has()`` count as their most specific
    argument, ``:where()`` as nothing, any other functional pseudo-class as
    one class.
    """
    # An attribute selector counts as a class; replacing it also removes any
    # brackets, commas and parentheses in its value from the scan below.
    return _selector_specificity(_ATTR_SELECTOR_RE.sub(".a", selector))


def _selector_specificity(text: str) -> tuple[int, int, int]:
    ids = classes = types = 0
    plain: list[str] = []
    position = 0
    while True:
        function = _FUNCTIONAL_PSEUDO_RE.search(text, position)
        if function is None:
            plain.append(text[position:])
            break
        plain.append(text[position : function.start()])
        depth = 1
        end = function.end()
        while end < len(text) and depth:
            if text[end] == "(":
                depth += 1
            elif text[end] == ")":
                depth -= 1
            end += 1
        name = function.group(1).lower()
        if name in ("is", "not", "has", "matches", "-webkit-any", "-moz-any"):
            inner = text[function.end() : end - 1 if depth == 0 else end]
            best = max(_selector_specificity(part) for part in _split_selectors(inner))
            ids, classes, types = ids + best[0], classes + best[1], types + best[2]
        elif name != "where":
            classes += 1
        position = end
    rest = " ".join(plain)
    return (
        ids + len(_ID_SELECTOR_RE.findall(rest)),
        classes + len(_CLASS_SELECTOR_RE.findall(rest)) + len(_PSEUDO_CLASS_RE.findall(rest)),
        types + len(_TYPE_SELECTOR_RE.findall(rest)),
    )


def _backtracking_combinators(selector: str) -> tuple[int, int]:
    """Counts of descendant and general-sibling combinators, never under-counted.

    Lexbor retries every ancestor (or earlier sibling) for each of them, so a
    selector's worst-case matching cost grows with the number of ways to pick
    that many ancestors from the tree depth.
    """
    text = _COMBINATOR_SPACE_RE.sub(r"\1", _ATTR_SELECTOR_RE.sub("", selector).strip())
    # :has() scans each candidate's subtree, which sums to one ancestor walk per element.
    return len(_WHITESPACE_RE.findall(text)) + text.lower().count(":has("), text.count("~")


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


def _sheet_styles(tree: Any) -> dict[int, str]:
    """Map element ``mem_id`` to its sheet declarations in cascade order.

    Selector matching is Lexbor's, so combinators, attribute selectors and
    static pseudo-classes resolve as written; dynamic pseudo-classes match
    nothing and pseudo-element selectors are skipped (they style generated
    boxes, not the element's text). A rule with a selector Lexbor cannot parse
    is dropped whole, as a browser drops it. Returns ``{}`` when a sheet nests
    rules or any work bound is exceeded (the aggregate declaration bytes
    included). Declarations are returned with escapes already resolved.
    """
    rules: list[tuple[list[str], str]] = []
    selector_count = 0
    for sheet in tree.css("style"):
        media = sheet.attributes.get("media")
        if media and not _unconditional_at_rule("@media " + " ".join(media.split())):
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
            selectors = [selector.strip() for selector in _split_selectors(prelude)]
            if any(len(selector) > _MAX_SELECTOR_LENGTH for selector in selectors):
                return {}  # skipping one rule could drop the override that reveals text
            if not all(selectors):
                continue  # an empty selector voids the rule
            selectors = [s for s in selectors if _PSEUDO_ELEMENT_RE.search(s) is None]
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
        # Each match copies the rule's declarations into an element's style text.
        declaration_bytes += len(found) * len(declarations.encode("utf-8"))
        if matches > _MAX_SHEET_MATCHES or declaration_bytes > _MAX_SHEET_DECL_BYTES:
            return {}
        for key, node in found:
            matched.setdefault(node.mem_id, []).append((key, declarations))
    return {
        mem_id: ";".join(declarations for _key, declarations in sorted(items))
        for mem_id, items in matched.items()
    }


def strip_hidden_from_tree(tree: Any, stats: HiddenTextStats) -> bool:
    """Remove hidden text from a parsed Lexbor tree in place.

    Iterative O(N) pre-order walk with an explicit stack (deeply nested mail
    must not hit the Python recursion limit). Returns True if the tree changed.
    """
    root = tree.root
    if root is None:
        return False

    sheet_styles = _sheet_styles(tree)
    style_cache: dict[tuple[str, str], _Style] = {}
    text_remove: list[Any] = []
    subtree_remove: list[Any] = []
    prune: list[Any] = []

    # Stack entries: (element, vis_hidden, fs_px, fs_factor, fg, bg, opacity,
    # parent_opacity, x, y, fixed_cb, blockifies, parent_display) inherited from the parent.
    # fs_px is the computed font size in pixels, or None when it is not known;
    # fs_factor is then the product of the relative sizes declared since the
    # last size that was known or not computable. opacity is the ancestors'
    # product and parent_opacity the parent's own (``opacity: inherit``), both
    # exact Fractions; (x, y) the parent's position from summed left/top
    # offsets; fixed_cb the position of the box that contains position:fixed
    # descendants (the viewport, or the nearest transformed ancestor);
    # blockifies whether the parent lays its children out as flex/grid items;
    # parent_display the parent's resolved display value (for ``display: inherit``).
    stack: list[tuple[
        Any, bool, float | None, float, Any, Any, Fraction, Fraction, float, float, tuple[float, float], bool, str,
    ]] = [(root, False, None, 1.0, None, None, _ONE, _ONE, 0.0, 0.0, (0.0, 0.0), False, "block")]
    while stack:
        (
            node, vis_hidden, fs_px, fs_factor, fg, bg, opacity, parent_opacity, x, y, fixed_cb, blockifies,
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

        subtree_reason: str | None = None
        if attrs or sheet_text:
            inline_style = attrs.get("style") or ""
            if inline_style or sheet_text:
                # Sheet declarations first: inline wins unless the sheet says !important.
                key = (sheet_text or "", inline_style)
                style = style_cache.get(key)
                if style is None:
                    style = style_cache[key] = _parse_style(inline_style, sheet_text or "")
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
                if size is False:
                    fs_px, fs_factor = None, 1.0
                elif size is not None:
                    kind, number = size
                    if kind == "px":
                        fs_px, fs_factor = number, 1.0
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
                    fg = new_fg
                new_bg = style.bg
                if new_bg is _NOCHANGE:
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
                    child, vis_hidden, fs_px, fs_factor, fg, bg, opacity, own_opacity, x, y, fixed_cb,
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
