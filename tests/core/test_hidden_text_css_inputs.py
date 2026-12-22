"""CSS input boundaries and property grammar checks."""

import pytest

from dead_letter.core.hidden_text import _parse_style, _valid_declaration


@pytest.mark.parametrize(("partial", "complete"), [
    ("color:rgb(10 20 30", "color:rgb(10 20 30)"),
    ("font:14px 'News", "font:14px 'News'"),
    ("font-size:calc((14px", "font-size:calc((14px))"),
    ("background:url(paper.png", "background:url(paper.png)"),
])
def test_declaration_end_of_input(partial, complete):
    assert _parse_style(partial) == _parse_style(complete)
    assert _parse_style("color:blue", partial).fg == (0, 0, 255, 1.)


@pytest.mark.parametrize(("style", "expected"), [
    (r"font-size:1p\78", "font-size:1px"),
    (r"font-size:\31 4px", ""),
    (r"opacity:\31", ""),
    (r"color:#0\30 f", "color:#00f"),
    (r"color:blue\9", ""),
    (r"font:14px 'a\'b',serif", "font:14px serif"),
])
def test_token_role_survives_escaping(style, expected):
    assert _parse_style(style) == _parse_style(expected)


@pytest.mark.parametrize(("family", "valid"), [
    ("14px serif bold", False), ("14px News Serif", True),
    ("14px 'News Serif',sans-serif", True), ("oblique 10deg 14px serif", True),
])
def test_font_family_and_style_angle(family, valid):
    assert _valid_declaration("font", family.lower()) is valid


@pytest.mark.parametrize(("value", "valid"), [
    ("max(3px,3)", False), ("calc(1px + 1)", False), ("round(3,1px)", False),
    ("hypot(1,1px)", False), ("mod(5px,3)", False), ("calc(3px / 1px)", False),
    ("calc(tan(45px) * 14px)", False), ("calc(1px+ 2px)", False),
    ("calc(18px * 2)", True), ("calc(18px + 2%)", True),
])
def test_math_result_type(value, valid):
    assert _valid_declaration("font-size", value) is valid


@pytest.mark.parametrize(("value", "expected"), [
    ("round(3px,0px)", ("px", 0)), ("mod(5px,0px)", ("px", 0)),
    ("calc(nan * 1px)", ("px", 0)), ("calc(1px / infinity)", ("px", 0)),
    ("calc(-infinity * 1px)", ("px", 0)), ("max(3px, 2px)", ("px", 3)),
])
def test_math_nonfinite_values(value, expected):
    assert _parse_style("font-size:" + value).font_size == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("rgb(0 0 0 / calc(0.5))", 0.5), ("rgba(0,0,0,min(0.4,1))", 0.4),
    ("hsla(0,0%,0%,calc(25%))", 0.25),
])
def test_color_component_math(value, expected):
    from dead_letter.core.hidden_text import _parse_color

    assert _parse_color(value) == (0, 0, 0, expected)


@pytest.mark.parametrize(("value", "valid"), [
    ("linear-gradient(red)", True), ("linear-gradient(red,50%,blue)", True),
    ("linear-gradient(to top right,red 0 10%,blue)", True),
    ("linear-gradient(xyz)", False), ("linear-gradient(red,foo)", False),
    ("linear-gradient(red,,blue)", False), ("linear-gradient(45,red,blue)", False),
    ("linear-gradient(to foo,red,blue)", False), ("linear-gradient(to left left,red,blue)", False),
    ("linear-gradient(30%,red,blue)", False), ("linear-gradient(red,30%)", False),
    ("radial-gradient(circle 50%,red,blue)", False), ("radial-gradient(foo,red,blue)", False),
    ("radial-gradient(ellipse 30% 40% at top left,red,blue)", True),
    ("-webkit-linear-gradient(top,red,blue)", True),
    ("-webkit-gradient(linear,left top,right top,from(red),to(blue))", True),
    ('-webkit-image-set(url(a) 1x,url(b) 2x)', True),
    ("-webkit-cross-fade(url(a),url(b),.5)", True),
    ("url(a b)", False), ("url(a(b)", False), ('url(a"b)', False),
    ('url("a b")', True), ("element(#a)", False), ("cross-fade(red,blue)", False),
])
def test_image_grammar(value, valid):
    assert _valid_declaration("background-image", value) is valid


@pytest.mark.parametrize(("value", "valid"), [
    ("-webkit-fill-available", True), ("-moz-max-content", False), ("fit-content(5px)", False),
    ("var(red)", False), ("var(--size)", True), ("env()", False), ("env(size,10px)", True),
])
def test_size_value_grammar(value, valid):
    assert _valid_declaration("height", value) is valid


@pytest.mark.parametrize(("value", "base", "expected"), [
    ("calc(1em - 16px)", 24, 8), ("min(1em,1px)", 16, 1),
    ("calc(100% - 15px)", 20, 5), ("max(12px,.1em)", 16, 12),
    ("clamp(0px,1vw,1px)", 16, 1), ("clamp(12px,1vw + 1em,20px)", 16, 20),
])
def test_math_with_parent_basis(value, base, expected):
    from dead_letter.core.hidden_text import _constant_math

    assert _constant_math(value, em=base, percent=base) == (expected, "px")


@pytest.mark.parametrize(("value", "zero"), [
    ("min(0px,10%)", True), ("calc(600px - 100%)", False),
    ("calc(100% - 20px)", False), ("calc(1% - 1px)", False),
])
def test_size_with_unknown_percentage_basis(value, zero):
    from dead_letter.core.hidden_text import _is_zero

    assert _is_zero(value) is zero


@pytest.mark.parametrize("depth", [33, 60, 99, 100, 101, 150])
def test_math_function_depth(depth):
    expression = "calc(" * depth + "13px" + ")" * depth
    assert _valid_declaration("font-size", expression) is (depth <= 100)


def test_large_css_value_lists():
    from time import perf_counter

    from dead_letter.core.hidden_text import _constant_math

    stops = ["navy", "teal"] * 20_000
    start = perf_counter()
    assert _valid_declaration("background-image", "linear-gradient(" + ",".join(stops) + ")")
    assert perf_counter() - start < 2
    start = perf_counter()
    assert _constant_math("max(" + "12px," * 40_000 + "13px)") == (13, "px")
    assert perf_counter() - start < 2


def test_normalized_dimension_keeps_its_original_exponent():
    assert _parse_style(r"font-size:1e2p\78").font_size == ("px", 100)
    assert _parse_style(r"font-size:1\65+2px").font_size is None


def test_readable_rgb_declaration_skips_tree_walk():
    from dead_letter.core.hidden_text import may_contain_hidden_html

    assert not may_contain_hidden_html('<p style="color:rgb(20 30 40)">Caption</p>')
