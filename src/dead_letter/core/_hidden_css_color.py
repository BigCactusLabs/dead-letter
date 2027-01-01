"""CSS color, gradient, image, and background parsing for hidden-text filtering."""

from __future__ import annotations

import colorsys
import math
import re
from collections.abc import Sequence
from typing import Any

from dead_letter.core._hidden_css_tokens import (
    _ANGLE_UNITS,
    _ASCII_WHITESPACE,
    _ATTR_VALUE_END,
    _BACKGROUND_BOXES,
    _COLOR_DECL_RE,
    _COLOR_NAME_RE,
    _CSS_DIMENSION_RE,
    _CSS_NUMBER,
    _CURRENT_COLOR,
    _ESCAPE,
    _IMPORTANT_RE,
    _INHERIT_KEYWORDS,
    _MAX_COLOR_DISTANCE_SQUARED,
    _MAX_CSS_LENGTH,
    _MAX_LOW_ALPHA,
    _MAX_NAMED_COLOR_LEN,
    _MAX_PRECHECK_COLOR_PAIRS,
    _NOCHANGE,
    _STRING_TAIL,
    _SUBSTITUTION_RE,
    _UNKNOWN,
    _UNKNOWN_TEXT,
    _ascii_lower,
    _clamped_length,
    _component_words,
    _css_tokens,
    _nonempty_arguments,
    _one_string,
    _split_arguments,
    _split_css,
    _value_components,
    _zero_mantissa,
)
from dead_letter.core._hidden_css_math import (
    _constant_math,
    _is_angle,
    _is_length,
    _is_number,
    _math_call,
    _nonnegative_size,
    _substituted,
)


_FUNC_COLOR_RE = re.compile(r"^(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\((.*)\)$", re.DOTALL)


_HEX_RE = re.compile(r"^[0-9a-f]+$")


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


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


Color = tuple[int, int, int, float]


_WHITE: Color = (255, 255, 255, 1.0)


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


_COLOR_MIX_SPACE_RE = re.compile(
    r"in (?:srgb(?:-linear)?|display-p3(?:-linear)?|a98-rgb|prophoto-rgb|rec2020|xyz(?:-d50|-d65)?|"
    r"(?:hsl|hwb|lch|oklch)(?: (?:shorter|longer|increasing|decreasing) hue)?|lab|oklab)"
)
_MAX_COLOR_FUNC_DEPTH = 8


def _parse_color_mix_arg(part: str, depth: int) -> tuple[Color, float | None] | None:
    components = _value_components(part.strip(_ASCII_WHITESPACE)) or []
    pct: float | None = None
    if len(components) == 2:
        pct_tokens = [
            c for c in components
            if c.endswith("%") and _CSS_DIMENSION_RE.fullmatch(c) and 0.0 <= float(c[:-1]) <= 100.0
        ]
        if len(pct_tokens) != 1:
            return None
        pct = float(pct_tokens[0][:-1])
        components = [c for c in components if c != pct_tokens[0]]
    if len(components) != 1:
        return None
    color = _parse_color(components[0], _depth=depth + 1)
    if color is None:
        return None
    return color, pct


def _same_alpha_regime(c1: Color, c2: Color) -> bool:
    return (c1[3] == 1.0 and c2[3] == 1.0) or (
        c1[3] <= _MAX_LOW_ALPHA and c2[3] <= _MAX_LOW_ALPHA
    )


