"""CSS tokenization, constants, regexes, and reason labels for hidden-text filtering."""

from __future__ import annotations

import re
from collections.abc import Iterator
from decimal import ROUND_CEILING, Context, Decimal
from fractions import Fraction
from typing import Any


REASON_DISPLAY_NONE = "css_display_none"


REASON_NOT_RENDERED = "html_not_rendered"


REASON_CONTENT_VISIBILITY = "css_content_visibility_hidden"


REASON_HIDDEN_ATTR = "html_hidden_attr"


REASON_MSO_HIDE = "css_mso_hide"


REASON_OPACITY_ZERO = "css_opacity_zero"


REASON_OPACITY_LOW = "css_opacity_low"


REASON_OFFSCREEN_POSITION = "css_offscreen_position"


REASON_TRANSFORM_SCALE_ZERO = "css_transform_scale_zero"


REASON_TRANSFORM_SCALE_LOW = "css_transform_scale_low"


REASON_VISIBILITY_HIDDEN = "css_visibility_hidden"


REASON_FONT_SIZE_ZERO = "css_font_size_zero"


REASON_FONT_SIZE_TINY = "css_font_size_tiny"


REASON_ZERO_SIZE_CLIP = "css_zero_size_clip"


REASON_CLIP_HIDDEN = "css_clip_hidden"


REASON_OFFSCREEN_INDENT = "css_offscreen_indent"


REASON_COLOR_TRANSPARENT = "css_color_transparent"


REASON_MATCHING_BG_COLOR = "css_matching_bg_color"


_MAX_COLOR_DISTANCE_SQUARED = 25  # Euclidean RGB distance <= 5


_MAX_PRECHECK_COLOR_PAIRS = 4096


# Text at or below this size is unreadable in a mail client. Legitimate small
# print starts around 8px; spammers hide salt at 1px.
_MAX_TINY_FONT_PX = 2.0


_MAX_TINY_SCALED_PX = Decimal(2)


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


# Scale factors are rounded up at bounded precision, so a product never makes
# readable text look smaller than it is and a hostile digit count stays cheap.
_SCALE_CONTEXT = Context(prec=60, rounding=ROUND_CEILING, traps=[])


_SCALE_LIMIT = Decimal("0.05")


_UNIT_SCALE = Decimal(1)


_ZERO_SCALE = Decimal(0)


_MIN_SCALE, _MAX_SCALE = Decimal("1e-999999"), Decimal("1e999999")


_SCALE_DIGITS = 65


_Axes = tuple[Decimal, Decimal]


_UNIT_AXES: _Axes = (_UNIT_SCALE, _UNIT_SCALE)


# A box offset this far up or left of its containing block is off screen.
_OFFSCREEN_PX = -1000.0


# The widest containing block and viewport an offset or box size is read for: 100%
# and 100vw lie anywhere from 0 to these. The first is past any screen, but still
# leaves a box at 50% with a child at -9999px off screen.
_MAX_BLOCK_PX = 16_000


_MAX_VIEWPORT_PX = 200_000


# CSS clamps an out-of-range number instead of dropping it; lengths saturate here.
_MAX_CSS_LENGTH = 1e30


_FLOAT_SIDES = frozenset({"left", "right", "inline-start", "inline-end"})


def _fold_case(text: str) -> str:
    """Lower ``text`` so that plain patterns match what ``re.IGNORECASE`` ones match in it.

    The result has the length of ``text``, so an offset means the same in both.
    ``str.lower()`` alone keeps neither promise: it turns U+0130 into two
    characters, and leaves U+0131 and U+017F, which ``re`` equates with "i" and "s".
    """
    if not text.isascii():
        text = text.replace("\u0130", "i").replace("\u0131", "i").replace("\u017f", "s")
    return text.lower()


