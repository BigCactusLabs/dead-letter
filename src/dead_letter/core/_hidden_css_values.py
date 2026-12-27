"""CSS property validators and value parsers for hidden-text filtering."""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any, Literal

from dead_letter.core._hidden_css_tokens import (
    _ABSOLUTE_FONT_UNIT_PX,
    _ASCII_WHITESPACE,
    _Axes,
    _BACKGROUND_BOXES,
    _CSS_DIMENSION_RE,
    _CSS_ESCAPE_RE,
    _FAMILY_IDENT,
    _FLOAT_SIDES,
    _INHERIT,
    _INHERIT_KEYWORDS,
    _INSET_SIDES,
    _INVALID,
    _LENGTH_UNITS,
    _MARGIN_PROPS,
    _MAX_CSS_LENGTH,
    _MAX_TINY_FONT_PX,
    _MIN_SIZE_PROPS,
    _NOCHANGE,
    _OFFSCREEN_PX,
    _ONE,
    _OVERFLOW_PROPS,
    _PADDING_PROPS,
    _POSITION_KEYWORDS,
    _PROPERTY_ALIASES,
    _RELATIVE_FONT_UNIT_FACTOR,
    _SCALE_CONTEXT,
    _SCALE_FACTOR,
    _SHEET_PROPS,
    _SIZE_PROPS,
    _STRING_TAIL,
    _SUBSTITUTION_RE,
    _UNIT_AXES,
    _UNIT_SCALE,
    _UNKNOWN_TEXT,
    _VIEWPORT_PX,
    _ZERO,
    _ZERO_SCALE,
    _ascii_lower,
    _component_words,
    _css_unescape,
    _decode_css_names,
    _nonempty_arguments,
    _one_string,
    _split_arguments,
    _split_css,
    _value_components,
    _zero_mantissa,
)
from dead_letter.core._hidden_css_math import (
    _ParentMath,
    _absolute_px,
    _constant_math,
    _exact_number,
    _exact_opacity_number,
    _is_angle,
    _is_length,
    _is_number,
    _is_zero,
    _length_bounds,
    _math_bounds,
    _math_literal,
    _negative_dimension,
    _nonnegative_size,
    _number_unit,
    _offset_math,
    _opacity_product,
    _plain_or_math,
    _scale_factor,
    _substituted,
    _upper_px,
    _valid_scale,
    _valid_unresolved,
)
from dead_letter.core._hidden_css_color import (
    _image_token,
    _mask_transparent,
    _outline_color,
    _position_words,
    _valid_background,
    _valid_background_attachment,
    _valid_background_position,
    _valid_background_position_axis,
    _valid_background_repeat,
    _valid_background_size,
    _valid_color,
    _valid_mask,
)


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


# A box offset or blur past these leaves no readable shadow beside the text.
_MAX_SHADOW_OFFSET_PX = 1000.0


_MAX_SHADOW_BLUR_PX = 100.0


_MIN_STROKE_PX = 0.5


# Distinct outline colours compared per text run; a longer list counts as visible.
_MAX_OUTLINE_COLORS = 64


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


def _strip_valid_round_radii(tokens: list[str]) -> list[str] | None:
    """Strip and validate an optional ``round <border-radius>`` tail; None if invalid."""
    if "round" not in tokens:
        return tokens
    index = tokens.index("round")
    radii, head = tokens[index + 1:], tokens[:index]
    slash = radii.index("/") if "/" in radii else len(radii)
    if not 1 <= slash <= 4 or (slash < len(radii) and not 1 <= len(radii) - slash - 1 <= 4):
        return None
    if not all(_nonnegative_size(x) for x in radii[:slash] + radii[slash + 1:]):
        return None
    return head