def _parse_color(value: str, *, _depth: int = 0) -> Color | None:
    """Parse a CSS colour to ``(r, g, b, alpha)``; None when not understood."""
    if _depth > _MAX_COLOR_FUNC_DEPTH:
        return None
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
    if value.endswith(")"):
        fn_name, paren, inner = value[:-1].partition("(")
        if paren and fn_name == "light-dark":
            parts = _split_arguments(inner)
            if len(parts) != 2:
                return None
            c1 = _parse_color(parts[0], _depth=_depth + 1)
            c2 = _parse_color(parts[1], _depth=_depth + 1)
            if c1 is None or c2 is None:
                return None
            if _colors_match(c1, c2) and _same_alpha_regime(c1, c2):
                return c1
            return None
        if paren and fn_name == "color-mix":
            parts = _split_arguments(inner)
            if len(parts) == 2:
                parts.insert(0, "in oklab")
            if len(parts) != 3 or not _COLOR_MIX_SPACE_RE.fullmatch(
                " ".join(_component_words(parts[0]))
            ):
                return None
            arg1 = _parse_color_mix_arg(parts[1], _depth)
            arg2 = _parse_color_mix_arg(parts[2], _depth)
            if arg1 is None or arg2 is None:
                return None
            (c1, p1), (c2, p2) = arg1, arg2
            if p1 == 100.0 and (p2 is None or p2 == 0.0):
                return c1
            if p2 == 100.0 and (p1 is None or p1 == 0.0):
                return c2
            if p1 == 0.0 and p2 is None:
                return c2
            if p2 == 0.0 and p1 is None:
                return c1
            if _colors_match(c1, c2) and _same_alpha_regime(c1, c2):
                # When both percentages sum to < 100%, CSS Color 5 scales alpha.
                if (p1 is None or p2 is None) or (p1 + p2 >= 100.0):
                    return c1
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
    if "url(" in value or "image(" in value:
        return _UNKNOWN
    if "gradient" in value:
        words = _component_words(value)
        uniform = _uniform_gradient_color(words[0]) if len(words) == 1 else None
        return _painted_background(uniform) if uniform is not None else _UNKNOWN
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


def _colors_may_hide(html: str, folded: str) -> bool:
    """Stage 2 pre-check: could any declared colour pair hide text?

    ``folded`` is ``_fold_case(html)``. It only locates the names; the values are
    read from ``html``, because a colour attribute's value is not case-folded
    beyond ASCII. The two have the same length, so offsets agree.
    """
    foregrounds: set[Color] = set()
    backgrounds: set[Color] = set()
    end = 0
    for name in _COLOR_NAME_RE.finditer(folded):
        declaration = _COLOR_DECL_RE.match(html, name.start())
        if declaration is None:
            continue
        if name.start() < end:
            # An earlier bogus declaration (e.g. id=color:x or trailing "color:")
            # overlapped a genuine color declaration; defer safely to the walk.
            return True
        end = declaration.end()
        bg_prop, css_value, attr_name, quote, attr_value, after = declaration.groups("")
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
                if color is None and "gradient(" in token:
                    color = _uniform_gradient_color(token)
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


_SYSTEM_COLORS = frozenset(
    "-webkit-link -webkit-activelink accentcolor accentcolortext activetext buttonborder buttonface buttontext canvas canvastext field "
    "fieldtext graytext highlight highlighttext linktext mark marktext selecteditem selecteditemtext "
    "visitedtext activeborder activecaption appworkspace background buttonhighlight buttonshadow captiontext "
    "inactiveborder inactivecaption inactivecaptiontext infobackground infotext menu menutext scrollbar "
    "threeddarkshadow threedface threedhighlight threedlightshadow threedshadow window windowframe windowtext".split()
)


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
    if name == "image":
        return _nonempty_arguments(inner)
    if name == "light-dark":
        pair = [arg.strip(_ASCII_WHITESPACE) for arg in _split_css(inner, ",")]
        return len(pair) == 2 and all(arg != "none" and _image_token(arg, depth + 1) for arg in pair)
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


_BG_REPEATS = frozenset({"repeat", "no-repeat", "space", "round"})
_BG_POSITIONS = frozenset({"left", "right", "top", "bottom", "center"})
_BG_ATTACHMENTS = frozenset({"scroll", "fixed", "local"})
_BG_POS_X_EDGES = frozenset({"left", "right", "x-start", "x-end"})
_BG_POS_Y_EDGES = frozenset({"top", "bottom", "y-start", "y-end"})