# Stage 1 pre-check: any inline construct the DOM walk could act on, plus the
# encodings (entities, CSS escapes, CSS comments) that could disguise one.
# Colour-based hiding is covered by the stage 2 scan (see _colors_may_hide).
# Each entry is a literal and the pattern that must follow it, if any. Nearly all
# mail holds few of the literals, and finding one is far cheaper than a regex
# scan. A pattern starts with its literal and looks behind only after it, which
# lets ``re`` skip to the literal too. All of them read _fold_case() text.
_OFFSET_TAIL = r"\s*:\s*(?:-|[a-z]+\()"


_HIDDEN_TRIGGERS: tuple[tuple[str, re.Pattern[str] | None], ...] = tuple(
    (literal, re.compile(literal + tail) if tail else None)
    for literal, tail in (
        # Font math and relative sizes can be tiny at any written magnitude.
        ("font", r"(?:-size)?\s*:"),
        ("display", r"\s*:\s*none"),
        ("hidden", r"(?<!\whidden)\b"),
        ("mso-hide", ""),
        ("opacity", r"\s*:"),
        ("visibility", r"\s*:\s*collapse"),
        ("content-visibility", r"\s*:"),
        ("left", r"(?<![\w-]left)" + _OFFSET_TAIL),
        ("top", r"(?<![\w-]top)" + _OFFSET_TAIL),
        ("margin", r"(?<![\w-]margin)(?:(?:-left|-top)" + _OFFSET_TAIL + r"|\s*:[^;\"'<>}:(\\/-]*+[-(\\/])"),
        ("text-indent", _OFFSET_TAIL),
        ("scale", ""),
        ("matrix", r"(?:3d)?\("),
        ("translate", r"(?<![\w-]translate)(?:(?:[xyz]|3d)?\s*\(|\s*:)"),
        ("zoom", r"\s*:"),
        ("filter", r"\s*:"),
        ("mask", r"(?:-image)?\s*:"),
        ("clip", r"(?<!\wclip)\b"),
        ("-webkit-text-fill-color", r"\s*:"),
        ("transparent", r"\b"),
        ("currentcolor", r"\b"),
        ("rgba", r"\s*\("),
        ("hsla", r"\s*\("),
        # An unquoted style, or one with an entity, an escape or a comment.
        # Possessive, so an unterminated quote is scanned once.
        ("style", r"""\s*=\s*(?:[^"'\s>]"""
                  r"""|"[^"&\\/]*+(?:/(?!\*)[^"&\\/]*+)*+(?:[&\\]|/\*)"""
                  r"""|'[^'&\\/]*+(?:/(?!\*)[^'&\\/]*+)*+(?:[&\\]|/\*))"""),
    )
)


# ``title``, ``noscript``, ``template``: the walk removes their text from
# ``<head>``, where nh3 would keep it although a mail client never shows it.
# The other tags are hidden, or shown only as a fallback, by the client itself.
_HIDDEN_TAG_RE = re.compile(r"<(?:title|noscript|template|dialog|datalist|noembed|noframes|rp|iframe)\b")


# ``inset`` or one of its longhands, and the colon that makes it a declaration. A
# name without one is matched too, so that "inset-inset-..." is read only once.
_INSET_RE = re.compile(r"inset(?:-[a-z-]++)?+(\s*+:)?")


def _has_hidden_trigger(folded: str) -> bool:
    """Stage 1 pre-check on ``_fold_case()`` text."""
    for literal, pattern in _HIDDEN_TRIGGERS:
        start = folded.find(literal)
        if start >= 0 and (pattern is None or pattern.search(folded, start) is not None):
            return True
    if _HIDDEN_TAG_RE.search(folded) is not None:
        return True
    return "inset" in folded and any(match[1] for match in _INSET_RE.finditer(folded))


# Where a _COLOR_DECL_RE match can start, in _fold_case() text.
_COLOR_NAME_RE = re.compile(r"background|bgcolor|color|link|text")


