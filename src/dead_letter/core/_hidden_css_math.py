"""CSS math evaluation, length/opacity bounds, and unit helpers for hidden-text filtering."""

from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction
from typing import Any

from dead_letter.core._hidden_css_tokens import (
    _ABSOLUTE_FONT_UNIT_PX,
    _ANGLE_UNITS,
    _ASCII_WHITESPACE,
    _Axes,
    _CSS_DIMENSION_RE,
    _ENV_ARGUMENT,
    _INHERIT_KEYWORDS,
    _LENGTH_UNITS,
    _MATH_FUNCTIONS,
    _MATH_TOKEN,
    _MAX_BLOCK_PX,
    _MAX_CSS_LENGTH,
    _MAX_MATH_FLOAT,
    _MAX_OPACITY_DENOM_BITS,
    _MAX_PARENT_MATH_STEPS,
    _MAX_SCALE,
    _MAX_VIEWPORT_PX,
    _MIN_SCALE,
    _OFFSET_UNIT_PX,
    _ONE,
    _OPACITY_DIGITS,
    _OPACITY_ROUND_SCALE,
    _RELATIVE_FONT_UNIT_FACTOR,
    _ROUND_STRATEGIES,
    _SCALE_CONTEXT,
    _SCALE_DIGITS,
    _SUBSTITUTION_RE,
    _UNIT_SCALE,
    _VAR_ARGUMENT,
    _VIEWPORT_PX,
    _ZERO,
    _ZERO_SCALE,
    _clamped_length,
    _value_components,
    _zero_mantissa,
)


def _is_zero(value: str) -> bool:
    """Whether a size is zero in every layout; math below zero is clamped to zero."""
    match = _CSS_DIMENSION_RE.fullmatch(value)
    if match is not None:
        return _zero_mantissa(match.group(1))
    bounds = _math_bounds(value)
    return bounds is not None and bounds[1] <= 0


def _number_unit(token: str) -> tuple[float, str] | None:
    match = _CSS_DIMENSION_RE.fullmatch(token)
    if match is not None:
        return _clamped_length(match.group(1)), match.group(2)
    computed = _constant_math(token)
    if computed is None:
        return None
    value, unit = computed
    return _clamp_px(value), unit


def _clamp_px(value: Fraction | float) -> float:
    return float(max(-_MAX_CSS_LENGTH, min(_MAX_CSS_LENGTH, value)))


def _math_bounds(value: str) -> tuple[float, float] | None:
    """The least and greatest px a math length can have, whatever the layout size."""
    computed = _constant_math(value, em=16., layout=True)
    if computed is None or computed[1] != "px":
        return None
    n = computed[0]
    low, high = n if isinstance(n, tuple) else (n, n)
    return _clamp_px(low), _clamp_px(high)


def _length_bounds(value: str) -> tuple[float, float]:
    """The least and greatest px of a valid length; zero when it is not computed."""
    match = _CSS_DIMENSION_RE.fullmatch(value)
    if match is None:
        return _math_bounds(value) or (0., 0.)
    number, unit = match.groups()
    size = _layout_size(unit)
    if size is None:
        pixels = _clamped_length(number) * _OFFSET_UNIT_PX.get(unit, 0.)
        return pixels, pixels
    pixels = _clamped_length(number) / 100 * size
    return min(0., pixels), max(0., pixels)


def _layout_size(unit: str) -> int | None:
    """The greatest size 100 of a layout-dependent unit stands for."""
    return _MAX_BLOCK_PX if unit == "%" else _MAX_VIEWPORT_PX if unit in _VIEWPORT_PX else None


def _offset_math(value: str) -> float:
    """The furthest right or down a length can lie, in px, whatever the layout size."""
    bounds = _math_bounds(value)
    return bounds[1] if bounds else 0.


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


def _math_literal(
    value: str, em: float | None, percent: float | None, relative: bool, layout: bool = False
) -> Any:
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
    if layout and (size := _layout_size(unit)) is not None:
        n = n * size / 100
        return ((min(_ZERO, n), max(_ZERO, n)) if n else n), "px"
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
        if unit == "rad":
            return float(n) * (180.0 / math.pi), "deg"
        factor = {"deg": 1, "turn": 360, "grad": 0.9}[unit]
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
        if any(isinstance(v, float) and math.isnan(v) for v, u in args if u != "none"):
            return math.nan, unit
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


