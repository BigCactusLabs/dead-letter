"""CSS declaration validity and importance are independent of declaration source."""

import pytest

from dead_letter.core.hidden_text import _parse_style, _valid_declaration


@pytest.mark.parametrize(("property_name", "valid", "invalid"), [
    ("visibility", "collapse", "collapsed"),
    ("color", "CanvasText", "ffffff"),
    ("background", "center / cover no-repeat red", "red blue"),
    ("background-color", "light-dark(black, white)", "light-dark(red)"),
    ("background-image", 'url("paper.png")', "paper"),
    ("font", 'bold 18px / 1.2 "Open Sans", serif', "0px"),
    ("font-size", "x-small", "12"),
    ("width", "auto", "none"),
    ("height", "min-content", "-1px"),
    ("max-width", "none", "auto"),
    ("max-height", "fit-content", "-1%"),
    ("overflow", "auto scroll", "scroll hidden auto"),
    ("overflow-x", "clip", "clip scroll"),
    ("clip", "rect(auto, 0, 3px, 0)", "rect(1, 2, 3, 4)"),
    ("clip-path", "inset(3% 4px)", "inset(3 4)"),
    ("text-indent", "1em hanging", "15"),
    ("white-space", "pre-line", "line"),
])
def test_property_grammar(property_name, valid, invalid):
    assert _valid_declaration(property_name, valid.lower())
    assert not _valid_declaration(property_name, invalid)
    assert not _valid_declaration(property_name, "")


@pytest.mark.parametrize(("property_name", "first", "invalid", "last"), [
    ("font-size", "12px", "-2px", "14px"),
    ("color", "red", "ffff00", "green"),
    ("font", "12px serif", "14px", "caption"),
])
def test_discard_invalid_before_importance(property_name, first, invalid, last):
    earlier = f"{property_name}:{first}"
    rejected = f"{property_name}:{invalid} !important"
    later = f"{property_name}:{last}"
    assert _parse_style(rejected, earlier) == _parse_style(earlier)
    assert _parse_style(later, rejected) == _parse_style(later)


@pytest.mark.parametrize(("value", "expected"), [
    ("calc(1px + 2px * 3)", ("px", 7)),
    ("clamp(1px, -2px, 4px)", ("px", 1)),
    ("calc(-2px)", ("px", 0)),
    ("min(3px, 1e-2in)", ("px", 0.96)),
    ("max(2em, 6ex)", ("rel", 3)),
    ("0.1vw", ("px", 1.92)),
    ("0.2vw", False),
    ("10rch", ("px", 80)),
    ("1lh", ("rel", 1.2)),
])
def test_size_constants(value, expected):
    assert _parse_style("font-size:" + value).font_size == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("calc(10% / 2)", "1/20"), ("hypot(0.03, 0.04)", "1/20"),
    ("mod(.7, .25)", "1/5"), ("calc(0.01 + 0.04)", "1/20"),
])
def test_opacity_constants(value, expected):
    from fractions import Fraction

    assert _parse_style("opacity:" + value).opacity == Fraction(expected)


@pytest.mark.parametrize(("value", "rgb"), [
    ("hwb(100grad 100% 0%)", (255, 255, 255)),
    ("hsl(.5turn 100% 50%)", (0, 255, 255)),
    ("lab(100 0 0)", (255, 255, 255)),
    ("lch(50% 0 0rad)", (119, 119, 119)),
    ("oklab(0 none none)", (0, 0, 0)),
    ("oklch(1 0 none)", (255, 255, 255)),
    ("color(srgb 2e-1 0 1)", (51, 0, 255)),
    ("color(srgb-linear .5 0 1)", (188, 0, 255)),
    ("color(display-p3 1 0 0)", (255, 0, 0)),
    ("color(a98-rgb 1 1 1)", (255, 255, 255)),
    ("color(prophoto-rgb 1 1 1)", (255, 255, 255)),
    ("color(rec2020 1 1 1)", (255, 255, 255)),
    ("color(xyz 0 0 0)", (0, 0, 0)),
    ("color(xyz-d50 .9643 1 .8251)", (255, 255, 255)),
    ("color(xyz-d65 .9505 1 1.089)", (255, 255, 255)),
])
def test_srgb_conversion(value, rgb):
    from dead_letter.core.hidden_text import _parse_color

    assert _parse_color(value) == (*rgb, 1.0)


@pytest.mark.parametrize("value", [
    "lab(50%, 0, 0)", "rgb(0%, 1, 2)", "hwb(1turn 0% 0% 20%)",
    "rgb(1,2,3 / .2)", "color(cmyk 0 0 0)", "hsl(1% 2% 3%)",
])
def test_invalid_color_syntax(value):
    assert not _valid_declaration("color", value)


@pytest.mark.parametrize("sheet", [False, True])
@pytest.mark.parametrize("name", ["color", r"\63 olor"])
def test_alpha_threshold(sheet, name):
    from dead_letter.core.hidden_text import HiddenTextStats, strip_hidden_html

    def sample(alpha):
        declaration = f"{name}:oklab(50% none none / {alpha})"
        html = (f"<style>p{{{declaration}}}</style><p>Caption</p>" if sheet
                else f'<p style="{declaration}">Caption</p>')
        return strip_hidden_html(html, HiddenTextStats())

    assert "Caption" not in sample("5%")
    assert "Caption" in sample("5.1%")


@pytest.mark.parametrize("value", [
    "rgb(from red calc(r / 2) g b)", "color(from white xyz-d50 x y z)",
    "hsl(from currentcolor h s l / alpha)", "rgb(calc(1 + 2) 2 3)",
])
def test_known_uncomputed_channels(value):
    assert _valid_declaration("color", value)


@pytest.mark.parametrize("value", [
    "color(from white unknown r g b)", "rgb(from white x y z)",
    "rgb(from white r 2px b)", "rgb(from white / g b)",
])
def test_channels_must_belong_to_color_space(value):
    assert not _valid_declaration("color", value)


def test_long_numeric_fields():
    import time

    from dead_letter.core.hidden_text import _opacity_value, _parse_color

    zeros = "0" * 200_000
    start = time.perf_counter()
    assert _opacity_value("5e-" + zeros + "2") * 20 == 1
    assert _parse_color("rgb(1." + zeros + " 2 3)") == (1, 2, 3, 1.)
    assert time.perf_counter() - start < 2.


def test_long_declaration_list():
    import time

    sheet = "color:navy;" * 20_000
    start = time.perf_counter()
    assert _parse_style("color:teal", sheet).fg == (0, 128, 128, 1.)
    assert time.perf_counter() - start < 2.
