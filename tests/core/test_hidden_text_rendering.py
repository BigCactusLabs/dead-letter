"""Rendering and cascade cases for issue 403."""

from email.message import EmailMessage

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.hidden_text import (
    HiddenTextStats,
    may_contain_hidden_html,
    strip_hidden_html,
)
from tests.timing import reference_seconds


def check(fragment, visible, *, precheck=False):
    html = "<p>Sibling</p>" + fragment
    if precheck or not visible:
        assert may_contain_hidden_html(html)
    result = strip_hidden_html(html, HiddenTextStats())
    assert "Sibling" in result
    assert ("Sample" in result) == visible


@pytest.mark.parametrize(
    "tag",
    ["dialog", "datalist", "noembed", "noframes", "rp", "iframe"],
)
def test_nonrendered_content(tag):
    check(f"<{tag}>Sample</{tag}>", False)


@pytest.mark.parametrize(
    "tag", ["dialog open", "details", "details open", "rt", "ruby", "audio", "video"]
)
def test_reader_visible_content(tag):
    check(f"<{tag}>Sample</{tag.split()[0]}>", True)


@pytest.mark.parametrize(
    ("sheet", "inline", "visible"),
    [
        ("@LaYeR x {.x{display:none}}", "", False),
        ("@layer {.x{display:none}}", "", False),
        ("@layer a {@layer b {.x{display:none}}}", "", False),
        (
            "@layer a,b; @layer b {.x{display:block}} @layer a {#x{display:none}}",
            "",
            True,
        ),
        (
            "@layer a,b; @layer b {#x{display:block!important}} @layer a {.x{display:none!important}}",
            "",
            False,
        ),
        (".x{display:block} @layer a {#x{display:none}}", "", True),
        (
            ".x{display:block!important} @layer a {.x{display:none!important}}",
            "",
            False,
        ),
        ("@layer a {#x{display:none}}", "display:block", True),
        ("@layer a {.x{display:none!important}}", "display:block!important", True),
        ("@layer a {@layer b {#x{display:none}} .x{display:block}}", "", True),
        ("@media NoT  PrInT {.x{display:none}}", "", False),
        ("@media not print and (color) {.x{display:none}}", "", True),
        ("@media not screen {.x{display:none}}", "", True),
    ],
)
def test_sheet_order(sheet, inline, visible):
    check(
        f'<style>{sheet}</style><p id=x class=x style="{inline}">Sample</p>',
        visible,
    )


@pytest.mark.parametrize(
    ("style", "visible"),
    [
        ("position:absolute;inset:0 auto 0 -1000px", False),
        ("position:absolute;inset-inline-start:-1000px", False),
        ("position:fixed;inset-block-start:-1000px", False),
        ("position:relative;INSET-INLINE:-1000px auto", False),
        ("position:relative;inset-block:-1000px auto", False),
        ("position:relative;inset-block:-1000px;top:1px", True),
        (
            "position:relative;left:0!important;inset:-1000px auto auto -1200px;top:0",
            True,
        ),
        ("position:absolute;left:calc((-200px - 200px) * 6 / 2 + 200px)", False),
        ("position:relative;left:calc(-2000px + 10%)", True),
        ("position:relative;left:calc(-2000px + var(--len))", True),
        ("position:relative;left:calc(-2000px + env(foo))", True),
        ("position:relative;left:calc(-2000px + 1vw)", True),
        ("margin:0 -9999px;padding:0 9999px", True),
        ("-WEBKIT-text-fill-color:transparent", False),
        ("-webkit-text-fill-color:white;color:black;background:white", False),
        ("-webkit-text-fill-color:transparent;-webkit-background-clip:text", False),
        ("-webkit-text-fill-color:transparent;background-clip:text", False),
        ("filter:blur(1px) Opacity(20%) opacity(.25)", False),
        ("filter:opacity(51%);opacity:.1", True),
        ("content-visibility:HIDDEN", False),
        ("content-visibility:visible", True),
        ("content-visibility:auto", True),
        ("display:contents;content-visibility:hidden", True),
        ("zoom:5%", False),
        ("zoom:.051", True),
        ("transform:scale(.05)", False),
        ("transform:scaleX(-.051)", True),
        ("transform:scaleY(.06)", True),
        ("scale:6%", True),
        ("transform:matrix(0,0,0,1,0,0)", False),
        ("transform:matrix(0,1,-1,0,0,0)", True),
        ("transform:matrix(.05,0,0,1,0,0)", False),
        ("transform:matrix3d(1,0,0,0,0,0,0,0,0,0,1,0,0,0,0,1)", False),
        ("transform:rotateY(90deg)", True),
        ("clip-path:circle(0)", False),
        ("clip-path:ellipse(10px 0% at center)", False),
        ("clip-path:ellipse(1px 3px)", True),
        ("width:1px;height:.5px;overflow:clip", False),
        ("width:1px;height:2px;overflow:hidden", True),
        ("font-size:1.px", True),
        ("font-size:1px;font-size:3.px!important", False),
        ("font-size:1.5px", False),
        ("font-size:.5px", False),
        ("font-size:+1px", False),
        ("font-size:1e0px", False),
        ("display:contents;filter:opacity(0);opacity:0", True),
    ],
)
def test_inline_and_sheet_paint(style, visible):
    check(f'<div style="{style}">Sample</div>', visible)
    check(f"<style>.item{{{style}}}</style><div class=item>Sample</div>", visible)


