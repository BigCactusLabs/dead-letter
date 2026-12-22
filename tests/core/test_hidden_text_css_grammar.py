"""Declaration grammar and per-document cascade reuse."""

import pytest

from dead_letter.core import hidden_text as css
from dead_letter.core._html_parser import parse_html


def _assert_declaration(prop, value, valid):
    assert css._valid_declaration(prop, value) is valid
    source = f"{prop}:{value}"
    reader = css._StyleReader()
    entries = reader.declarations(source)
    assert bool(entries) is valid
    assert reader.read(source, "") == reader.read("", source)


@pytest.mark.parametrize(("prop", "value", "expected"), [
    ("font", "14px PT Serif", True), ("font", "14px serif book", False),
    ("font", "14px ui-serif book", True), ("font", "14px a inherit", True),
    ("font", "14px default", False), ("font", r"14px a\,b", True),
    ("font", r"14px \31 a", True), ("font", "14px -1a", False),
    ("font", "oblique 120deg 14px serif", False), ("font", "oblique 0 Arial", True),
    ("font", "calc(400) 14px serif", True), ("font-size", "-webkit-xxx-large", True),
    ("background", "border-area red", True),
    ("background-image", "-webkit-radial-gradient(center, ellipse cover, red, blue)", True),
    ("background-image", "-webkit-linear-gradient(top, red, 20%, blue)", False),
    ("background-image", 'image-set(url(a) type("image/png") 1x)', True),
    ("background-image", "image-set(image-set(url(a)))", False),
    ("background-image", "conic-gradient(red calc(1turn - 10%), blue)", True),
    ("color", "contrast-color(white)", True), ("color", "-webkit-link", True),
    ("color", "color-mix(red calc(20%), blue)", True),
    ("clip-path", "inset(1px round 1px 2px 3px 4px 5px)", False),
    ("clip-path", "circle(at left 10px top)", False), ("clip-path", "xywh(0 0 20px 20px)", True),
    ("height", "contain", False), ("font-size", "14px\u00a0", False),
])
def test_grammar(prop, value, expected):
    _assert_declaration(prop, value, expected)


def test_shared_declaration_validation(monkeypatch):
    calls = []
    validate = css._valid_declaration
    def recorded(name, value):
        calls.append((name, value))
        return validate(name, value)
    monkeypatch.setattr(css, "_valid_declaration", recorded)
    tree = parse_html("<style>i{color:navy}</style>" + "".join(
        f'<i style="font-size:{n}px">Index</i>' for n in range(10, 110)))
    css.strip_hidden_from_tree(tree, css.HiddenTextStats())
    assert calls.count(("color", "navy")) == 1


@pytest.mark.parametrize(("family", "valid"), [
    ("Microsoft Sans Serif", True), ("PT Serif", True), ("Cambria Math", True),
    ("sans serif", True), ("-webkit-body Book", False), ("fantasy Book", False),
    ("ui-sans-serif Narrow", True), ("ui-monospace Mono", True), ("ui-rounded Bold", True),
    ("emoji Display", True), ("fangsong Std", True), ("--a", True), ("-a", True),
    ("-", False), ("_a", True), ("é", True), (r"syst\65 m-ui Book", False),
    (r"sans-serif\9", True), ("a" + chr(92), True), ("initial a", True),
    ("unset", False), ("revert", False), ("revert-layer", False), ("revert-rule", False),
    ("inherit", False), ("none,normal,bold,caption,medium", True),
    ("'a' 'b'", False), ("'a''b'", False), ("'a' Book", False), ("Book 'a'", False),
])
def test_family_list(family, valid):
    _assert_declaration("font", "14px " + family, valid)