def _valid_xywh_args(inner: str) -> list[str] | None:
    """Validate CSS Shapes 1 ``xywh(x y w h [round <border-radius>]?)`` and return the 4 coords."""
    coords = _strip_valid_round_radii(_component_words(inner))
    if coords is None or len(coords) != 4:
        return None
    if not (
        _is_length(coords[0], percentage=True)
        and _is_length(coords[1], percentage=True)
        and _nonnegative_size(coords[2])
        and _nonnegative_size(coords[3])
    ):
        return None
    return coords


def _valid_rect_shape_args(inner: str) -> list[str] | None:
    """Validate CSS Shapes 1 ``rect(t r b l [round <border-radius>]?)`` and return the 4 coords."""
    coords = _strip_valid_round_radii(_component_words(inner))
    if coords is None or len(coords) != 4:
        return None
    if not all(token == "auto" or _is_length(token, percentage=True) for token in coords):
        return None
    return coords


def _clip_path_hidden(value: str) -> bool:
    parts = _value_components(value) or []
    for part in parts:
        shape, _, inner = part.partition("(")
        if shape in ("circle", "ellipse"):
            radii = _component_words(inner[:-1])
            if "at" in radii:
                radii = radii[:radii.index("at")]
            return any(_is_zero(radius) for radius in radii)
        if shape == "xywh" and part.endswith(")"):
            if _substituted(part):
                return False
            coords = _valid_xywh_args(inner[:-1])
            if coords is None:
                return False
            return _is_zero(coords[2]) or _is_zero(coords[3])
        if shape == "rect" and part.endswith(")"):
            if _substituted(part):
                return False
            coords_raw = _valid_rect_shape_args(inner[:-1])
            if coords_raw is None:
                return False
            defaults = ((0.0, ""), (100.0, "%"), (100.0, "%"), (0.0, ""))
            parsed_coords: list[tuple[float, str]] = []
            for token, default in zip(coords_raw, defaults, strict=True):
                if token == "auto":
                    parsed_coords.append(default)
                    continue
                parsed = _number_unit(token)
                if parsed is None:
                    return False
                parsed_coords.append(parsed)
            (top, top_u), (right, right_u), (bottom, bottom_u), (left, left_u) = parsed_coords
            return _coord_le(right, right_u, left, left_u) or _coord_le(bottom, bottom_u, top, top_u)
    arguments = next((p[6:-1] for p in parts if p.startswith("inset(") and p.endswith(")")), None)
    if arguments is None:
        return False
    tokens = _strip_valid_round_radii(_component_words(arguments))
    if tokens is None or not 1 <= len(tokens) <= 4:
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


def _content_visibility(value: str) -> Any:
    known = value in ("hidden", "visible", "auto", "initial") or value in _INHERIT_KEYWORDS or _substituted(value)
    return value if known else _INVALID


def _shadow_parts(text: str) -> tuple[list[str], str] | None:
    """The lengths and colour of one shadow; None when it is not valid."""
    words = _component_words(text)
    flags = [_is_length(word, percentage=False) for word in words]
    count = sum(flags)
    if count not in (2, 3) or len(words) - count > 1:
        return None
    first = flags.index(True)
    lengths = words[first:first + count]
    colors = words[:first] + words[first + count:]
    if not all(flags[first:first + count]) or (count == 3 and _negative_dimension(lengths[2])):
        return None
    if colors and not _valid_color(colors[0]):
        return None
    return lengths, colors[0] if colors else "currentcolor"


_FILTER_SCALES = frozenset({"opacity", "brightness", "contrast", "grayscale", "invert", "saturate", "sepia"})