@pytest.mark.parametrize(
    ("html", "visible"),
    [
        ("<div hidden>Sample</div>", False),
        ("<div hidden style='display:block'>Sample</div>", True),
        (
            "<style>[hidden]{display:block!important}</style><div hidden style='display:none'>Sample</div>",
            True,
        ),
        ("<div hidden=UNTIL-FOUND style='display:block'>Sample</div>", False),
        ("<div hidden=until-found style='content-visibility:auto'>Sample</div>", True),
        (
            "<div style='color:white;background:white'><a href='/'>Sample</a></div>",
            True,
        ),
        ("<div style='color:white;background:white'><mark>Sample</mark></div>", True),
        (
            "<div style='color:white;background:white'><a href='/' style='color:inherit'>Sample</a></div>",
            False,
        ),
        ("<div style='color:white;background:white'><a>Sample</a></div>", False),
        ("<div style='display:contents'><b style='opacity:0'>Sample</b></div>", False),
        ("<span style='content-visibility:hidden'>Sample</span>", True),
        ("<div style='scale:.25'><div style='zoom:.2'>Sample</div></div>", False),
        ("<div style='scale:.25'><div style='scale:.21'>Sample</div></div>", True),
        (
            "<div style='-webkit-text-fill-color:transparent'><span style='color:red'>Sample</span></div>",
            False,
        ),
        (
            "<div style='-webkit-text-fill-color:transparent'><span style='-webkit-text-fill-color:red'>Sample</span></div>",
            True,
        ),
    ],
)
def test_nested_rendering(html, visible):
    check(html, visible)


def test_parser_work_bounds():
    calc = "(" * 4000 + "-2000px" + ")" * 4000
    sheet = "@layer " + ",".join(f"a{i}" for i in range(10000)) + ";"
    sheet += "@layer a{" * 4000 + ".x{display:none}" + "}" * 4000

    def parse():
        check(
            f'<div style="position:relative;left:calc({calc})">Sample</div>',
            True,
            precheck=True,
        )
        check(f"<style>{sheet}</style><div class=x>Sample</div>", False)

    assert reference_seconds(parse, repeats=1)[1] < 2


@pytest.mark.parametrize(
    ("punctuation", "kept"),
    [("(", True), ("【 】", True), ("(((((", False), ("word", False)],
)
def test_ruby_fallback(punctuation, kept):
    html = f"<ruby>K<rp>{punctuation}</rp><rt>kan</rt><rp>)</rp></ruby>"
    assert may_contain_hidden_html(html)
    result = strip_hidden_html(html, HiddenTextStats())
    assert (punctuation in result) == kept
    assert "kan" in result and ")" in result


def test_filter_small_exponent():
    check('<div style="filter:opacity(1e-08)">Sample</div>', False)


@pytest.mark.parametrize(
    ("sheet", "inline", "visible"),
    [
        ("filter:opacity(0)!important", "filter:none", False),
        ("filter:opacity(0)", "filter:none", True),
        ("-webkit-text-fill-color:transparent!important", "color:blue", False),
        ("content-visibility:hidden!important", "content-visibility:auto", False),
        ("position:relative;inset-inline:-1000px!important", "left:0", False),
        ("position:relative;inset-block:-1000px", "top:0!important", True),
        ("scale:5%!important", "scale:1", False),
        ("zoom:.04", "zoom:normal", True),
        ("clip-path:circle(0)!important", "clip-path:none", False),
        ("height:1px;width:1px;overflow:clip", "width:10px", True),
        ("font-size:1em", "font-size:1.px!important", True),
    ],
)
def test_sheet_versus_inline(sheet, inline, visible):
    check(
        f'<style>.x{{{sheet}}}</style><div class=x style="{inline}">Sample</div>',
        visible,
    )


def test_tiny_clip_needs_sized_box():
    style = "width:1px;height:1px;overflow:hidden"
    check(f'<span style="{style}">Sample</span>', True)
    check(f'<span style="{style};display:inline-block">Sample</span>', False)
    check(f'<div style="{style};display:contents">Sample</div>', True)


def test_background_clip_aliases_share_cascade():
    check(
        '<div style="-webkit-text-fill-color:transparent;-webkit-background-clip:text;background-clip:border-box">Sample</div>',
        False,
    )
    check(
        '<div style="-webkit-text-fill-color:transparent;background-image:linear-gradient(red,blue);-webkit-background-clip:text!important;background-clip:border-box">Sample</div>',
        True,
    )


@pytest.mark.parametrize("mode", ["latest", "structured"])
def test_closed_dialog_in_quote_wrapper(tmp_path, mode):
    message = EmailMessage()
    message.set_content(
        '<div class="gmail_quote"><dialog>Hi</dialog>'
        "<dialog>On Mon, Mar 2, 2026 at 9:00 AM Bob wrote:</dialog>"
        "<blockquote>OLD HISTORY</blockquote></div>",
        subtype="html",
    )
    path = tmp_path / "quote.eml"
    path.write_bytes(bytes(message))
    result = convert(
        path, output=tmp_path / "quote.md", options=ConvertOptions(thread_mode=mode)
    )
    assert result.success
    body = result.output.read_text().split("---\n", 2)[2].strip()
    assert body == "> OLD HISTORY"