def _valid_background_repeat(value: str) -> bool:
    for layer in _split_css(_ascii_lower(value), ","):
        words = _component_words(layer)
        if len(words) == 1 and (words[0] in _BG_REPEATS or words[0] in ("repeat-x", "repeat-y")):
            continue
        if len(words) == 2 and all(w in _BG_REPEATS for w in words):
            continue
        return False
    return True


def _valid_background_size(value: str) -> bool:
    for layer in _split_css(_ascii_lower(value), ","):
        words = _component_words(layer)
        if words in (["cover"], ["contain"]):
            continue
        if 1 <= len(words) <= 2 and all(w == "auto" or _nonnegative_size(w) for w in words):
            continue
        return False
    return True


def _valid_background_position(value: str) -> bool:
    return all(_position_words(_component_words(layer)) for layer in _split_css(_ascii_lower(value), ","))


def _valid_background_position_axis(value: str, axis: str) -> bool:
    edges = _BG_POS_X_EDGES if axis == "x" else _BG_POS_Y_EDGES
    for layer in _split_css(_ascii_lower(value), ","):
        words = _component_words(layer)
        if len(words) == 1:
            if words[0] == "center" or words[0] in edges or _is_length(words[0], percentage=True):
                continue
            return False
        if len(words) == 2 and words[0] in edges and _is_length(words[1], percentage=True):
            continue
        return False
    return True


def _valid_background_attachment(value: str) -> bool:
    for layer in _split_css(_ascii_lower(value), ","):
        words = _component_words(layer)
        if len(words) != 1 or words[0] not in _BG_ATTACHMENTS:
            return False
    return True


def _size_words_cover(words: list[str]) -> bool:
    """Whether a layer's ``background-size`` fills 100% x 100% of its positioning area."""
    return words in (
        ["auto"], ["auto", "auto"], ["cover"],
        ["100%"], ["100%", "100%"], ["100%", "auto"], ["auto", "100%"],
    )


def _repeat_words_kind(words: list[str]) -> str:
    if words in (["repeat"], ["repeat", "repeat"]):
        return "repeat"
    if words in (["no-repeat"], ["no-repeat", "no-repeat"]):
        return "no-repeat"
    return "other"


def _is_zero_offset(token: str) -> bool:
    match = _CSS_DIMENSION_RE.fullmatch(token)
    return match is not None and _zero_mantissa(match.group(1))


def _position_words_origin(words: list[str]) -> tuple[bool, bool]:
    """Return ``(x_is_0, y_is_0)`` for a validated ``<bg-position>`` token list."""
    if len(words) == 1:
        word = words[0]
        if word == "left" or _is_zero_offset(word):
            return (True, False)
        if word == "top":
            return (False, True)
        return (False, False)
    if len(words) == 2:
        first, second = words
        if first in ("top", "bottom") or second in ("left", "right"):
            x_tok, y_tok = second, first
        else:
            x_tok, y_tok = first, second
        return (
            x_tok == "left" or _is_zero_offset(x_tok),
            y_tok == "top" or _is_zero_offset(y_tok),
        )
    # 3 or 4 tokens: edge + optional offset pairs.
    x_ok = False
    y_ok = False
    i = 0
    while i < len(words):
        edge = words[i]
        i += 1
        offset = "0"
        if i < len(words) and words[i] not in _BG_POSITIONS:
            offset = words[i]
            i += 1
        if edge in ("left", "right"):
            x_ok = edge == "left" and _is_zero_offset(offset)
        elif edge in ("top", "bottom"):
            y_ok = edge == "top" and _is_zero_offset(offset)
    return (x_ok, y_ok)


def _background_size_state(value: str) -> tuple[bool, ...]:
    if value in ("initial", "unset", "revert"):
        return (True,)
    if value == "inherit" or _substituted(value):
        return (False,)
    return tuple(_size_words_cover(_component_words(layer)) for layer in _split_css(value, ","))