def _filter_opacity(value: str) -> Any:
    """The product of a filter list's opacity() calls; _INHERIT for ``inherit``; _INVALID when any call is."""
    if value == "inherit":
        return _INHERIT
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS or _substituted(value):
        return _ONE
    product = _ONE
    components = _component_words(value)
    if not components:
        return _INVALID
    for token in components:
        name, paren, inner = token.partition("(")
        if not paren or not inner.endswith(")"):
            return _INVALID
        arg = inner[:-1].strip(_ASCII_WHITESPACE)
        if name == "url":
            valid = _image_token(token)
        elif name == "drop-shadow":
            valid = _shadow_parts(arg) is not None
        elif name == "blur":
            valid = not arg or (_is_length(arg, percentage=False) and not _negative_dimension(arg))
        elif name == "hue-rotate":
            valid = not arg or _is_angle(arg)
        elif name in _FILTER_SCALES:
            valid = not arg or (_valid_scale(arg) and not _negative_dimension(arg))
        else:
            valid = False
        if not valid:
            return _INVALID
        if name == "opacity" and arg:
            factor = _opacity_value(arg)
            if isinstance(factor, Fraction):
                product = _opacity_product(product, factor)
    return product


def _position_value(value: str) -> Any:
    if value in _POSITION_KEYWORDS:
        return value if value != "static" else None
    if value in _INHERIT_KEYWORDS or value == "initial" or _substituted(value):
        return None
    return _INVALID


def _offset_value(value: str) -> Any:
    """``left``/``top`` in px, the furthest right or down it can lie; 0.0 when that is not computed."""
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
    if unit != "%" and unit not in _LENGTH_UNITS:
        return _INVALID
    return _length_bounds(value)[1]


def _display_value(value: str) -> Any:
    """A valid display, space-normalised; _INHERIT for inherit; None when unknown; _INVALID when dropped.

    ``revert`` is kept: it brings back the element's default display, but not
    the ``hidden`` attribute, which browsers map like an author declaration.
    """
    if value == "inherit":
        return _INHERIT
    if value == "revert":
        return value
    if value in ("initial", "unset"):
        return "inline"  # display is not inherited: its initial value
    if value in _INHERIT_KEYWORDS:
        return None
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


def _singular_matrix(args: list[str]) -> bool:
    """Whether a 2D matrix maps the box onto a line, which paints nothing."""
    entries = [_exact_number(arg) for arg in args[:4]]
    a, b, c, d = entries
    return a is not None and b is not None and c is not None and d is not None and a * d == b * c


def _zoom_value(value: str) -> Any:
    if value == "inherit":
        return _INHERIT
    if value in ("normal", "initial", "unset", "reset", "revert") or _substituted(value):
        return _UNIT_SCALE
    if not _valid_scale(value) or _negative_dimension(value):
        return _INVALID
    computed = _constant_math(value, em=16.)
    if computed is not None and computed[0] <= 0:
        return _UNIT_SCALE
    return _scale_factor(value) or _UNIT_SCALE  # zoom: 0 means no zoom


def _scale_axes(name: str, args: list[str]) -> _Axes:
    """Upper bounds of a transform function's x and y scale factors."""
    if name in ("matrix", "matrix3d"):
        if name == "matrix" and _singular_matrix(args):
            return _ZERO_SCALE, _ZERO_SCALE
        stride = 2 if name == "matrix" else 4
        factors = [_scale_factor(arg) for arg in args]
        divisor = _UNIT_SCALE
        if stride == 4:
            if any(factors[3:12:4]) or not factors[-1]:
                return _UNIT_AXES  # a perspective: the size depends on the position
            divisor = factors[-1]
        x, y = (
            _SCALE_CONTEXT.divide(_SCALE_CONTEXT.add(factors[start], factors[start + 1]), divisor)
            for start in (0, stride)
        )
        return x, y
    if name in ("scale", "scale3d"):
        return _scale_factor(args[0]), _scale_factor(args[1] if len(args) > 1 else args[0])
    if name == "scalex":
        return _scale_factor(args[0]), _UNIT_SCALE
    if name == "scaley":
        return _UNIT_SCALE, _scale_factor(args[0])
    return _UNIT_AXES