_COLOR_DECL_RE = re.compile(
    r"(?<![\w-])(?:(background(?:-color|-image)?)|color)\s*:\s*([^;\"'<>]{1,200})"
    # An attribute value, then the character after it: the pre-check uses the
    # value only when that character shows it is complete (see _colors_may_hide).
    # HTML attribute tokenization uses ASCII whitespace only; \s would swallow
    # U+00A0 that Lexbor keeps in an unquoted legacy colour value.
    r"|(?<![\w-])(bgcolor|color|text|link)[ \t\n\f\r]*=[ \t\n\f\r]*([\"']?)([^\"' \t\n\f\r>&]{0,64})(.?)",
    re.IGNORECASE | re.DOTALL,
)


_STYLE_OPEN_RE = re.compile(r"<style\b", re.IGNORECASE)


# A tag whose end does not depend on error recovery: its attributes are plain or
# fully quoted. Possessive, so a tag left open is scanned once, whatever its length.
_PLAIN_TAG_RE = re.compile(
    r"""</?([a-z][^ \t\n\r\f/>"'<=]*+)"""
    r"""(?:[ \t\n\r\f/]++|[^ \t\n\r\f/>"'<=]++"""
    r"""(?:[ \t\n\r\f]*+=[ \t\n\r\f]*+(?:"[^"]*+"|'[^']*+'|[^ \t\n\r\f"'<>`]++))?+)*+>""",
    re.IGNORECASE,
)


_COMMENT_END_RE = re.compile(r"--!?>")


# Markup in these is text, so a tag or comment in them can hide where a sheet starts.
_TEXT_ONLY_TAGS = frozenset({
    "script", "textarea", "title", "xmp", "plaintext", "iframe", "noembed", "noframes", "noscript", "template",
})


# ASCII only, as in HTML: "</ſtyle>" and a no-break space do not close the sheet.
_STYLE_CLOSE_RE = re.compile(r"</style[ \t\n\r\f]*>", re.IGNORECASE | re.ASCII)


# ``&``: a sheet inside <svg>/<math> has its character references decoded by
# the parser, so its raw text is not what the walk will see.
_STYLE_BLOCK_UNSAFE_RE = re.compile(r"[<>\"'&]")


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


# Media queries that hold on every screen.
_SCREEN_QUERIES = frozenset({"all", "screen", "only all", "only screen", "not print"})


# Properties the hiding checks read; other sheet declarations are dropped.
_SHEET_PROPS = frozenset({
    "display", "mso-hide", "opacity", "visibility", "font", "font-size", "color",
    "background", "background-color", "background-image", "background-size",
    "background-repeat", "background-position", "background-position-x",
    "background-position-y", "background-attachment", "clip", "clip-path",
    "position", "text-indent", "white-space", "overflow", "overflow-x",
    "overflow-y", "max-height", "height", "width", "max-width", "left", "top",
    "transform", "scale", "translate", "rotate", "float", "zoom", "right", "bottom",
    "inset", "inset-inline", "inset-block", "inset-inline-start", "inset-block-start",
    "inset-inline-end", "inset-block-end", "filter", "-webkit-filter", "content-visibility",
    "min-width", "min-height", "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "-webkit-text-fill-color", "background-clip", "-webkit-background-clip", "text-shadow",
    "-webkit-text-stroke", "-webkit-text-stroke-width", "-webkit-text-stroke-color",
    "mask", "mask-image", "-webkit-mask", "-webkit-mask-image",
})


_PROPERTY_ALIASES = {
    "-webkit-filter": "filter",
    "-webkit-background-clip": "background-clip",
    "-webkit-mask": "mask",
    "-webkit-mask-image": "mask-image",
}


# The longhand state each shorthand (or property with more than one state) sets.
_PADDING_PROPS = ("padding-top", "padding-right", "padding-bottom", "padding-left")
_MARGIN_PROPS = ("margin-top", "margin-right", "margin-bottom", "margin-left")


_INSET_SIDES = {
    "inset": ("top", "right", "bottom", "left"), "inset-block": ("top", "bottom"), "inset-inline": ("left", "right"),
    "inset-block-start": ("top",), "inset-block-end": ("bottom",),
    "inset-inline-start": ("left",), "inset-inline-end": ("right",),
    **{side: (side,) for side in ("top", "right", "bottom", "left")},
}