def _background_repeat_state(value: str) -> tuple[str, ...]:
    if value in ("initial", "unset", "revert"):
        return ("repeat",)
    if value == "inherit" or _substituted(value):
        return ("other",)
    return tuple(_repeat_words_kind(_component_words(layer)) for layer in _split_css(value, ","))


def _background_position_state(value: str) -> tuple[tuple[bool, ...], tuple[bool, ...]]:
    if value in ("initial", "unset", "revert"):
        return ((True,), (True,))
    if value == "inherit" or _substituted(value):
        return ((False,), (False,))
    pairs = [_position_words_origin(_component_words(layer)) for layer in _split_css(value, ",")]
    return (tuple(x for x, _ in pairs), tuple(y for _, y in pairs))


def _background_position_axis_state(value: str, axis: str) -> tuple[bool, ...]:
    if value in ("initial", "unset", "revert"):
        return (True,)
    if value == "inherit" or _substituted(value):
        return (False,)
    edge = "left" if axis == "x" else "top"
    results: list[bool] = []
    for layer in _split_css(value, ","):
        words = _component_words(layer)
        if len(words) == 1:
            results.append(words[0] == edge or _is_zero_offset(words[0]))
        elif len(words) == 2:
            results.append(words[0] == edge and _is_zero_offset(words[1]))
        else:
            results.append(False)
    return tuple(results)


def _background_attachment_state(value: str) -> tuple[bool, ...]:
    if value in ("initial", "unset", "revert"):
        return (True,)
    if value == "inherit" or _substituted(value):
        return (False,)
    return tuple(_component_words(layer) != ["fixed"] for layer in _split_css(value, ","))


def _background_shorthand_coverage(
    value: str,
) -> tuple[tuple[bool, ...], tuple[str, ...], tuple[bool, ...], tuple[bool, ...], tuple[bool, ...]]:
    """Extract per-layer ``(size_covers, repeat_kind, pos_x_0, pos_y_0, not_fixed)`` from ``background``."""
    if value in ("initial", "unset", "revert"):
        return ((True,), ("repeat",), (True,), (True,), (True,))
    if value == "inherit" or _substituted(value):
        return ((False,), ("other",), (False,), (False,), (False,))
    sizes: list[bool] = []
    repeats: list[str] = []
    pos_x: list[bool] = []
    pos_y: list[bool] = []
    attachments: list[bool] = []
    layers = _split_css(value, ",")
    for layer_index, layer in enumerate(layers):
        words = _component_words(layer)
        size_ok = True
        rep = "repeat"
        px_ok = True
        py_ok = True
        att_ok = True
        i = 0
        while i < len(words):
            word = words[i]
            i += 1
            if word in _BACKGROUND_BOXES:
                continue
            if layer_index == len(layers) - 1 and _valid_color(word):
                continue
            if _image_token(word):
                continue
            if word in _BG_ATTACHMENTS:
                att_ok = word != "fixed"
            elif word in _BG_REPEATS or word in ("repeat-x", "repeat-y"):
                rep_words = [word]
                if word in _BG_REPEATS and i < len(words) and words[i] in _BG_REPEATS:
                    rep_words.append(words[i])
                    i += 1
                rep = _repeat_words_kind(rep_words)
            elif word in _BG_POSITIONS or _is_length(word, percentage=True):
                start = i - 1
                while i < len(words) and (words[i] in _BG_POSITIONS or _is_length(words[i], percentage=True)):
                    i += 1
                px_ok, py_ok = _position_words_origin(words[start:i])
                if i < len(words) and words[i] == "/":
                    i += 1
                    if i < len(words) and words[i] in ("cover", "contain"):
                        size_ok = words[i] == "cover"
                        i += 1
                    else:
                        size_start = i
                        while i < len(words) and (words[i] == "auto" or _nonnegative_size(words[i])):
                            i += 1
                        size_ok = _size_words_cover(words[size_start:i])
        sizes.append(size_ok)
        repeats.append(rep)
        pos_x.append(px_ok)
        pos_y.append(py_ok)
        attachments.append(att_ok)
    return (tuple(sizes), tuple(repeats), tuple(pos_x), tuple(pos_y), tuple(attachments))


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


