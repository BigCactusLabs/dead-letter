"""Pre-sanitization removal of text hidden from human readers.

Hidden HTML text (``display:none``, zero font size, white-on-white, ...) and
Unicode Tag characters are invisible in a mail client but fully visible to a
model reading the converted Markdown, which makes them a prompt-injection
channel. This filter runs before ``sanitize_html`` because sanitization drops
the ``style`` and ``hidden`` attributes the detection depends on.

Only inline ``style`` declarations and HTML attributes are inspected;
``<style>`` sheets and class rules are out of scope.

Security invariant: this module reports a count and reason labels only. It
never records, logs, or returns the text it removed.
"""

from __future__ import annotations

import colorsys
import math
import re
from dataclasses import dataclass, field
from typing import Any

from dead_letter.core import _html_parser

REASON_DISPLAY_NONE = "css_display_none"
REASON_HIDDEN_ATTR = "html_hidden_attr"
REASON_MSO_HIDE = "css_mso_hide"
REASON_OPACITY_ZERO = "css_opacity_zero"
REASON_VISIBILITY_HIDDEN = "css_visibility_hidden"
REASON_FONT_SIZE_ZERO = "css_font_size_zero"
REASON_ZERO_SIZE_CLIP = "css_zero_size_clip"
REASON_CLIP_HIDDEN = "css_clip_hidden"
REASON_OFFSCREEN_INDENT = "css_offscreen_indent"
REASON_COLOR_TRANSPARENT = "css_color_transparent"
REASON_MATCHING_BG_COLOR = "css_matching_bg_color"
REASON_UNICODE_TAG = "unicode_tag_smuggling"

_MAX_COLOR_DISTANCE_SQUARED = 25  # Euclidean RGB distance <= 5
_MAX_PRECHECK_COLOR_PAIRS = 4096

_UNICODE_TAG_RE = re.compile("[\U000e0000-\U000e007f]+")

# Stage 1 pre-check: any inline construct the DOM walk could act on, plus the
# encodings (entities, CSS escapes, CSS comments) that could disguise one.
# Colour-based hiding is covered by the stage 2 scan below. Possessive
# quantifiers keep the ``style`` branch linear on unterminated quotes.
_MAY_CONTAIN_HIDDEN_RE = re.compile(
    r"display\s*:\s*none"
    r"|\bhidden\b"
    r"|visibility\s*:\s*collapse"
    r"|mso-hide"
    r"|opacity\s*:"
    r"|font(?:-size)?\s*:\s*[^;\"'<>]{0,80}?(?<![\w.#])[+-]?(?:0|\.0)"
    r"|\bclip(?:-path)?\b"
    r"|text-indent\s*:\s*-"
    r"|transparent\b"
    r"|(?:rgba|hsla)\s*\("
    r"|style\s*=\s*(?:[^\"'\s>]|\"(?:[^\"&\\/]|/(?!\*))*+(?:[&\\]|/\*)|'(?:[^'&\\/]|/(?!\*))*+(?:[&\\]|/\*))",
    re.IGNORECASE,
)
_COLOR_DECL_RE = re.compile(
    r"(?<![\w-])(?:(background(?:-color)?)|color)\s*:\s*([^;\"'<>]{1,200})"
    r"|(?<![\w-])(bgcolor|color|text)\s*=\s*[\"']?\s*([^\"'\s>]{1,64})",
    re.IGNORECASE,
)

_STYLE_OPEN_RE = re.compile(r"<style\b[^>]{0,200}>", re.IGNORECASE)
_STYLE_CLOSE_RE = re.compile(r"</style\s*>", re.IGNORECASE)
_STYLE_BLOCK_UNSAFE_RE = re.compile(r"[<>\"']")

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/|/\*.*\Z", re.DOTALL)
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?|\\(.)", re.DOTALL)
_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$")
_ZERO_LENGTH_RE = re.compile(r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:[a-z]{1,4}|%)?$")
_NUMBER_UNIT_RE = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+))([a-z]{0,4}|%)$")
_RECT_RE = re.compile(r"rect\(([^)]*)\)")
_INSET_RE = re.compile(r"inset\(([^)]*)\)")
_FUNC_COLOR_RE = re.compile(r"^(rgba?|hsla?)\(([^)]*)\)$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_BG_TOKEN_RE = re.compile(r"[a-z-]+\([^)]*\)|[^\s,/]+")