@pytest.mark.parametrize(("value", "valid"), [
    (r"14px/20p\78 Arial", False), (r"14px/20p\78  Arial", True), ("oblique -90deg 14px Arial", True),
    ("oblique calc(100deg) 14px Arial", True), ("oblique 0 14px Arial", False),
    ("max(250,400) 14px Arial", True), ("clamp(none,14px,20px)/clamp(1,1.2,none) Arial", True),
    ("-webkit-xxx-large Arial", True),
])
def test_font_components(value, valid):
    _assert_declaration("font", value, valid)


@pytest.mark.parametrize(("value", "valid"), [
    ("radial-gradient(at left 10px top,red,blue)", False),
    ("radial-gradient(at left 10px top 20px,red,blue)", True),
    ("conic-gradient(at center top 2px,red,blue)", False),
    ("conic-gradient(red calc(10%),blue)", True),
    ("-webkit-linear-gradient(left top in srgb,red,blue)", True),
    ("-webkit-repeating-linear-gradient(in oklab top left,red,blue)", True),
    ("-webkit-linear-gradient(0,red,blue)", True),
    ("-webkit-linear-gradient(in hsl,red,blue)", True),
    ("-webkit-linear-gradient(to top,red,blue)", False),
    ("-webkit-repeating-radial-gradient(top left,cover ellipse,red,blue)", True),
    ("-webkit-radial-gradient(circle cover,red,blue)", True),
    ("-webkit-radial-gradient(left,5px 8px,red,blue)", True),
    ("-webkit-radial-gradient(circle 5px,red,blue)", False),
    ("-webkit-radial-gradient(center,5px,red,blue)", False),
    ("-webkit-radial-gradient(in srgb,red,blue)", False),
    ("-webkit-radial-gradient(ellipse,center,red,blue)", False),
    ("-webkit-radial-gradient(red,50%,blue)", False),
    ("-webkit-gradient(linear,left top,50% 20,from(red),to(blue))", True),
    ("-webkit-gradient(linear,top left,0 0,from(red))", False),
    ("-webkit-gradient(radial,0 0,-1,0 0,1)", False),
    ("-webkit-gradient(linear,0 0,1 1,color-stop(.5,currentcolor))", False),
    ('-webkit-image-set("photo" calc(1x) type("image/jpeg"))', True),
    ('image-set("photo" type("a") type("b"))', False),
    ('image-set("photo" 1x 2x)', False), ('image-set("photo" -1x)', False),
    ("image(red)", True), ("light-dark(url(day),url(night))", True),
])
def test_background_image_grammar(value, valid):
    _assert_declaration("background-image", value, valid)


@pytest.mark.parametrize(("prop", "value", "valid"), [
    ("background", "left 10px top", True),
    ("clip-path", "ellipse(at center top 2px)", False),
    ("clip-path", "ellipse(at right 1px bottom 2px)", True),
    ("clip-path", "inset(2px round / 1px)", False), ("clip-path", "inset(2px round 1px /)", False),
    ("clip-path", "inset(0 round 1px 2px / 3px 2px)", True),
    ("clip-path", 'path("M0 0L1 1")', True), ("clip-path", "rect(0 1px 1px 0)", True),
    ("clip-path", "polygon(round 2px,0 0,1px 2px,3px 2px)", True),
    ("clip-path", "shape(from 0 0, line to 2px 2px)", True),
    ("color", "alpha(from red / .7)", True), ("color", "-webkit-activelink", True),
    ("color", "color(display-p3-linear 0 0 0)", True),
    ("color", "color-mix(red 101%,blue)", False), ("color", "color-mix(red -1%,blue)", False),
    ("color", "color-mix(red 100%,blue)", True),
    ("width", "contain", False), ("max-height", "contain", False),
])
def test_shape_background_and_color_values(prop, value, valid):
    _assert_declaration(prop, value, valid)


@pytest.mark.parametrize(("value", "expected"), [
    ("clamp(none,3px,2px)", (2, "px")), ("clamp(2px,3px,none)", (3, "px")),
    ("clamp(2px,none,3px)", None), ("round(2.9)", (3, "")),
    ("round(7px,-4px)", (8, "px")), ("rem(nan,4)", (0, "")),
    ("hypot(3,nan)", (0, "")), ("-webkit-calc(1 + 2)", (3, "")),
    ("sign(1em - 4px)", (1, "")), ("calc(1vw / 1vw)", (1, "")),
])
def test_constant_calculations(value, expected):
    assert css._constant_math(value, em=16) == expected