_IMAGE_CALLS = frozenset({
    "url", "image", "image-set", "-webkit-image-set", "cross-fade", "-webkit-cross-fade", "light-dark",
})


def _uniform_gradient_color(token: str) -> Color | None:
    """Return the solid opaque Color when ``token`` is a valid gradient whose stops all match."""
    token = token.strip(_ASCII_WHITESPACE)
    if not token.endswith(")"):
        return None
    name, _, inner = token[:-1].partition("(")
    args = [arg.strip(_ASCII_WHITESPACE) for arg in _split_css(inner, ",")]
    stop_colors: list[Color] = []
    if name == "-webkit-gradient":
        count = {"linear": 3, "radial": 5}.get(args[0], 0)
        if not count or len(args) <= count:
            return None
        for stop in args[count:]:
            if not stop.endswith(")"):
                return None
            func, _, color_part = stop[:-1].partition("(")
            if func not in ("from", "to", "color-stop"):
                return None
            if func == "color-stop":
                _, sep, color_part = color_part.partition(",")
                if not sep:
                    return None
            color = _parse_color(color_part.strip(_ASCII_WHITESPACE))
            if color is None or color[3] < 1.0:
                return None
            stop_colors.append(color)
    else:
        if not name.endswith("gradient") or not _gradient(name, args):
            return None
        kind = name.removeprefix("-webkit-").removeprefix("repeating-")
        legacy = name.startswith("-webkit-")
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
                        or (len(words) == 2 and all(_nonnegative_size(w) for w in words))):
                    args = args[1:]
        for i, arg in enumerate(args):
            words = _component_words(arg)
            if not words:
                return None
            if i == 0 and not old_radial and _gradient_heading(kind, words, legacy):
                continue
            if not _valid_color(words[0]):
                continue  # color hint between stops
            color = _parse_color(words[0])
            if color is None or color[3] < 1.0:
                return None
            stop_colors.append(color)
    if len(stop_colors) < 2:
        return None
    first = stop_colors[0]
    return first if all(_colors_match(first, stop) for stop in stop_colors[1:]) else None


def _image_paint(layer: str) -> str | Color | None:
    """What one background layer paints: "image", "currentcolor", "uncertain", a solid Color, or None."""
    if _SUBSTITUTION_RE.search(layer):
        return "uncertain"
    paint: str | Color | None = None
    for token in _component_words(layer):
        name, paren, inner = token.partition("(")
        if not paren:
            continue
        if name in _IMAGE_CALLS and (name != "light-dark" or _IMAGE_CALL.search(inner)):
            return "image"
        if not name.endswith("gradient"):
            continue
        uniform = _uniform_gradient_color(token)
        if uniform is not None:
            if paint is None:
                paint = uniform
            continue
        for stop in _split_css(inner[:-1], ","):
            if name == "-webkit-gradient":
                func, _, stop = stop.strip(_ASCII_WHITESPACE)[:-1].partition("(")
                if func == "color-stop":
                    stop = stop.partition(",")[2]
            words = _component_words(stop)
            if not words or not _valid_color(words[0]):
                continue
            if words[0] == "currentcolor":
                paint = "currentcolor"
                continue
            color = _parse_color(words[0])
            if color is None or color[3] > 0:
                return "image"
    return paint


def _background_layers(value: str) -> tuple[str | Color | None, ...]:
    return tuple(_image_paint(layer) for layer in _split_css(value, ","))


def _clip_boxes(value: str) -> tuple[str, ...]:
    """The clip box of each layer of a ``background`` value: its last box keyword."""
    return tuple(
        next((word for word in reversed(_component_words(layer)) if word in _BACKGROUND_BOXES), "border-box")
        for layer in _split_css(value, ",")
    )


def _outline_color(color: str) -> Any:
    return _NOCHANGE if color == "currentcolor" else _parse_color(color) or _UNKNOWN_TEXT