_RELATIVE_FONT_UNITS = frozenset({"em", "%", "ex", "ch", "lh", "cap", "ic"})
_INHERIT_KEYWORDS = frozenset({"inherit", "unset", "revert", "revert-layer"})
_HIDDEN_OVERFLOW = frozenset({"hidden", "clip"})
_SIZE_PROPS = ("max-height", "height", "width", "max-width")
_OVERFLOW_PROPS = ("overflow", "overflow-x", "overflow-y")

# Not rendered as body text; nh3 owns their removal.
_SKIP_TAGS = frozenset({"head", "style", "script", "title", "template"})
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
    font_size: bool | None = None  # True zero, False positive, None inherit
    fg: Any = _NOCHANGE
    bg: Any = _NOCHANGE


_EMPTY_STYLE = _Style()


def strip_unicode_tags(text: str, stats: HiddenTextStats | None = None) -> str:
    """Remove Unicode Tag characters (U+E0000..U+E007F); count one per run."""
    if not text:
        return text
    cleaned, runs = _UNICODE_TAG_RE.subn("", text)
    if runs and stats is not None:
        stats.count += runs
        stats.reasons.add(REASON_UNICODE_TAG)
    return cleaned


def may_contain_hidden_html(html: str) -> bool:
    """Cheap, conservative pre-check; False guarantees the DOM walk is a no-op."""
    if not html:
        return False
    scan_text = _without_style_sheets(html)
    if scan_text is None:
        return True
    if _MAY_CONTAIN_HIDDEN_RE.search(scan_text) is not None:
        return True
    return _colors_may_hide(scan_text)


def _without_style_sheets(html: str) -> str | None:
    """Drop ``<style>`` sheet bodies from the pre-check text in strictly O(N).

    Returns ``None`` on any ambiguous or malformed ``<style>`` boundary so the
    caller routes conservatively to the linear DOM walk without quadratic copies.
    """
    pieces: list[str] = []
    position = 0
    for opening in _STYLE_OPEN_RE.finditer(html):
        if opening.start() < position:
            continue
        close = _STYLE_CLOSE_RE.search(html, opening.end())
        if close is None:
            return None
        inner = html[opening.end():close.start()].strip()
        if inner.startswith("<!--"):
            inner = inner[4:]
        if inner.endswith("-->"):
            inner = inner[:-3]
        if _STYLE_BLOCK_UNSAFE_RE.search(inner) is not None:
            return None
        pieces.append(html[position:opening.start()])
        position = close.end()
    if not pieces:
        return html
    pieces.append(html[position:])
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


def _parse_color(value: str, *, legacy: bool = False) -> Color | None:
    """Parse a CSS colour to ``(r, g, b, alpha)``; None when not understood."""
    value = value.strip()
    if not value:
        return None
    if value == "transparent":
        return (0, 0, 0, 0.0)
    named = _NAMED_COLORS.get(value)
    if named is not None:
        return (*named, 1.0)
    if value[0] == "#" or legacy:
        digits = value[1:] if value[0] == "#" else value
        if not _HEX_RE.match(digits):
            return None
        if len(digits) in (3, 4) and value[0] == "#":
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) == 6:
            return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16), 1.0)
        if len(digits) == 8 and value[0] == "#":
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


def _background_color(value: str) -> Any:
    """Resolve a ``background``/``background-color`` value to a colour state."""
    if "url(" in value or "gradient" in value or "image(" in value:
        return _UNKNOWN
    if value in _INHERIT_KEYWORDS or value in ("none", "transparent", ""):
        return _NOCHANGE
    color = _parse_color(value)
    if color is None:
        saw_unknown = False
        for token in _BG_TOKEN_RE.findall(value):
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
    for bg_prop, css_value, attr_name, attr_value in _COLOR_DECL_RE.findall(html):
        if attr_name:
            color = _parse_color(attr_value.lower(), legacy=True)
            if color is None:
                continue
            if attr_name.lower() == "bgcolor":
                backgrounds.add(color)
            elif color[3] <= 0.0:
                return True
            else:
                foregrounds.add(color)
            continue
        if len(css_value) >= 200:
            return True
        value = _IMPORTANT_RE.sub("", css_value.lower()).strip()
        if bg_prop:
            for token in _BG_TOKEN_RE.findall(value):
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


def _font_size_state(value: str) -> bool | None:
    """True: zero. False: explicitly positive. None: inherits/relative."""
    if value in _INHERIT_KEYWORDS or value in ("larger", "smaller") or not value:
        return None
    parsed = _number_unit(value)
    if parsed is None:
        return False  # keyword sizes, calc(), var(), initial: assume visible
    number, unit = parsed
    if number == 0:
        return True
    if number < 0 or unit in _RELATIVE_FONT_UNITS:
        return None  # invalid, or relative to the inherited size
    return False