@pytest.mark.parametrize("value", ["run-in", "inline run-in", "ruby-base", "ruby-base-container", "ruby-text-container"])
def test_display_internal_values(value):
    assert css._display_value(value) is css._INVALID


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("declarations", "visible"), [
    ("background:currentcolor", False), ("background-color:currentcolor", False),
    ("color:white;background:white;background-color:currentcolor", False),
    ("color:white;background:white;background-color:canvas", True),
    ("color:navy;background-color:-webkit-link", True),
    ("font:14px PT Serif", True), ("font:oblique 0 Arial", False),
    ("opacity:-webkit-calc(1 - 1)", False), ("opacity:round(.8)", True),
    ("scale:sign(1em - 16px)", False), ("scale:calc(1vw / 1vw)", True),
    ("font-size:clamp(none,1px,3px)", False),
    ("color:color(display-p3-linear 1 1 1);background:white", False),
    ("background:linear-gradient(red,blue);color:white", True),
])
def test_declarations_at_both_sources(sheet, declarations, visible):
    markup = (f"<style>p{{{declarations}}}</style><p>Sample</p>" if sheet
              else f'<p style="{declarations}">Sample</p>')
    result = css.strip_hidden_html(markup + "<aside>Control</aside>", css.HiddenTextStats())
    assert ("Sample" in result) is visible
    assert "Control" in result


@pytest.mark.parametrize("tag", ["div", "p", "body", "table", "thead", "tbody", "tfoot", "tr", "td", "th"])
def test_bgcolor_presentation_hint(tag):
    parts = ["body", "table", "tbody", "tr", "td"]
    if tag in ("thead", "tfoot"):
        parts[2] = tag
    elif tag == "th":
        parts[-1] = tag
    elif tag in ("div", "p"):
        parts.append(tag)
    markup = "".join("<" + t + (' bgcolor="white"' if t == tag else "") +
                     (' style="color:white;background:navy"' if t == "body" and tag != "body" else
                      ' style="color:white"' if t == "body" else "") + ">" for t in parts)
    result = css.strip_hidden_html(markup + "Sample" + "".join(f"</{t}>" for t in reversed(parts)), css.HiddenTextStats())
    assert ("Sample" in result) is (tag in ("div", "p"))


def test_currentcolor_background_uses_own_color_for_children():
    html = '<div style="background:white;color:white"><p style="background:currentcolor">Sample</p><p style="color:navy">Control</p></div>'
    result = css.strip_hidden_html(html, css.HiddenTextStats())
    assert "Sample" not in result
    assert "Control" in result


@pytest.mark.parametrize(("prop", "value"), [
    ("color", "rgb(from navy r g b)"), ("color", "color-mix(in srgb,red,blue)"),
    ("color", "light-dark(red,blue)"), ("background-image", "linear-gradient(navy,teal)"),
    ("background-image", "image-set(url(photo) 1x)"),
    ("background-image", "-webkit-cross-fade(url(a),url(b),.3)"),
    ("width", "calc(1em + 2px)"), ("width", "min(2em,40px)"),
    ("width", "max(1em,5px)"), ("width", "clamp(2em,50px,10em)"),
    ("width", "round(10px,4px)"), ("width", "hypot(3px,4px)"),
    ("clip-path", "circle(2em at center)"), ("transform", "rotate(calc(30deg + 2deg))"),
])
def test_shared_values_in_overlapping_sheet_rules(prop, value, monkeypatch):
    from time import perf_counter

    parsed = []
    original = css._parsed_properties

    def record(name, text):
        parsed.append((name, text))
        return original(name, text)

    monkeypatch.setattr(css, "_parsed_properties", record)
    tree = parse_html(f"<style>p{{{prop}:{value}}}.note{{color:navy}}</style>" + "".join(
        f'<p class="{"note" if i % 2 else "row"}" style="margin:{i}px">Index</p>' for i in range(100)))
    start = perf_counter()
    css.strip_hidden_from_tree(tree, css.HiddenTextStats())
    assert parsed.count((prop, value)) == 1
    assert perf_counter() - start < 1