_MASK_KEYWORDS = frozenset({
    "repeat", "no-repeat", "repeat-x", "repeat-y", "space", "round",
    "add", "subtract", "intersect", "exclude",
    "alpha", "luminance", "match-source",
    "border-box", "padding-box", "content-box", "fill-box", "stroke-box", "view-box", "no-clip",
    "left", "right", "top", "bottom", "center",
})


def _valid_mask_layer(layer: str) -> bool:
    """Validate one comma-separated layer of a ``mask`` shorthand declaration."""
    words = _component_words(layer)
    if not words:
        return False
    seen_image = False
    i = 0
    while i < len(words):
        word = words[i]
        i += 1
        if word in _MASK_KEYWORDS:
            continue
        if _image_token(word):
            if seen_image:
                return False
            seen_image = True
            continue
        if _is_length(word, percentage=True):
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
            continue
        if word == "/" and i < len(words):
            if words[i] in ("cover", "contain"):
                i += 1
            else:
                start = i
                while i < len(words) and (words[i] == "auto" or _nonnegative_size(words[i])):
                    i += 1
                if not 1 <= i - start <= 2:
                    return False
            continue
        return False
    return True


def _valid_mask(value: str) -> bool:
    return value == "none" or all(_valid_mask_layer(layer) for layer in _split_css(_ascii_lower(value), ","))


def _gradient_all_transparent(token: str) -> bool:
    """True iff ``token`` is a valid CSS gradient whose every color stop has alpha <= _MAX_LOW_ALPHA."""
    if not token.endswith(")"):
        return False
    name, _, inner = token[:-1].partition("(")
    args = [arg.strip(_ASCII_WHITESPACE) for arg in _split_css(inner, ",")]
    if name == "-webkit-gradient":
        count = {"linear": 3, "radial": 5}.get(args[0], 0)
        if not count or len(args) <= count:
            return False
        saw_stop = False
        for stop in args[count:]:
            if not stop.endswith(")"):
                return False
            func, _, color_part = stop[:-1].partition("(")
            if func not in ("from", "to", "color-stop"):
                return False
            if func == "color-stop":
                _, sep, color_part = color_part.partition(",")
                if not sep:
                    return False
            color = _parse_color(color_part.strip(_ASCII_WHITESPACE))
            if color is None or color[3] > _MAX_LOW_ALPHA:
                return False
            saw_stop = True
        return saw_stop
    if not name.endswith("gradient") or not _gradient(name, args):
        return False
    kind = name.removeprefix("-webkit-").removeprefix("repeating-")
    legacy = name.startswith("-webkit-")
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
                    or (len(words) == 2 and all(_nonnegative_size(w) for w in words))):
                args = args[1:]
    saw_stop = False
    for i, arg in enumerate(args):
        words = _component_words(arg)
        if not words:
            return False
        if i == 0 and not old_radial and _gradient_heading(kind, words, legacy):
            continue
        if not _valid_color(words[0]):
            continue  # color hint between stops
        color = _parse_color(words[0])
        if color is None or color[3] > _MAX_LOW_ALPHA:
            return False
        saw_stop = True
    return saw_stop


def _mask_transparent(value: str, *, shorthand: bool = False) -> bool:
    """True iff every layer of a ``mask`` / ``mask-image`` value is a provably transparent gradient."""
    if not value or value in ("none", "initial") or value in _INHERIT_KEYWORDS or _SUBSTITUTION_RE.search(value):
        return False
    layers = [layer.strip(_ASCII_WHITESPACE) for layer in _split_css(value, ",")]
    if not layers:
        return False
    for layer in layers:
        if not layer:
            return False
        if shorthand:
            images = [w for w in _component_words(layer) if _image_token(w) and w != "none"]
            if len(images) != 1 or not _gradient_all_transparent(images[0]):
                return False
            if any(w == "none" for w in _component_words(layer)):
                return False
        else:
            if not _gradient_all_transparent(layer):
                return False
    return True