def _turns_by(angle: str, period: int) -> bool:
    """Whether a valid angle is exactly a multiple of ``period`` degrees."""
    computed = _constant_math(angle if "(" in angle else f"calc({angle})")
    if computed is None:
        return False
    val = computed[0]
    if isinstance(val, Fraction):
        return val % period == 0
    if not math.isfinite(val):
        return False
    rem = val % period
    return math.isclose(rem, 0.0, abs_tol=1e-9) or math.isclose(rem, period, abs_tol=1e-9)


def _mixes_axes(name: str, args: list[str]) -> bool:
    """Whether a transform function turns or skews one axis into the other."""
    if name == "matrix":
        return any(_scale_factor(arg) for arg in args[1:3])
    if name == "matrix3d":
        if any(_scale_factor(arg) for arg in args[3:12:4]):
            return False
        return any(_scale_factor(args[i]) for i in (1, 2, 4, 6, 8, 9))
    if name in ("rotate", "rotatex", "rotatey", "rotatez"):
        return not _turns_by(args[0], 180)
    if name == "rotate3d":
        single_axis = sum(bool(_scale_factor(arg)) for arg in args[:3]) == 1
        return not _turns_by(args[3], 180 if single_axis else 360)
    if name.startswith("skew"):
        return not all(_turns_by(arg, 180) for arg in args)
    return False


def _call_arguments_list(inner: str) -> list[str] | None:
    """Arguments of one transform function, each a single token or math call."""
    arguments: list[str] = []
    for part in _split_arguments(inner):
        components = _value_components(part)
        if components is None or len(components) != 1 or not _plain_or_math(components[0]):
            return None
        arguments.append(components[0])
    return arguments


def _valid_transform(name: str, args: list[str]) -> bool:
    count = len(args)
    if name in ("scale", "scalex", "scaley", "scalez", "scale3d"):
        counts = {"scale": (1, 2), "scale3d": (3,)}.get(name, (1,))
        return count in counts and all(_valid_scale(arg) for arg in args)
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
    return valid