@pytest.mark.parametrize("space", ["\u00a0", "\u2003", "\v"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_css_whitespace_in_size(space, side):
    value = space + "14px" if side == "before" else "14px" + space
    assert css._parse_style("font-size:" + value) == css._parse_style("")


def test_vendor_position_keyword():
    assert css._position_value("-webkit-sticky") is css._INVALID


def test_system_foreground_over_symbolic_background():
    html = '<div style="background:currentcolor"><p style="color:canvastext">Sample</p></div>'
    assert "Sample" in css.strip_hidden_html(html, css.HiddenTextStats())


def _shown(declarations, sheet):
    markup = (f"<style>p{{{declarations}}}</style><p>Sample</p>" if sheet
              else f'<p style="{declarations}">Sample</p>')
    result = css.strip_hidden_html(markup + "<aside>Control</aside>", css.HiddenTextStats())
    assert "Control" in result
    return "Sample" in result


def _escaped(word):
    """Every spelling of word with one letter written as an escape, in either case."""
    for index, letter in enumerate(word):
        for code in {ord(letter.lower()), ord(letter.upper())}:
            yield f"{word[:index]}\\{code:x} {word[index + 1:]}"
            yield f"{word[:index]}\\{code:06X} {word[index + 1:]}"


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize("declaration", [
    "display:none", "visibility:hidden", "opacity:0", "font-size:0", "font-size:0px",
    "text-indent:-9999px", "color:transparent", "clip-path:inset(50%)",
])
def test_letter_case_and_escapes_do_not_change_a_declaration(declaration, sheet):
    prop, value = declaration.split(":")
    rest = ";overflow:hidden;white-space:nowrap" if prop == "text-indent" else ""
    assert not _shown(declaration + rest, sheet)
    assert not _shown(declaration.upper() + rest, sheet)
    word = "px" if value.endswith("px") else value if value.isalpha() else ""
    for name in _escaped(prop):
        assert not _shown(f"{name}:{value}{rest}", sheet), name
    for text in _escaped(word):
        assert not _shown(f"{prop}:{value.removesuffix(word)}{text}{rest}", sheet), text


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("declarations", "shown"), [
    ("overflow:hidden;max-width:0;max-width:-webkit-calc(15px)", True),
    ("overflow:hidden;height:0;height:-webkit-calc(15px)", True),
    ("overflow:hidden;height:-webkit-calc(0px)", False),
    ("overflow:hidden;width:-webkit-calc(1px - 1px)", False),
    ("overflow:hidden;height:0;height:-webkit-fill-available", True),
    ("overflow:hidden;height:0;height:-webkit-contents", False),
])
def test_vendor_values_of_a_box_size(declarations, shown, sheet):
    assert _shown(declarations, sheet) is shown


def _nested(prefix, suffix, depth, filler, leaf):
    return prefix * depth + filler * (19_000 // len(filler)) + leaf + suffix * depth


@pytest.mark.parametrize("depth", [1, 31, 200])
@pytest.mark.parametrize(("prop", "prefix", "suffix", "leaf"), [
    ("color", "rgb(from ", " r g b)", "red"), ("color", "color-mix(in srgb, ", ", red)", "red"),
    ("color", "light-dark(", ", red)", "red"), ("background", "linear-gradient(", ", red)", "red"),
    ("background-image", "image-set(", " 1x)", "url(a)"),
    ("background-image", "cross-fade(", ", red)", "url(a)"),
    ("font-size", "calc(", ")", "1px"), ("font-size", "min(", ", 1px)", "1px"),
    ("opacity", "clamp(", ", 1, 1)", "1"), ("left", "round(", ", 1px)", "1px"),
    ("text-indent", "hypot(", ", 1px)", "1px"), ("clip-path", "circle(", ")", "1px"),
    ("clip-path", "polygon(", " 1px)", "1px"), ("transform", "scale(", ")", "1"),
])
def test_long_nested_value_matched_by_many_elements(prop, prefix, suffix, leaf, depth):
    from time import perf_counter

    rows = "".join(f'<i style="margin:{n}px">Index</i>' for n in range(100))
    for filler in ("1px, ", "red 1%, ", "1px + "):
        value = _nested(prefix, suffix, depth, filler, leaf)
        start = perf_counter()
        css.strip_hidden_html(f"<style>i{{{prop}:{value}}}</style>{rows}<p>Control</p>", css.HiddenTextStats())
        assert perf_counter() - start < 2


def test_nested_value_matched_by_thousands_of_elements():
    from time import perf_counter

    value = "rgb(from " * 31 + "red" + " r g b)" * 31
    rows = "".join(f'<i style="margin:{n}px">Index</i>' for n in range(3000))
    start = perf_counter()
    result = css.strip_hidden_html(f"<style>i{{color:{value}}}</style>{rows}", css.HiddenTextStats())
    assert result.count("Index") == 3000
    assert perf_counter() - start < 3


KELVIN = "\u212a"  # lower() turns the Kelvin sign into an ASCII "k"
LONG_S = "\u017f"  # and re.IGNORECASE matches this against an ASCII "s"


def _keeps(markup):
    result = css.strip_hidden_html(markup + "<aside>Control</aside>", css.HiddenTextStats())
    assert "Control" in result
    return "Sample" in result


@pytest.mark.parametrize(("markup", "kept"), [
    # Only ASCII letters have a case in CSS, and only ASCII characters are white space.
    ('<p style="display:none;display:bloc&#x212A;">Sample</p>', False),
    ('<p style="display:none;display:bloc\\212A">Sample</p>', False),
    (f'<p style="display:none;display:bloc{KELVIN}">Sample</p>', False),
    ('<p style="color:#fff;background:#fff;bac&#x212A;ground:#000">Sample</p>', False),
    ('<p style="color:#fff;background:#fff;bac\\212A ground:#000">Sample</p>', False),
    ('<p style="color:transparent;color:color-mix(in\u00a0srgb, red, blue)">Sample</p>', False),
    ('<p style="color:transparent;color:color-mix(in  srgb, red, blue)">Sample</p>', True),
    ('<p style="display:none;display:var(\u00a0--x)">Sample</p>', False),
    ('<p style="display:none;display:var( --x)">Sample</p>', True),
    ("<style>@media\u00a0screen{.x{display:none}}</style><p class=x>Sample</p>", True),
    (f"<style>@media {LONG_S}creen{{.x{{display:none}}}}</style><p class=x>Sample</p>", True),
    ("<style>@media ONLY \t screen{.x{display:none}}</style><p class=x>Sample</p>", False),
])
def test_only_ascii_letters_and_white_space_count(markup, kept):
    assert _keeps(markup) is kept


@pytest.mark.parametrize(("value", "kept"), [
    ("inset(50% round 5px)", False), ("inset(50%\tround 5px)", False), ("inset(calc(50%)round 5px)", False),
    ("inset(0 50%)", False), ("inset(10%\tround 5px)", True), ("inset(50% 0 0 0)", True), ("inset(50%\tround)", True),
])
def test_rounded_inset(value, kept):
    assert _shown(f"clip-path:{value}", False) is kept


@pytest.mark.parametrize(("declarations", "kept"), [
    ("background:#fff;background-image:initial", False), ("background:#fff;background-image:none, none", False),
    ("background:url(x) #fff;background-image:none", False), ("background:url(x) #fff", True),
    ("background:light-dark(#fff, #fff);background-color:#fff", False),
    ("background:light-dark(url(x), url(y));background-color:#fff", True),
    ("background:#fff;background-image:none, url(x)", True), ("background:linear-gradient(red, blue), #fff", True),
])
def test_background_without_an_image(declarations, kept):
    assert _shown(f"color:#fff;{declarations}", False) is kept


@pytest.mark.parametrize(("markup", "kept"), [
    ('<div style="background:#fff"><div style="color:transparent;background:currentcolor">'
     '<b style="color:#fff">Sample</b></div></div>', False),
    ('<div style="color:transparent;background-color:currentcolor"><b style="color:#000">Sample</b></div>', True),
    ('<div style="background:#036;color:rgba(255,255,255,.1);background-color:currentcolor">'
     '<b style="color:#fff">Sample</b></div>', True),
    ('<p style="color:rgba(0,0,0,.6);background-color:currentcolor">Sample</p>', True),
    ('<p style="color:#036;background-color:currentcolor">Sample</p>', False),
])
def test_currentcolor_background_keeps_the_alpha_of_the_text_color(markup, kept):
    assert _keeps(markup) is kept


@pytest.mark.parametrize(("markup", "kept"), [
    # A size relative to a parent whose own size is known, or is the default.
    ('<p style="font-size:calc(1em - 16px)">Sample</p>', False),
    ('<div style="font-size:20px"><p style="font-size:calc(1em - 16px)">Sample</p></div>', True),
    ('<div style="font-size:20px"><p style="font-size:calc(100% - 19px)">Sample</p></div>', False),
    ('<div style="font-size:20px"><b style="font-size:calc(1em - 10px)"><i style="font-size:calc(1em - 9px)">'
     "Sample</i></b></div>", False),
    ('<div style="font-size:20px"><b style="font-size:calc(1em - 5px)"><i style="font-size:calc(1em - 9px)">'
     "Sample</i></b></div>", True),
    ('<h1><b style="font-size:3px"><i style="font-size:calc(1em - 2px)">Sample</i></b></h1>', False),
    ('<b style="font-size:larger"><i style="font-size:calc(1em - 14px)">Sample</i></b>', True),
    ('<b style="font-size:smaller"><i style="font-size:calc(1em - 12px)">Sample</i></b>', False),
    ('<div style="font-size:0"><b style="font-size:larger">Sample</b></div>', False),
    # A parent size that is not computed: only text that is tiny under any common size is hidden.
    ('<h1><b style="font-size:calc(1em - 14px)">Sample</b></h1>', True),
    ('<div style="font-size:x-large"><b style="font-size:calc(1em - 14px)">Sample</b></div>', True),
    ('<font size="7"><b style="font-size:calc(1em - 15px)">Sample</b></font>', True),
    ('<h1><b style="font-size:calc(1em - 99px)">Sample</b></h1>', False),
    ('<small><b style="font-size:calc(0em + 1px)">Sample</b></small>', False),
    # Values without a finite result, and invalid ones, which leave the earlier size.
    ('<p style="font-size:min(1em * 0 + 1px, 1e400px)">Sample</p>', False),
    ('<p style="font-size:min(2em, rem(1px, 0px))">Sample</p>', False),
    ('<p style="font-size:calc(1em + infinity * 1px)">Sample</p>', True),
    ('<p style="font-size:calc((1em + infinity * 1px) - infinity * 1px)">Sample</p>', False),
    ('<p style="font-size:0;font-size:calc(1em + 1)">Sample</p>', False),
])
def test_font_size_relative_to_the_parent(markup, kept):
    assert _keeps(markup) is kept


@pytest.mark.parametrize("term", ["1px", "1em", "hypot(1e-600px,1e-600px)"])
def test_long_font_size_under_parents_of_different_sizes(term):
    from time import perf_counter

    value = "1em + " + f"{term} + " * (19_000 // (len(term) + 3)) + "1px"
    rows = "".join(f'<b style="font-size:{10 + n / 1000}px"><i>Index</i></b>' for n in range(100))
    start = perf_counter()
    result = css.strip_hidden_html(f"<style>i{{font-size:calc({value})}}</style>{rows}", css.HiddenTextStats())
    assert result.count("Index") == 100
    assert perf_counter() - start < 1


def test_time_for_an_image_value_does_not_grow_with_its_nesting():
    from time import perf_counter

    seconds = {}
    for depth in (1, 31, 5_000):
        value = "-webkit-cross-fade(" * depth + "x " * 100_000 + ",url(x),50%)" * depth
        start = perf_counter()
        assert _shown(f"background:{value};color:#fff", False)
        seconds[depth] = perf_counter() - start
    assert max(seconds.values()) < 4 * seconds[1] + 0.5


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("declarations", "kept"), [
    (f"color:#fff;background:#fff;background:blac{KELVIN}", False),
    (f"color:#fff;background:#fff;background:-web{KELVIN}it-linear-gradient(red,blue)", False),
    (f"color:#fff;background:#fff;background:{KELVIN}haki url(x)", False),
    (f"font-size:0;font:-web{KELVIN}it-xxx-large serif", False),
    (f"font:0 a;font:14px -web{KELVIN}it-body b", True),
    ("color:#fff;background:#fff;background:BLACK", True), ("font-size:0;font:-WEBKIT-XXX-LARGE serif", True),
    ("font:0 a;font:14px -WEBKIT-body b", False),
])
def test_only_ascii_letters_have_a_case_in_a_shorthand(declarations, kept, sheet):
    assert _shown(declarations, sheet) is kept
    assert _shown(declarations.replace(KELVIN, "\\212A "), sheet) is kept
    if not sheet:
        assert _shown(declarations.replace(KELVIN, "&#x212A;"), sheet) is kept


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("declarations", "kept"), [
    ("clip-path:inset(50%round 5px)", False), ("clip-path:inset(50%50%)", False), ("clip-path:inset(0%50%)", False),
    ("clip-path:inset(0%calc(50%))", False), ("clip-path:inset(0+50%)", False), ("clip-path:inset(50% round+5px)", False),
    ("clip-path:inset(0%40%)", True), ("clip-path:inset(0-0px 50%)", True), ("clip-path:inset(50%round)", True),
    ("font:0%serif", False), ("font:0'x'", False), ("font:italic 0'x'", False), ("font:0/0'x'", False),
    ("font-size:0;font:14px'x'", True), ("font-size:0;font:14px/20px'x'", True), ("font-size:0;font:14px'x'serif", False),
    ("background:#fff;color:rgb(100%100%100%)", False), ("background:#fff;color:#fff;color:rgb(0%0%0%)", True),
    ("background:#fff;color:hsl(0 0%100%)", False), ("color:transparent;color:color-mix(in srgb,50%red,blue)", True),
    ("color:transparent;color:color-mix(in srgb,red,rgb(0 0 0)0%)", True),
    ("color:transparent;color:rgb(from rgb(0 0 0)r g b)", True),
])
def test_component_ends_with_its_token(declarations, kept, sheet):
    assert _shown(declarations, sheet) is kept


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("value", "kept"), [
    ("#003366 url(https://x.test/a.png)no-repeat", True), ("url(x)#000", True), ("#000 url(x)0 0/cover", True),
    ("#000 50%50%", True), ("#000 50%url(x)", True), ("url(x) 0 0#000", True), ("#000 0+0", True), ("#000 0-5px", True),
    ("linear-gradient(red 0%50%,blue)", True), ("#fff 50%50%", False),
    # One dimension with the unit "px-5px", and one hash.
    ("#000 0px-5px", False), ("#000url(x)", False),
])
def test_background_component_ends_with_its_token(value, kept, sheet):
    style = f"background:{value};color:#ffffff"
    cell = "<td class=x>" if sheet else f'<td style="{style}">'
    rules = f"<style>.x{{{style}}}</style>" if sheet else ""
    assert _keeps(f'{rules}<table bgcolor="#ffffff"><tr>{cell}Sample</td></tr></table>') is kept