def _interval_apply(name: str, args: list[Any], strategy: str) -> Any:
    """``_math_apply`` on (least, greatest) values, for sizes that depend on the layout.

    The result holds every value the operands can give. ValueError for a
    function without simple bounds and for a divisor that can be zero.
    """
    if not any(isinstance(n, tuple) for n, _ in args):
        return _math_apply(name, args, strategy)
    bounds = [n if isinstance(n, tuple) else (n, n) for n, _ in args]
    units = [unit for _, unit in args]
    if not all(math.isfinite(n) for pair in bounds for n in pair):
        raise ValueError
    if name in ("*", "/"):
        if name == "/" and bounds[1][0] <= 0 <= bounds[1][1]:
            raise ValueError
        corners = [_math_apply(name, [(a, units[0]), (b, units[1])], "") for a in bounds[0] for b in bounds[1]]
        values, unit = [n for n, _ in corners], corners[0][1]
        low, high = min(values), max(values)
    elif name == "abs" and len(args) == 1:
        (low, high), unit = bounds[0], units[0]
        low, high = max(_ZERO, low, -high), max(abs(low), abs(high))
    elif name in ("+", "-", "min", "max", "clamp", "calc", "-webkit-calc", ""):
        # Each grows with every operand, apart from what "-" takes away.
        ends = [bounds[0], bounds[1][::-1]] if name == "-" else bounds
        (low, unit), (high, _) = (
            _math_apply(name, [(pair[end], unit) for pair, unit in zip(ends, units)], "") for end in (0, 1)
        )
    else:
        raise ValueError
    return (low if low == high else (low, high)), unit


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


def _constant_math(value: str, *, em: float | None = None, percent: float | None = None,
                   relative: bool = False, angle_percent: bool = False, layout: bool = False) -> Any:
    """Evaluate one component with a shared token cursor and CSS operator precedence.

    With ``layout``, percentages and viewport units stand for any layout size, and
    the quantity can be a (least, greatest) pair.
    Returns a quantity, or None. With ``relative``, math that needs the parent's
    size comes back as a _ParentMath, or None when it has too many steps.
    """
    if value.partition("(")[0] not in _MATH_FUNCTIONS:
        return None
    tokens = iter(_MATH_TOKEN.finditer(value))
    token = ""
    place: Any = None
    literals: dict[str, Any] = {}  # a long value repeats its numbers

    def advance() -> None:
        nonlocal token, place
        for place in tokens:
            token = place.group()
            if token[0] not in _ASCII_WHITESPACE:
                return
        token = ""

    def apply(name: str, args: list[Any], strategy: str = "") -> Any:
        if not relative:
            return _interval_apply(name, args, strategy) if layout else _math_apply(name, args, strategy)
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
                literals[atom] = _math_literal(atom, em, percent, relative, layout)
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
            for n in lhs[0] if isinstance(lhs[0], tuple) else lhs[:1]:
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


def _opacity_product(a: Fraction, b: Fraction) -> Fraction:
    product = a * b
    if product.denominator.bit_length() > _MAX_OPACITY_DENOM_BITS:
        # Bound denominator growth on extreme nesting by rounding up (conservative).
        numerator = (product.numerator * _OPACITY_ROUND_SCALE + product.denominator - 1) // product.denominator
        return Fraction(numerator, _OPACITY_ROUND_SCALE)
    return product


def _negative_dimension(token: str) -> bool:
    match = _CSS_DIMENSION_RE.fullmatch(token)
    return bool(match and match[1].startswith("-") and not _zero_mantissa(match[1]))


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


def _valid_scale(token: str) -> bool:
    """A scale factor or filter amount: a number or a percentage."""
    if "(" in token:
        return _math_call(token, kind="number-percentage")
    match = _CSS_DIMENSION_RE.fullmatch(token)
    return bool(match and match[2] in ("", "%"))