_EXPANDED_PROPS = {
    "font": ("font-size",),
    "overflow": ("overflow-x", "overflow-y"),
    "padding": _PADDING_PROPS,
    "margin": _MARGIN_PROPS,
    "-webkit-text-stroke": ("-webkit-text-stroke-width", "-webkit-text-stroke-color"),
    "color": ("color", "author-color"),
    "background": (
        "background-layers", "background-color", "author-background", "background-clip",
        "background-size", "background-repeat", "background-position-x",
        "background-position-y", "background-attachment",
    ),
    "background-image": ("background-layers",),
    "background-color": ("background-color", "author-background"),
    "background-position": ("background-position-x", "background-position-y"),
    "mask": ("mask-image",),
    "mask-image": ("mask-image",),
    **{prop: tuple(state for side in sides for state in (side, side + "-set"))
       for prop, sides in _INSET_SIDES.items()},
}


_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\n\r\f])?|\\(.)", re.DOTALL)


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


_OFFSET_UNIT_PX = (
    {unit: pixels for unit, pixels in _ABSOLUTE_FONT_UNIT_PX.items() if unit}
    | {unit: 16.0 * factor for unit, factor in _RELATIVE_FONT_UNIT_FACTOR.items() if unit != "%"}
)


_INVALID: Any = object()  # a declaration CSS drops at parse time


_INHERIT: Any = object()  # ``opacity: inherit``: the parent's own opacity


_REVERT_LAYER: Any = object()  # ``revert-layer``: the value the layers below leave


_ASCII_WHITESPACE = " \t\n\f\r"


_ATTR_VALUE_END = frozenset(("", ">", *_ASCII_WHITESPACE))


_MAX_NAMED_COLOR_LEN = 20  # "lightgoldenrodyellow"


_INHERIT_KEYWORDS = frozenset({"inherit", "unset", "revert", "revert-layer"})


_HIDDEN_OVERFLOW = frozenset({"hidden", "clip"})


_SIZE_PROPS = ("max-height", "height", "width", "max-width")


_MIN_SIZE_PROPS = ("min-width", "min-height")


_OVERFLOW_PROPS = ("overflow", "overflow-x", "overflow-y")


# A font size that depends on the parent is evaluated again for each parent size,
# so one with more operands and operations than this is not computed.
_MAX_PARENT_MATH_STEPS = 32


# Sentinels for inherited colour state.
_CURRENT_COLOR: Any = object()


_NOCHANGE: Any = object()  # declaration absent / inherits


_UNKNOWN = None  # declared but not a colour we can reason about


# A valid text colour that is not computed; None is the initial colour, which is opaque.
_UNKNOWN_TEXT: Any = object()


# Text at or below this alpha is transparent.
_MAX_LOW_ALPHA = 0.05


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


_MAX_MATH_FLOAT = 1e300


_MATH_TOKEN = re.compile(rf"[ \r\n\t\f]++|{_CSS_NUMBER}(?:[a-z]++|%)?|[-a-z][-a-z0-9]*|.", re.DOTALL)


_IDENT_START = rf"(?:[a-z_\x80-\U0010ffff]|{_ESCAPE})"


_FAMILY_IDENT = re.compile(rf"(?:--|-?{_IDENT_START})(?:[\w\-\x80-\U0010ffff]++|{_ESCAPE})*+", re.I)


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


_BACKGROUND_BOXES = frozenset({"border-box", "padding-box", "content-box", "text", "border-area"})


def _comment_end(css: str, index: int) -> int:
    closing = css.find("*/", index + 2)
    return len(css) if closing < 0 else closing + 2


def _identifier_text(value: str) -> str:
    """Resolve a CSS identifier's escapes; one that names no character becomes U+FFFD."""
    def unescape(match: re.Match[str]) -> str:
        char = _css_unescape(match)
        return char if char and char != "\0" and not "\ud800" <= char <= "\udfff" else "\ufffd"

    return _CSS_ESCAPE_RE.sub(unescape, value)