@pytest.mark.parametrize(("markup", "kept"), [
    ('<p style="color:color-mix(in srgb, #000 60%, transparent);background-color:currentcolor">Sample</p>', True),
    ('<p style="color:rgb(from #000 r g b / .6);background-color:currentcolor">Sample</p>', True),
    ('<p style="color:color-mix(in srgb, #000 60%, transparent);background:currentcolor">Sample</p>', True),
    ('<div style="color:color-mix(in srgb, #000 60%, transparent)"><p style="background-color:currentcolor">Sample</p></div>', True),
    # Without a text colour, or with the initial one, the text has the colour of the background.
    ('<p style="background-color:currentcolor">Sample</p>', False),
    ('<p style="color:initial;background-color:currentcolor">Sample</p>', False),
    ('<div style="color:color-mix(in srgb, #000 60%, transparent)"><p style="color:initial;background-color:currentcolor">'
     "Sample</p></div>", False),
])
def test_currentcolor_background_under_a_text_color_that_is_not_computed(markup, kept):
    assert _keeps(markup) is kept


@pytest.mark.parametrize("sheet", [False, True], ids=["inline", "sheet"])
@pytest.mark.parametrize(("declarations", "kept"), [
    # 31 and 33 operands and operations; the limit is 32.
    (f"font-size:calc((1em + 1px){'*1' * 12}*0)", False), (f"font-size:calc((1em + 1px){'*1' * 13}*0)", True),
    (f"font:calc((1em + 1px){'*1' * 12}*0) serif", False), (f"font:calc((1em + 1px){'*1' * 13}*0) serif", True),
    # A size that does not depend on the parent has no limit.
    (f"font-size:calc((1rem + 1px){'*1' * 90}*0)", False),
    # A longer value is still checked: a valid one replaces the earlier size, an invalid one does not.
    (f"font-size:0;font-size:calc((1em + 1px){'*1' * 90})", True),
    (f"font-size:0;font-size:calc((1em + 1px){'*1' * 90} + 1)", False),
])
def test_font_size_relative_to_the_parent_has_a_limited_number_of_steps(declarations, kept, sheet):
    assert _shown(declarations, sheet) is kept


