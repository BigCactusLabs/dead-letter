"""CSS declaration parsing, cascade resolution, and style state for hidden-text filtering."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from dead_letter.core._hidden_css_tokens import (
    REASON_CLIP_HIDDEN,
    REASON_DISPLAY_NONE,
    REASON_MSO_HIDE,
    REASON_OFFSCREEN_INDENT,
    REASON_OPACITY_ZERO,
    _ASCII_WHITESPACE,
    _Axes,
    _CSS_ESCAPE_RE,
    _EXPANDED_PROPS,
    _HIDDEN_OVERFLOW,
    _IMPORTANT_RE,
    _INHERIT_KEYWORDS,
    _INSET_SIDES,
    _INVALID,
    _MARGIN_PROPS,
    _NOCHANGE,
    _ONE,
    _PADDING_PROPS,
    _PROPERTY_ALIASES,
    _REVERT_LAYER,
    _SHEET_PROPS,
    _SUBSTITUTION_RE,
    _ascii_lower,
    _component_words,
    _css_unescape,
    _decode_css_names,
    _split_css,
    _split_declarations,
)
from dead_letter.core._hidden_css_math import (
    _ParentMath,
    _substituted,
)
from dead_letter.core._hidden_css_color import (
    _background_attachment_state,
    _background_color,
    _background_layers,
    _background_position_axis_state,
    _background_position_state,
    _background_repeat_state,
    _background_shorthand_coverage,
    _background_size_state,
    _clip_boxes,
    _foreground_color,
    _valid_color,
)
from dead_letter.core._hidden_css_values import (
    _SYSTEM_FONTS,
    _VALUE_PARSERS,
    _box_sides,
    _font_size_component,
    _font_size_state,
    _margin_side,
    _offset_value,
    _padding_side,
    _stroke_color,
    _stroke_parts,
    _stroke_width,
    _transform_translation,
    _translate_translation,
    _valid_declaration,
)


@dataclass(slots=True, frozen=True)
class _Style:
    subtree_reason: str | None = None
    visibility: bool | None = None  # True hidden, False visible, None inherit
    # ("px", size) in pixels, ("rel", factor of the parent size), False a
    # size this module cannot compute (keywords, calc()), None inherit.
    font_size: tuple[str, float] | _ParentMath | Literal[False] | None = None
    fg: Any = _NOCHANGE
    bg: Any = _NOCHANGE  # the background colour alone
    bg_image: bool = False  # a visible image paints behind the text, so the colour there is unknown
    bg_current_color: bool = False  # a non-text-clipped gradient whose only visible stop is currentcolor
    bg_uncertain: bool = False  # an unresolved var()/env() background that may or may not paint
    author_color: bool = False  # author CSS overrides link colours and colour attributes
    author_background: bool = False
    clip_solid: bool = False  # the background colour is clipped to the glyphs
    clip_image: bool = False  # so is an image or a gradient with a visible stop
    clip_current_color: bool = False  # so is a gradient whose only visible stop is currentcolor
    clip_color: Any = _NOCHANGE  # a uniform opaque gradient clipped to the glyphs
    fill: Any = _NOCHANGE  # -webkit-text-fill-color; "currentcolor" for the text colour
    # Painted around the glyphs, in these colours (_NOCHANGE for the text colour); None inherits.
    stroke_width: bool | tuple[str, float] | None = None  # whether the stroke is wide enough, or ("em", factor)
    stroke_color: Any = None
    shadow: tuple[Any, ...] | None = None
    # The element's own opacity, an exact Fraction in [0, 1]; _INHERIT for
    # ``inherit``; None when it declares none (or one not computed here).
    opacity: Any = None
    filter_opacity: Any = _ONE  # an exact Fraction, or _INHERIT
    content_visibility: str | None = None
    # None for static, or a position that is not known.
    position: str | None = None
    left: float = 0.0  # px; 0 when not an absolute length
    top: float = 0.0
    has_x_offset: bool = False  # left or right is set, so the static position is not used
    has_y_offset: bool = False
    pad_left: float = 0.0
    pad_top: float = 0.0
    margin_left: float = 0.0
    margin_top: float = 0.0
    clips_to_zero: bool = False  # clipped overflow of a box with no width or no height
    clips_to_pixel: bool = False  # clipped overflow of a box at most 1px wide and high
    # A valid display value, space-normalised; _INHERIT for ``inherit``; None for default.
    display: Any = None
    floated: bool = False
    transform: bool = False  # a transform, scale, translate or rotate applies
    translate_x: float = 0.0
    translate_y: float = 0.0
    # Per transform function: the x and y factors, and whether it mixes the axes.
    scale_steps: tuple[tuple[_Axes, bool], ...] = ()
    zoom: Any = None  # a factor, _INHERIT, or None when it declares none


_EMPTY_STYLE = _Style()


def _parsed_properties(name: str, value: str, *, validator: Any = None) -> tuple[tuple[str, Any], ...]:
    """The longhand states a declaration sets; empty when CSS drops it."""
    validate = _valid_declaration if validator is None else validator
    if name == "font" and not _SUBSTITUTION_RE.search(value) and value not in _INHERIT_KEYWORDS:
        if value in _SYSTEM_FONTS or value == "initial":
            return (("font-size", False),)
        size = _font_size_component(value)
        return (("font-size", _font_size_state(size)),) if size is not None else ()
    if not validate(name, value):
        return ()
    if value == "revert-layer":
        return tuple((prop, _REVERT_LAYER) for prop in _EXPANDED_PROPS.get(name, (name,)))
    if name == "font":
        return (("font-size", None if value in _INHERIT_KEYWORDS else False),)
    single = value in _INHERIT_KEYWORDS or value == "initial" or _substituted(value)
    if name == "color":
        return ((name, _foreground_color(value)), ("author-color", value != "revert"))
    if name == "-webkit-text-fill-color":
        current = value in ("initial", "currentcolor")
        return ((name, "currentcolor" if current else _foreground_color(value)),)
    if name == "-webkit-text-stroke":
        width, color = (value, value) if single else _stroke_parts(value) or ("0", "currentcolor")
        return (("-webkit-text-stroke-width", _stroke_width(width)), ("-webkit-text-stroke-color", _stroke_color(color)))
    if name == "background":
        if single:
            color_source = value
        else:
            # Only the final layer of a background shorthand may declare a colour.
            final_layer = _split_css(value, ",")[-1]
            color_source = next((word for word in _component_words(final_layer) if _valid_color(word)), "")
        sizes, repeats, pos_x, pos_y, attachments = _background_shorthand_coverage(value)
        return (
            ("background-layers", _background_layers(value)),
            ("background-color", _background_color(color_source)),
            ("author-background", value != "revert"),
            ("background-clip", _clip_boxes(value)),
            ("background-size", sizes),
            ("background-repeat", repeats),
            ("background-position-x", pos_x),
            ("background-position-y", pos_y),
            ("background-attachment", attachments),
        )
    if name == "background-image":
        return (("background-layers", _background_layers(value)),)
    if name == "background-color":
        return ((name, _background_color(value)), ("author-background", value != "revert"))
    if name == "background-clip":
        return ((name, tuple(box.strip(_ASCII_WHITESPACE) for box in value.split(","))),)
    if name == "background-size":
        return ((name, _background_size_state(value)),)
    if name == "background-repeat":
        return ((name, _background_repeat_state(value)),)
    if name == "background-position":
        px, py = _background_position_state(value)
        return (("background-position-x", px), ("background-position-y", py))
    if name == "background-position-x":
        return ((name, _background_position_axis_state(value, "x")),)
    if name == "background-position-y":
        return ((name, _background_position_axis_state(value, "y")),)
    if name == "background-attachment":
        return ((name, _background_attachment_state(value)),)
    if name in _INSET_SIDES:
        sides = _INSET_SIDES[name]
        words = [value] if single else _component_words(value)
        if name == "inset":
            words = _box_sides(words)
        states: list[tuple[str, Any]] = []
        for i, side in enumerate(sides):
            word = words[min(i, len(words) - 1)]
            states.append((side, _offset_value(word)))
            states.append((side + "-set", word not in ("auto", "initial", "unset", "revert")))
        return tuple(states)
    if name == "padding":
        return tuple(zip(_PADDING_PROPS, map(_padding_side, _box_sides([value] if single else _component_words(value)))))
    if name == "margin":
        return tuple(zip(_MARGIN_PROPS, map(_margin_side, _box_sides([value] if single else _component_words(value)))))
    if name == "overflow":
        words = [value] if single else _component_words(value)
        return (("overflow-x", words[0]), ("overflow-y", words[-1]))
    if name in ("mask", "mask-image"):
        parse = _VALUE_PARSERS[name]
        return (("mask-image", parse(value)),)
    parse = _VALUE_PARSERS.get(name)
    result = parse(value) if parse else value
    if result is _INVALID:
        return ()
    if name == "transform":
        return ((name, result), ("transform-translate", _transform_translation(value)))
    if name == "translate":
        return ((name, result), ("translate-offset", _translate_translation(value)))
    return ((name, result),)


# One source's winning declarations: whether each is important, its longhand and its state.
_Declarations = tuple[tuple[bool, str, Any], ...]


class _StyleReader:
    """Reuse parsed declarations and cascade results within one document."""

    def __init__(self, *, parser: Any = None, validator: Any = None) -> None:
        self.values: dict[tuple[str, str], tuple[tuple[str, Any], ...]] = {}
        self.sources: dict[str, _Declarations] = {"": ()}
        # Keyed by layer rank and source number. Parsed values are no keys: a
        # sender can choose numbers that all hash alike.
        self.source_ids: dict[str, int] = {}
        self.styles: dict[tuple[tuple[int | None, int], ...], _Style] = {(): _EMPTY_STYLE}
        self._parser = _parsed_properties if parser is None else parser
        self._validator = validator

    def declarations(self, source: str) -> _Declarations:
        if source in self.sources:
            return self.sources[source]
        props: dict[tuple[bool, str], Any] = {}
        for part in _split_declarations(_ascii_lower(source)):
            name, sep, val = part.partition(":")
            name = _ascii_lower(_CSS_ESCAPE_RE.sub(_css_unescape, name).strip(_ASCII_WHITESPACE))
            if not sep or name not in _SHEET_PROPS:
                continue
            name = _PROPERTY_ALIASES.get(name, name)
            val = val.strip(_ASCII_WHITESPACE)
            if "\\" in val:
                val = _decode_css_names(val)
            marker = _IMPORTANT_RE.search(val)
            bang = val.index("!", marker.start()) if marker else -1
            imp = bang >= 0 and val[bang+1:].strip(_ASCII_WHITESPACE) == "important"
            raw = val[:bang] if imp else val
            key = (name, raw.strip(_ASCII_WHITESPACE))
            if key not in self.values:
                if self._validator is None or self._parser is not _parsed_properties:
                    self.values[key] = self._parser(*key)
                else:
                    self.values[key] = _parsed_properties(*key, validator=self._validator)
            for prop, parsed in self.values[key]:
                props[imp, prop] = parsed
        self.sources[source] = tuple((imp, prop, parsed) for (imp, prop), parsed in props.items())
        return self.sources[source]

    def read(self, style: str, sheet: str | tuple[tuple[int, str], ...]) -> _Style:
        """Cascade an element's sheet declarations (by ascending layer rank) and its ``style``."""
        layered = ((0, sheet),) if isinstance(sheet, str) else sheet
        # The inline declarations are a layer of their own, ranked None.
        sources = [(rank, source) for rank, source in (*layered, (None, style)) if self.declarations(source)]
        key = tuple((rank, self.source_ids.setdefault(source, len(self.source_ids))) for rank, source in sources)
        if key not in self.styles:
            self.styles[key] = _resolved_style(_cascaded([(rank, self.sources[source]) for rank, source in sources]))
        return self.styles[key]