def _scale_factor(token: str) -> Decimal:
    """Absolute scale factor, rounded up at bounded precision; zero only when exactly zero."""
    if "(" in token:
        computed = _constant_math(token, em=16.)
        if computed is None or computed[1] not in ("", "%"):
            return _UNIT_SCALE
        n = abs(computed[0])
        if n == 0:
            return _ZERO_SCALE
        if isinstance(n, Fraction):
            value = _SCALE_CONTEXT.divide(Decimal(n.numerator), Decimal(n.denominator))
        else:
            value = Decimal(n)
        percent = computed[1] == "%"
    else:
        percent = token.endswith("%")
        number = token.strip("+-%")
        if _zero_mantissa(number):
            return _ZERO_SCALE
        mantissa, _, exponent = number.partition("e")
        exponent_digits = exponent.lstrip("+-").lstrip("0")
        if len(exponent_digits) > 9:
            # Beyond any digit count a message can hold: only the direction matters.
            return _MIN_SCALE if exponent.startswith("-") else _MAX_SCALE
        exp = int(exponent_digits or "0") * (-1 if exponent.startswith("-") else 1)
        whole, _, fraction = mantissa.partition(".")
        digits = (whole + fraction).lstrip("0")
        exp -= len(fraction)
        rest = digits[_SCALE_DIGITS:]
        significant = int(digits[:_SCALE_DIGITS]) + (1 if rest.strip("0") else 0)
        value = Decimal(f"{significant}e{exp + len(rest)}")
    value = min(max(value, _MIN_SCALE), _MAX_SCALE)
    return _SCALE_CONTEXT.divide(value, Decimal(100)) if percent else _SCALE_CONTEXT.plus(value)


def _exact_number(token: str) -> Fraction | None:
    """A signed <number> without rounding or saturation; None when it is too long or not finite."""
    if "(" in token:
        computed = _constant_math(token, em=16.)
        if computed is None or computed[1]:
            return None
        number = computed[0]
        return number if isinstance(number, Fraction) else Fraction(number) if math.isfinite(number) else None
    mantissa, _, exponent = token.partition("e")
    if _zero_mantissa(mantissa):
        return _ZERO
    exponent_digits = exponent.lstrip("+-").lstrip("0")
    if len(mantissa) > 600 or len(exponent_digits) > 3 or int(exponent_digits or "0") > 600:
        return None
    return Fraction(f"{mantissa}e{'-' if exponent.startswith('-') else ''}{exponent_digits or 0}")


def _multiply_axes(a: _Axes, b: _Axes) -> _Axes:
    def product(x: Decimal, y: Decimal) -> Decimal:
        return min(_SCALE_CONTEXT.multiply(x, y), _MAX_SCALE) if x and y else _ZERO_SCALE

    return product(a[0], b[0]), product(a[1], b[1])


def _nonnegative_size(value: str) -> bool:
    if not _is_length(value, percentage=True):
        return False
    match = _CSS_DIMENSION_RE.fullmatch(value)
    return match is None or not value.startswith("-") or _zero_mantissa(match.group(1))


def _absolute_px(value: str) -> float | None:
    """A length in px that no font or layout size changes; None for any other."""
    parsed = _number_unit(value)
    if parsed is None:
        return None
    number, unit = parsed
    if number == 0:
        return 0.0
    pixels = _ABSOLUTE_FONT_UNIT_PX.get(unit) if unit else None
    return None if pixels is None else number * pixels


def _upper_px(value: str) -> float:
    """Greatest px a non-negative box size or padding can take; inf when unbounded."""
    if value in ("auto", "none", "initial") or value in _INHERIT_KEYWORDS or _substituted(value):
        return math.inf
    if "(" in value:
        bounds = _math_bounds(value)
        return max(0.0, bounds[1]) if bounds is not None else math.inf
    match = _CSS_DIMENSION_RE.fullmatch(value)
    if match is None:
        return math.inf
    number, unit = match.groups()
    if _zero_mantissa(number):
        return 0.0
    if unit == "%" or unit in _VIEWPORT_PX:
        return max(0.0, _length_bounds(value)[1])
    pixels = _absolute_px(value)
    return pixels if pixels is not None else math.inf