@pytest.mark.parametrize("value", [
    "calc((1em + 1px)" + "*1" * 9_500 + ")", "calc(1em + 1px" + "*sign(1em + 1px)" * 1_200 + ")",
    "calc(1px + " + "mod(1em,3px) + " * 1_250 + "1px)",
], ids=["product", "sign", "mod"])
def test_time_for_a_font_size_does_not_grow_with_the_number_of_uncertain_parents(value):
    from time import perf_counter

    def seconds(step):
        rows = "".join(f'<b style="font-size:{10 + n * step}px"><small><i>Index</i></small></b>' for n in range(100))
        start = perf_counter()
        result = css.strip_hidden_html(f"<style>i{{font-size:{value}}}</style>{rows}", css.HiddenTextStats())
        assert result.count("Index") == 100
        return perf_counter() - start

    # One parent size against 100 of them.
    assert min(seconds(0.001) for _ in range(2)) < 2 * min(seconds(0) for _ in range(2)) + 0.1


@pytest.mark.parametrize("tag", ["</\u017ftyle>", "</style\u00a0>", "</style\v>", "</style\u2003>"])
def test_only_ascii_letters_and_html_white_space_close_a_sheet(tag):
    markup = f"<style>a{{}}{tag}{{}}.x{{displ\\61 y:none}}</style><p class=x>Sample</p>"
    assert not _keeps(markup)
    assert _keeps(markup.replace(tag, "</STYLE\n>"))  # the rule is text after the sheet