def _cascaded(sources: Sequence[tuple[int | None, _Declarations]]) -> dict[str, Any]:
    """Resolve importance, layers and order (CSS Cascade 5, 6.1).

    Normal declarations: sheet layers in order, then inline. Important ones:
    sheet layers in reverse, then inline. ``revert-layer`` leaves the value that
    the layers before it give.
    """
    layers: dict[int | None, dict[bool, dict[str, Any]]] = {}
    for rank, entries in sources:
        winners = layers.setdefault(rank, {False: {}, True: {}})
        for imp, prop, parsed in entries:
            winners[imp][prop] = parsed
    ranks = [rank for rank in layers if rank is not None]
    order: list[tuple[bool, int | None]] = [(False, rank) for rank in ranks]
    order.append((False, None))
    order.extend((True, rank) for rank in reversed(ranks))
    order.append((True, None))
    props: dict[str, Any] = {}
    for imp, rank in order:
        if rank in layers:
            props.update((p, v) for p, v in layers[rank][imp].items() if v is not _REVERT_LAYER)
    return props


def _parse_style(style: str, sheet: str = "") -> _Style:
    return _StyleReader().read(style, sheet)


def _resolved_style(props: dict[str, Any]) -> _Style:
    get = props.get
    overflow_x, overflow_y = get("overflow-x"), get("overflow-y")
    # A hidden axis makes the other one auto, which clips as well; clip does not.
    clips_x = overflow_x in _HIDDEN_OVERFLOW or overflow_y == "hidden"
    clips_y = overflow_y in _HIDDEN_OVERFLOW or overflow_x == "hidden"
    width, height = get("width", math.inf), get("height", math.inf)
    top, right, bottom, left = (get(prop, (0.0, 0.0)) for prop in _PADDING_PROPS)
    max_width, max_height = get("max-width", math.inf), get("max-height", math.inf)
    min_width, min_height = get("min-width", 0.0), get("min-height", 0.0)
    # Text starts after the left and top padding, so only the space behind it shows any.
    content_x = math.inf if width == math.inf and max_width == math.inf else max(min_width, min(width, max_width))
    content_y = math.inf if height == math.inf and max_height == math.inf else max(min_height, min(height, max_height))
    zero_x, zero_y = content_x + right[1] <= 0.0, content_y + bottom[1] <= 0.0
    # Sub-pixel trailing padding (< 0.5px) snaps away and does not open a 1px clip box.
    tiny_x = content_x + (0.0 if right[1] < 0.5 else right[1]) <= 1.0
    tiny_y = content_y + (0.0 if bottom[1] < 0.5 else bottom[1]) <= 1.0

    reason = None
    if get("display") == "none":
        reason = REASON_DISPLAY_NONE
    elif get("mso-hide") == "all":
        reason = REASON_MSO_HIDE
    elif (get("clip") and get("position") in ("absolute", "fixed")) or get("clip-path"):
        reason = REASON_CLIP_HIDDEN
    elif get("mask-image"):
        reason = REASON_OPACITY_ZERO
    elif get("text-indent") and clips_x and get("white-space") == "nowrap":
        reason = REASON_OFFSCREEN_INDENT

    steps: list[tuple[_Axes, bool]] = []
    for prop in ("translate", "rotate", "scale", "transform"):
        steps.extend(get(prop) or ())

    clips = get("background-clip") or ("border-box",)
    images = get("background-layers") or (None,)
    sizes = get("background-size") or (True,)
    repeats = get("background-repeat") or ("repeat",)
    pos_x = get("background-position-x") or (True,)
    pos_y = get("background-position-y") or (True,)
    attachments = get("background-attachment") or (True,)
    effective_images = tuple(
        "image"
        if isinstance(image, tuple)
        and not (
            sizes[i % len(sizes)]
            and (
                repeats[i % len(repeats)] == "repeat"
                or (
                    repeats[i % len(repeats)] == "no-repeat"
                    and pos_x[i % len(pos_x)]
                    and pos_y[i % len(pos_y)]
                    and attachments[i % len(attachments)]
                )
            )
        )
        else image
        for i, image in enumerate(images)
    )
    clipped_images = tuple(image for i, image in enumerate(effective_images) if clips[i % len(clips)] == "text")
    bg_layers = tuple(image for i, image in enumerate(effective_images) if clips[i % len(clips)] != "text")
    top_bg_layer = next((layer for layer in bg_layers if layer is not None), None)
    bg_color = get("background-color", _NOCHANGE)
    if isinstance(top_bg_layer, tuple):
        bg_color = top_bg_layer
        has_bg_image = False
        has_bg_current_color = False
        has_bg_uncertain = False
    else:
        has_bg_image = "image" in bg_layers
        has_bg_current_color = "currentcolor" in bg_layers
        has_bg_uncertain = "uncertain" in bg_layers
    top_clipped = next((layer for layer in clipped_images if layer is not None), None)
    clip_solid = clips[(len(images) - 1) % len(clips)] == "text"
    clip_image = "image" in clipped_images or "uncertain" in clipped_images
    clip_current_color = "currentcolor" in clipped_images
    clip_color: Any = _NOCHANGE
    if isinstance(top_clipped, tuple):
        clip_color = top_clipped
        clip_image = False
        clip_current_color = False
    tr_x, tr_y = get("translate-offset", (0.0, 0.0))
    tf_x, tf_y = get("transform-translate", (0.0, 0.0))
    if get("rotate") or get("scale"):
        translate_x, translate_y = 0.0, 0.0
    else:
        translate_x, translate_y = tr_x + tf_x, tr_y + tf_y
    return _Style(
        subtree_reason=reason, visibility={"hidden": True, "collapse": True, "visible": False}.get(get("visibility", "")),
        font_size=get("font-size"), fg=get("color", _NOCHANGE), bg=bg_color,
        bg_image=has_bg_image, bg_current_color=has_bg_current_color,
        bg_uncertain=has_bg_uncertain,
        author_color=get("author-color", False), author_background=get("author-background", False),
        # The colour is clipped like the bottom layer.
        clip_solid=clip_solid,
        clip_image=clip_image,
        clip_current_color=clip_current_color,
        clip_color=clip_color,
        fill=get("-webkit-text-fill-color", _NOCHANGE),
        stroke_width=get("-webkit-text-stroke-width"), stroke_color=get("-webkit-text-stroke-color"),
        shadow=get("text-shadow"),
        opacity=get("opacity"), filter_opacity=get("filter", _ONE), content_visibility=get("content-visibility"),
        position=get("position"), left=get("left", 0.), top=get("top", 0.),
        has_x_offset=get("left-set", False) or get("right-set", False),
        has_y_offset=get("top-set", False) or get("bottom-set", False),
        pad_left=left[0], pad_top=top[0],
        margin_left=get("margin-left", 0.0), margin_top=get("margin-top", 0.0),
        clips_to_zero=bool((clips_x and zero_x) or (clips_y and zero_y)),
        clips_to_pixel=bool(clips_x and clips_y and tiny_x and tiny_y),
        display=get("display"), floated=bool(get("float")), transform=bool(steps),
        translate_x=translate_x, translate_y=translate_y,
        scale_steps=tuple(steps), zoom=get("zoom"),
    )