def _transform_value(value: str) -> Any:
    """The scale steps in order; None for ``none`` or unresolved var()/env(); _INVALID for a dropped list.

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
    steps: list[tuple[_Axes, bool]] = []
    for component in components:
        paren = component.find("(")
        name = component[:paren] if paren > 0 else ""
        args = _call_arguments_list(component[paren + 1:-1]) if name else None
        if args is None or not _valid_transform(name, args):
            return _INVALID
        steps.append((_scale_axes(name, args), _mixes_axes(name, args)))
    return tuple(steps)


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
    if not factors or not all(_valid_scale(factor) for factor in factors):
        return _INVALID
    return ((_scale_axes("scale", factors), False),)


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
    if not valid:
        return _INVALID
    angle = next(component for component in components if _is_angle(component, unitless_zero=False))
    if count in (1, 2):
        period = 180
    else:
        axis = components[1:] if components[0] == angle else components[:3]
        period = 180 if sum(bool(_scale_factor(component)) for component in axis) == 1 else 360
    return ((_UNIT_AXES, not _turns_by(angle, period)),)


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
    return ((_UNIT_AXES, False),) if valid else _INVALID


_FONT_SIZES = frozenset("-webkit-xxx-large xx-small x-small small medium large x-large xx-large xxx-large math larger smaller".split())


_SYSTEM_FONTS = frozenset("caption icon menu message-box small-caption status-bar".split())


_GENERIC_FAMILIES = frozenset("serif sans-serif monospace cursive fantasy system-ui math -webkit-body".split())


_FONT_PREFIXES = (
    {"italic", "oblique"}, {"small-caps"}, {"bold", "bolder", "lighter"},
    set("ultra-condensed extra-condensed condensed semi-condensed semi-expanded expanded extra-expanded ultra-expanded".split()),
)


_OVERFLOW_VALUES = {"visible", "hidden", "clip", "scroll", "auto", "overlay"}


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


def _stroke_parts(value: str) -> tuple[str, str] | None:
    """The width and colour of a text stroke; None when it is not valid."""
    width = color = ""
    for word in _component_words(value):
        if word in ("thin", "medium", "thick") or (
            _is_length(word, percentage=False) and not _negative_dimension(word)
        ):
            if width:
                return None
            width = word
        elif color or not _valid_color(word):
            return None
        else:
            color = word
    return (width or "0", color or "currentcolor") if width or color else None


def _stroke_width(value: str) -> bool | tuple[str, float] | None:
    """Whether a stroke is wide enough to read, or ``("em", factor)``; None inherits."""
    if value in ("inherit", "unset", "revert"):
        return None
    if value == "initial":
        return False
    if value in ("thin", "medium", "thick") or _substituted(value):
        return True
    if _is_zero(value):
        return False
    pixels = _absolute_px(value)
    if pixels is not None:
        return pixels >= _MIN_STROKE_PX
    parsed = _number_unit(value)
    if parsed is not None and parsed[1] in _RELATIVE_FONT_UNIT_FACTOR and parsed[1] != "%":
        return ("em", parsed[0] * _RELATIVE_FONT_UNIT_FACTOR[parsed[1]])
    return True


def _stroke_color(value: str) -> Any:
    """The colour a stroke paints around the glyphs; None inherits."""
    if value in ("inherit", "unset", "revert"):
        return None
    if value == "initial":
        return _NOCHANGE
    return _UNKNOWN_TEXT if _substituted(value) else _outline_color(value)


def _shadow_outlines(value: str) -> tuple[Any, ...] | None:
    """The colours of the shadows near enough to read; None inherits."""
    if value in ("inherit", "unset", "revert"):
        return None
    if _substituted(value):
        return (_UNKNOWN_TEXT,)
    if value in ("none", "initial"):
        return ()
    colors: dict[Any, None] = {}
    for layer in _split_css(value, ","):
        parts = _shadow_parts(layer)
        if parts is None:
            continue
        lengths, color = parts
        # The nearest each can be, whatever the layout size.
        offsets = [max(0., low, -high) for low, high in map(_length_bounds, lengths)]
        if max(offsets[:2]) < _MAX_SHADOW_OFFSET_PX and (len(offsets) < 3 or offsets[2] < _MAX_SHADOW_BLUR_PX):
            colors[_outline_color(color)] = None
    return tuple(colors) if len(colors) <= _MAX_OUTLINE_COLORS else (_UNKNOWN_TEXT,)


def _min_size_px(value: str) -> float:
    """Greatest px a ``min-*`` value can force open; 0 for ``auto``/resets."""
    if value in ("auto", "initial", "unset", "revert"):
        return 0.0
    return _upper_px(value)


def _exact_px(token: str) -> float | None:
    """Numeric value for a plain unitless CSS matrix translation entry."""
    match = _CSS_DIMENSION_RE.fullmatch(token)
    if match is None or match.group(2):
        return None
    val = float(match.group(1))
    return max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, val)) if math.isfinite(val) else None


def _is_pure_identity_linear(name: str, args: list[str]) -> bool:
    if name == "matrix":
        vals = [_exact_number(a) for a in args[:4]]
        return vals == [1, 0, 0, 1]
    if name == "matrix3d":
        vals = [_exact_number(a) for a in (*args[:12], args[15])]
        return vals == [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 1]
    return False


def _transform_translation(value: str) -> tuple[float, float]:
    """Conservative upper-bound ``(tx, ty)`` px translation for a valid ``transform`` list.

    Returns ``(0.0, 0.0)`` when any function rotates, skews, scales or applies
    perspective (so a rotated or flipped translation can never falsely hide text).
    """
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS or _substituted(value):
        return (0.0, 0.0)
    components = _value_components(value)
    if not components:
        return (0.0, 0.0)
    tx = 0.0
    ty = 0.0
    for component in components:
        paren = component.find("(")
        name = component[:paren] if paren > 0 else ""
        args = _call_arguments_list(component[paren + 1:-1]) if name else None
        if args is None or not _valid_transform(name, args):
            return (0.0, 0.0)
        if name == "translate":
            tx += _offset_value(args[0])
            if len(args) > 1:
                ty += _offset_value(args[1])
        elif name == "translatex":
            tx += _offset_value(args[0])
        elif name == "translatey":
            ty += _offset_value(args[0])
        elif name == "translate3d":
            tx += _offset_value(args[0])
            ty += _offset_value(args[1])
        elif name in ("matrix", "matrix3d"):
            if not _is_pure_identity_linear(name, args):
                return (0.0, 0.0)
            mt_x = _exact_px(args[4] if name == "matrix" else args[12])
            mt_y = _exact_px(args[5] if name == "matrix" else args[13])
            if mt_x is None or mt_y is None:
                return (0.0, 0.0)
            tx += mt_x
            ty += mt_y
        elif name == "translatez":
            continue
        elif name == "scale" and all(_scale_factor(a) == _UNIT_SCALE for a in args):
            continue
        else:
            return (0.0, 0.0)
    return (max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, tx)), max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, ty)))


def _translate_translation(value: str) -> tuple[float, float]:
    """Conservative upper-bound ``(tx, ty)`` px translation for the ``translate`` property."""
    if value in ("none", "initial") or value in _INHERIT_KEYWORDS or _substituted(value):
        return (0.0, 0.0)
    components = _value_components(value)
    if not components or len(components) > 3:
        return (0.0, 0.0)
    if not all(_is_length(component, percentage=index < 2) for index, component in enumerate(components)):
        return (0.0, 0.0)
    tx = _offset_value(components[0])
    ty = _offset_value(components[1]) if len(components) > 1 else 0.0
    if tx is _INVALID or ty is _INVALID:
        return (0.0, 0.0)
    return (float(tx), float(ty))


def _margin_side(value: str) -> float:
    """Upper-bound px shift for one ``margin-*`` side; 0 for ``auto``/resets."""
    if value in _INHERIT_KEYWORDS or value in ("auto", "initial"):
        return 0.0
    shift = _offset_value(value)
    return 0.0 if shift is _INVALID else float(shift)


def _padding_side(value: str) -> tuple[float, float]:
    """(restoring offset px, greatest box-opening px) for one padding side."""
    if value in ("initial", "unset", "revert"):
        return 0.0, 0.0
    if value == "inherit":
        return 0.0, math.inf
    if _substituted(value) or ("(" in value and _math_bounds(value) is None):
        return _MAX_CSS_LENGTH, math.inf
    return max(0.0, _offset_value(value)), _upper_px(value)


def _box_sides(words: list[str]) -> list[str]:
    """One to four values as top, right, bottom, left."""
    top = words[0]
    right = words[1] if len(words) > 1 else top
    return [top, right, words[2] if len(words) > 2 else top, words[3] if len(words) > 3 else right]


def _valid_declaration(name: str, value: str) -> bool:
    name = _PROPERTY_ALIASES.get(name, name)
    if name == "mso-hide":
        return True
    if not value or name not in _SHEET_PROPS:
        return False
    if _SUBSTITUTION_RE.search(value):
        return _substituted(value)
    if value in _INHERIT_KEYWORDS or value == "initial":
        return True
    if name in ("color", "background-color", "-webkit-text-fill-color", "-webkit-text-stroke-color"):
        return _valid_color(value)
    if name == "background-clip":
        return all(v.strip(_ASCII_WHITESPACE) in _BACKGROUND_BOXES for v in value.split(","))
    if name == "-webkit-text-stroke":
        return _stroke_parts(value) is not None
    if name == "-webkit-text-stroke-width":
        return value in ("thin", "medium", "thick") or (
            _is_length(value, percentage=False) and not _negative_dimension(value))
    if name == "text-shadow":
        return value == "none" or all(_shadow_parts(layer) is not None for layer in _split_css(value, ","))
    if name in _INSET_SIDES:
        words = _component_words(value)
        return 1 <= len(words) <= len(_INSET_SIDES[name]) and all(
            word == "auto" or _is_length(word, percentage=True) for word in words)
    if name.startswith("padding"):
        words = _component_words(value)
        return 1 <= len(words) <= (4 if name == "padding" else 1) and all(map(_nonnegative_size, words))
    if name.startswith("margin"):
        words = _component_words(value)
        return 1 <= len(words) <= (4 if name == "margin" else 1) and all(
            word == "auto" or _is_length(word, percentage=True) for word in words
        )
    if name == "background-image":
        return all(_image_token(layer.strip(_ASCII_WHITESPACE)) for layer in _split_css(value, ","))
    if name == "background":
        return _valid_background(value)
    if name == "background-size":
        return _valid_background_size(value)
    if name == "background-repeat":
        return _valid_background_repeat(value)
    if name == "background-position":
        return _valid_background_position(value)
    if name == "background-position-x":
        return _valid_background_position_axis(value, "x")
    if name == "background-position-y":
        return _valid_background_position_axis(value, "y")
    if name == "background-attachment":
        return _valid_background_attachment(value)
    if name == "mask-image":
        return all(_image_token(layer.strip(_ASCII_WHITESPACE)) for layer in _split_css(value, ","))
    if name == "mask":
        return _valid_mask(value)
    if name == "visibility":
        return value in ("visible", "hidden", "collapse")
    if name == "font-size":
        return _valid_font_size(value, quirks=True)
    if name == "font":
        return value in _SYSTEM_FONTS or _font_size_component(value) is not None
    if name in _SIZE_PROPS or name in _MIN_SIZE_PROPS:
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
        if shape in ("shape", "path"):
            return _nonempty_arguments(args[:-1])
        if shape == "xywh":
            return _valid_xywh_args(args[:-1]) is not None
        if shape == "rect":
            return _valid_rect_shape_args(args[:-1]) is not None
        if shape == "polygon":
            points = _split_arguments(args[:-1])
            if points and "round" in _component_words(points[0]):
                return True
            if points and points[0].strip(_ASCII_WHITESPACE) in ("evenodd", "nonzero"):
                points.pop(0)
            return bool(points) and all(len(coords) == 2 and all(_is_length(c, percentage=True) for c in coords)
                                        for coords in (_component_words(point) for point in points))
        if shape == "inset":
            lengths = _strip_valid_round_radii(_component_words(args[:-1]))
            return lengths is not None and 1 <= len(lengths) <= 4 and all(_is_length(x, percentage=True) for x in lengths)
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


def _mask_image_transparent(value: str) -> bool:
    return _mask_transparent(value, shorthand=False)


def _mask_shorthand_transparent(value: str) -> bool:
    return _mask_transparent(value, shorthand=True)


_VALUE_PARSERS = {
    "display": _display_value, "position": _position_value, "opacity": _opacity_value,
    "float": _float_value, "filter": _filter_opacity, "content-visibility": _content_visibility,
    "zoom": _zoom_value, "-webkit-text-stroke-width": _stroke_width,
    "-webkit-text-stroke-color": _stroke_color, "text-shadow": _shadow_outlines,
    "font-size": _font_size_state, "clip": _clip_rect_hidden,
    "clip-path": _clip_path_hidden, "text-indent": _offscreen_indent, "transform": _transform_value,
    "mask-image": _mask_image_transparent, "mask": _mask_shorthand_transparent,
    "scale": _scale_value, "rotate": _rotate_value, "translate": _translate_value,
    **dict.fromkeys(_SIZE_PROPS, _upper_px), **dict.fromkeys(_MIN_SIZE_PROPS, _min_size_px),
    **dict.fromkeys(_PADDING_PROPS, _padding_side),
    **dict.fromkeys(_MARGIN_PROPS, _margin_side),
}