def _font_shorthand_state(value: str) -> bool | None:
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


def _clip_rect_hidden(value: str) -> bool:
    match = _RECT_RE.search(value)
    if match is None:
        return False
    tokens = [token for token in re.split(r"[\s,]+", match.group(1).strip()) if token]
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
    match = _INSET_RE.search(value)
    if match is None:
        return False
    tokens = match.group(1).split(" round", 1)[0].split()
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


def _parse_style(style: str) -> _Style:
    if "/*" in style:
        style = _CSS_COMMENT_RE.sub(" ", style)
    if "\\" in style:
        style = _CSS_ESCAPE_RE.sub(_css_unescape, style)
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
    subtree_reason: str | None = None
    if get("display") == "none":
        subtree_reason = REASON_DISPLAY_NONE
    elif get("mso-hide") == "all":
        subtree_reason = REASON_MSO_HIDE
    elif "opacity" in decls and _is_zero(decls["opacity"]):
        subtree_reason = REASON_OPACITY_ZERO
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
    if subtree_reason is not None:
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
    font_size: bool | None = None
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

    if visibility is None and font_size is None and fg is _NOCHANGE and bg is _NOCHANGE:
        return _EMPTY_STYLE
    return _Style(visibility=visibility, font_size=font_size, fg=fg, bg=bg)


def _text_hidden_reason(vis_hidden: bool, fs_zero: bool, fg: Any, bg: Any) -> str | None:
    if vis_hidden:
        return REASON_VISIBILITY_HIDDEN
    if fs_zero:
        return REASON_FONT_SIZE_ZERO
    if fg is not None:
        if fg[3] <= 0.0:
            return REASON_COLOR_TRANSPARENT
        # A background is never assumed: both colours must be declared.
        if bg is not None and _colors_match(fg, bg):
            return REASON_MATCHING_BG_COLOR
    return None


def strip_hidden_from_tree(tree: Any, stats: HiddenTextStats) -> bool:
    """Remove hidden text from a parsed Lexbor tree in place.

    Iterative O(N) pre-order walk with an explicit stack (deeply nested mail
    must not hit the Python recursion limit). Returns True if the tree changed.
    """
    root = tree.root
    if root is None:
        return False

    style_cache: dict[str, _Style] = {}
    text_remove: list[Any] = []
    subtree_remove: list[Any] = []
    prune: list[Any] = []

    # Stack entries: (element, vis_hidden, fs_zero, fg, bg) inherited from the parent.
    stack: list[tuple[Any, bool, bool, Any, Any]] = [(root, False, False, None, None)]
    while stack:
        node, vis_hidden, fs_zero, fg, bg = stack.pop()
        tag = node.tag
        if tag in _SKIP_TAGS:
            continue
        attrs = node.attributes

        subtree_reason: str | None = None
        if attrs:
            style_text = attrs.get("style")
            if style_text:
                style = style_cache.get(style_text)
                if style is None:
                    style = style_cache[style_text] = _parse_style(style_text)
            else:
                style = _EMPTY_STYLE
            subtree_reason = style.subtree_reason
            if subtree_reason == REASON_OFFSCREEN_INDENT and node.css_first("br") is not None:
                subtree_reason = None
            if subtree_reason is None and "hidden" in attrs:
                subtree_reason = REASON_HIDDEN_ATTR

            if subtree_reason is None:
                if style.visibility is not None:
                    vis_hidden = style.visibility
                if style.font_size is not None:
                    fs_zero = style.font_size
                new_fg = style.fg
                if new_fg is _NOCHANGE:
                    attr_fg = attrs.get("color") if tag == "font" else (
                        attrs.get("text") if tag == "body" else None
                    )
                    if attr_fg:
                        new_fg = _parse_color(attr_fg.lower(), legacy=True)
                if new_fg is not _NOCHANGE:
                    fg = new_fg
                new_bg = style.bg
                if new_bg is _NOCHANGE:
                    attr_bg = attrs.get("bgcolor")
                    if attr_bg:
                        parsed_bg = _parse_color(attr_bg.lower(), legacy=True)
                        if parsed_bg is None or 0.0 < parsed_bg[3] < 1.0:
                            new_bg = _UNKNOWN
                        elif parsed_bg[3] > 0.0:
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

        reason = _text_hidden_reason(vis_hidden, fs_zero, fg, bg)
        if reason is not None:
            if tag in _REPLACED_TAGS:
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
                stack.append((child, vis_hidden, fs_zero, fg, bg))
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
