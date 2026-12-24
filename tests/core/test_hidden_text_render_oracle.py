"""Synthetic rendering cases with reviewed visibility expectations for #403."""

import time
from email.message import EmailMessage
from statistics import median

import pytest

from dead_letter.core import convert
from dead_letter.core.hidden_text import (
    HiddenTextStats,
    _parse_style,
    _StyleReader,
    may_contain_hidden_html,
    strip_hidden_html,
)
from tests.timing import reference_seconds


@pytest.mark.parametrize(
    ("html", "visible"),
    [
        pytest.param(
            '<div style="position:relative;left:1%"><div style="position:absolute;left:-9999px">SAMPLE</div></div>',
            False,
            id="rel-pct-parent",
        ),
        pytest.param(
            '<div style="position:absolute;left:50%"><div style="position:absolute;left:-9999px">SAMPLE</div></div>',
            False,
            id="abs-pct-parent",
        ),
        pytest.param(
            '<div style="position:absolute;left:-9999px"><p style="position:relative;left:0%">SAMPLE</p></div>',
            False,
            id="off-child-0pct",
        ),
        pytest.param(
            '<div style="position:absolute;left:-9999px"><p style="position:relative;left:1%">SAMPLE</p></div>',
            False,
            id="off-child-1pct",
        ),
        pytest.param(
            '<div style="position:absolute;left:-9999px">'
            '<div style="display:contents;position:relative;left:9999px">SAMPLE</div></div>',
            False,
            id="off-contents-restore",
        ),
        pytest.param(
            '<div style="position:relative;right:9999px">SAMPLE</div>',
            True,
            id="rel-right",
        ),
        pytest.param(
            '<div style="position:absolute;right:9999px">SAMPLE</div>',
            True,
            id="abs-right",
        ),
        pytest.param(
            '<dialog style="display:block">SAMPLE</dialog>',
            True,
            id="dialog-display-block",
        ),
        pytest.param(
            '<datalist style="display:block"><option>SAMPLE</option></datalist>',
            True,
            id="datalist-display-block",
        ),
        pytest.param(
            '<ruby>K<rp style="display:inline">SAMPLE</rp><rt>k</rt></ruby>',
            True,
            id="rp-display-inline",
        ),
        pytest.param(
            '<div hidden style="display:revert">SAMPLE</div>', True, id="hidden-revert"
        ),
        pytest.param(
            '<div hidden style="display:var(--nope)">SAMPLE</div>',
            False,
            id="hidden-var",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;-webkit-background-clip:text">SAMPLE</div>',
            False,
            id="clip-text-nobg-fill",
        ),
        pytest.param(
            '<div style="color:transparent;-webkit-background-clip:text">SAMPLE</div>',
            False,
            id="clip-text-nobg-color",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;-webkit-background-clip:text;'
            'background:none">SAMPLE</div>',
            False,
            id="clip-text-reset",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;-webkit-background-clip:text;'
            'background:linear-gradient(red,blue)">SAMPLE</div>',
            False,
            id="clip-text-reset-grad",
        ),
        pytest.param(
            '<div style="color:transparent;background-color:red;-webkit-background-clip:text">SAMPLE</div>',
            # The background colour is clipped to the glyphs: visible in Chrome.
            True,
            id="clip-text-solid",
        ),
        pytest.param(
            '<div style="color:transparent;background:linear-gradient(red,blue) text">SAMPLE</div>',
            True,
            id="clip-text-shorthand",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;-webkit-text-fill-color:garbage">SAMPLE</div>',
            False,
            id="fill-garbage-after",
        ),
        pytest.param(
            '<div style="color:transparent;color:garbage">SAMPLE</div>',
            False,
            id="color-garbage-after",
        ),
        pytest.param(
            '<div style="transform:scale(calc(1)) scale(0.001)">SAMPLE</div>',
            False,
            id="scale-calc-then-small",
        ),
        pytest.param(
            '<div style="transform:scale(calc(1))"><div style="transform:scale(0.001)">SAMPLE</div></div>',
            False,
            id="scale-calc-parent",
        ),
        pytest.param(
            '<div style="transform:matrix(.7,.7,-.7,.7,0,0)"><div style="transform:scale(0.001)">SAMPLE</div></div>',
            False,
            id="scale-rotated-matrix-parent",
        ),
        pytest.param(
            '<div style="transform:matrix(.001,.001,.001,.002,0,0)">SAMPLE</div>',
            False,
            id="matrix-sheared-small",
        ),
        pytest.param(
            '<div style="transform:scale(calc(0.001))">SAMPLE</div>',
            False,
            id="scale-calc-small",
        ),
        pytest.param('<span style="zoom:0.01">SAMPLE</span>', False, id="zoom-span"),
        pytest.param('<div style="zoom:0">SAMPLE</div>', True, id="zoom-zero"),
        pytest.param('<div style="zoom:0%">SAMPLE</div>', True, id="zoom-zero-pct"),
        pytest.param(
            '<table><tr><td style="width:1px;height:1px;overflow:hidden">SAMPLE</td></tr></table>',
            True,
            id="td-1px",
        ),
        pytest.param(
            '<table style="width:1px;height:1px;overflow:hidden"><tr><td>SAMPLE</td></tr></table>',
            True,
            id="table-1px",
        ),
        pytest.param(
            '<table><tr><td style="width:0;height:0;overflow:hidden">SAMPLE</td></tr></table>',
            False,
            id="td-zero",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;overflow:hidden">'
            '<p style="position:absolute;left:20px;top:20px">SAMPLE</p></div>',
            True,
            id="div-1px-abs-child",
        ),
        pytest.param(
            "<style>@layer 😀 {.x{display:none}}</style><div class=x>SAMPLE</div>",
            False,
            id="layer-emoji",
        ),
        pytest.param(
            "<style>@layer \\66 oo {.x{display:none}}</style><div class=x>SAMPLE</div>",
            False,
            id="layer-escape",
        ),
        pytest.param(
            "<style>@l\\61yer foo {.x{display:none}}</style><div class=x>SAMPLE</div>",
            False,
            id="layer-kw-escape",
        ),
        pytest.param(
            "<style>@med\\69 a screen {.x{display:none}}</style><div class=x>SAMPLE</div>",
            False,
            id="media-kw-escape",
        ),
        pytest.param(
            "<style>@layer a{@supports (color:red){.x{display:none}}}</style><div class=x>SAMPLE</div>",
            True,
            id="layer-in-supports",
        ),
        pytest.param(
            '<div style="background:white;color:white"><a href="https://example.com/" color="white">SAMPLE</a></div>',
            True,
            id="a-color-attr",
        ),
        pytest.param(
            '<div style="background:white;color:white">'
            '<a href="https://example.com/" style="color:revert">SAMPLE</a></div>',
            True,
            id="a-color-revert",
        ),
        pytest.param(
            '<div style="clip-path:circle(0 at left 1px top 1px)">SAMPLE</div>',
            False,
            id="circle-0-pos4",
        ),
        pytest.param(
            '<div style="clip-path:circle(0) border-box">SAMPLE</div>',
            False,
            id="circle-0-box",
        ),
        pytest.param(
            '<div style="clip-path:polygon(0 0,0 0,0 0)">SAMPLE</div>',
            True,
            id="polygon-0",
        ),
        pytest.param(
            '<div style="filter:opacity(0);filter:inherit">SAMPLE</div>',
            True,
            id="filter-inherit-after",
        ),
        pytest.param(
            '<div style="filter:opacity(0);filter:revert">SAMPLE</div>',
            True,
            id="filter-revert-after",
        ),
        pytest.param(
            '<div style="content-visibility:hidden;content-visibility:revert">SAMPLE</div>',
            True,
            id="cv-revert-after",
        ),
        pytest.param(
            '<span hidden="until-found">SAMPLE</span>', True, id="until-found-span"
        ),
        pytest.param(
            '<div style="position:absolute;left:-9999px;filter:blur(0)">'
            '<p style="position:fixed;left:0;top:0">SAMPLE</p></div>',
            True,
            id="fixed-in-filter",
        ),
        pytest.param(
            '<div style="position:absolute;left:min(-9999px,0px)">SAMPLE</div>',
            # Constant math is computed: 0px visible in Chrome.
            False,
            id="offset-min",
        ),
        pytest.param(
            '<div style="position:absolute;left:calc(min(-9999px,0px))">SAMPLE</div>',
            # Constant math is computed: 0px visible in Chrome.
            False,
            id="offset-calc-min",
        ),
        pytest.param(
            '<div style="position:absolute;left:calc(-9999px + 0%)">SAMPLE</div>',
            # Constant math is computed: 0px visible in Chrome.
            False,
            id="offset-calc-0pct",
        ),
        pytest.param(
            '<div style="background:#fff;color:#fff"><a href="x" style="color:revert">SAMPLE</a></div>',
            True,
            id="link-revert",
        ),
        pytest.param(
            '<div style="background:#fff"><font color="#ffffff" style="color:bogus">SAMPLE</font></div>',
            False,
            id="font-bogus",
        ),
        pytest.param(
            '<table><tr><td bgcolor="#000000" style="background-color:bogus;color:#000">SAMPLE</td></tr></table>',
            False,
            id="td-bogusbg",
        ),
        pytest.param(
            '<table><tr><td bgcolor="#ffffff" style="background:bogus;color:#fff">SAMPLE</td></tr></table>',
            False,
            id="td-bogusbg2",
        ),
        pytest.param(
            '<body link="#ffffff" text="#ffffff" bgcolor="#ffffff"><a href="https://e.com/">SAMPLE</a></body>',
            False,
            id="body-link",
        ),
        pytest.param(
            '<body link="#ffffff" bgcolor="#ffffff"><a href="https://e.com/">SAMPLE</a></body>',
            False,
            id="body-link-only",
        ),
        pytest.param(
            '<div style="display:var(--d,block);transform:scale(0)">SAMPLE</div>',
            False,
            id="disp-var-fallback-scale",
        ),
        pytest.param(
            '<div hidden style="display:var(--d,none)">SAMPLE</div>',
            False,
            id="hidden-var-none",
        ),
        pytest.param('<span hidden="until-found">SAMPLE</span>', True, id="uf-span"),
        pytest.param(
            '<div hidden="until-found" style="display:inline">SAMPLE</div>',
            True,
            id="uf-inline",
        ),
        pytest.param(
            '<div hidden="until-found" style="display:contents">SAMPLE</div>',
            True,
            id="uf-contents",
        ),
        pytest.param(
            '<table><tr hidden="until-found"><td>SAMPLE</td></tr></table>',
            True,
            id="uf-tr",
        ),
        pytest.param(
            '<table style="content-visibility:hidden"><tr><td>SAMPLE</td></tr></table>',
            True,
            id="cv-table",
        ),
        pytest.param(
            '<div style="display:inline-table;content-visibility:hidden">SAMPLE</div>',
            True,
            id="cv-inltable",
        ),
        pytest.param(
            '<div style="display:table;content-visibility:hidden">SAMPLE</div>',
            True,
            id="cv-disptable",
        ),
        pytest.param(
            '<div style="filter:bogus(1) opacity(0)">SAMPLE</div>',
            True,
            id="filt-bogusfn",
        ),
        pytest.param(
            '<div style="filter:opacity(0);filter:bogus(1)">SAMPLE</div>',
            False,
            id="filt-then-bogus",
        ),
        pytest.param(
            '<div style="filter:opacity(0);filter:alpha(opacity=100)">SAMPLE</div>',
            False,
            id="filt-then-alpha",
        ),
        pytest.param(
            '<div style="filter:opacity(-1)">SAMPLE</div>', True, id="filt-neg"
        ),
        pytest.param(
            '<div style="-webkit-filter:opacity(0)">SAMPLE</div>',
            False,
            id="filt-webkit",
        ),
        pytest.param(
            '<div style="filter:blur(red) opacity(0)">SAMPLE</div>',
            True,
            id="filt-badblur",
        ),
        pytest.param(
            '<div style="transform:matrix3d(1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,100)">SAMPLE</div>',
            False,
            id="m3d-w-big",
        ),
        pytest.param(
            '<div style="transform:matrix3d(0.01,0,0,0,0,0.01,0,0,0,0,1,0,0,0,0,0.01)">SAMPLE</div>',
            True,
            id="m3d-w-comp",
        ),
        pytest.param(
            '<div style="transform-origin:0 0;transform:scaleX(0.2) rotate(90deg) scaleX(0.2)">SAMPLE</div>',
            True,
            id="scale-rot-scale",
        ),
        pytest.param(
            '<div style="transform:scale(0e99999999999999999999)">SAMPLE</div>',
            False,
            id="scale-hugeexp0",
        ),
        pytest.param(
            '<div style="transform:scale(1e-99999999999999999999)">SAMPLE</div>',
            False,
            id="scale-hugenegexp",
        ),
        pytest.param(
            '<div style="scale:0e9999999999999999999999">SAMPLE</div>',
            False,
            id="scale-0big",
        ),
        pytest.param(
            '<div style="transform:scale(0.01)">'
            '<div style="transform:scale(1e-99999999999999999999)">SAMPLE</div></div>',
            False,
            id="scale-hugeexp-child",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;min-width:300px;min-height:50px;overflow:hidden">SAMPLE</div>',
            True,
            id="clip1-min",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;padding:40px 200px 40px 10px;overflow:hidden">SAMPLE</div>',
            True,
            id="clip1-pad",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;overflow:hidden">'
            '<div style="position:absolute;left:10px;top:80px">SAMPLE</div></div>',
            True,
            id="clip1-abs",
        ),
        pytest.param(
            '<div style="width:0;height:0;overflow:hidden">'
            '<div style="position:absolute;left:10px;top:80px">SAMPLE</div></div>',
            # An absolute child escapes a clip that is not its containing block: visible in Chrome.
            True,
            id="clip0-abs",
        ),
        pytest.param(
            '<div style="width:0;height:0;min-width:300px;min-height:50px;overflow:hidden">SAMPLE</div>',
            # The minimum sizes open the box: visible in Chrome.
            True,
            id="clip0-min",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;-webkit-text-stroke:1px #000;font-size:40px">SAMPLE</div>',
            True,
            id="stroke",
        ),
        pytest.param(
            '<div style="color:transparent;-webkit-text-stroke:1px #000;font-size:40px">SAMPLE</div>',
            # A stroke also outlines text made transparent with color: visible in Chrome.
            True,
            id="stroke-color",
        ),
        pytest.param(
            '<div style="background:linear-gradient(red,blue);background-clip:text;color:transparent">'
            '<div style="background:#fff">SAMPLE</div></div>',
            False,
            id="grad-childbg",
        ),
        pytest.param(
            '<div style="background-image:linear-gradient(red,blue),linear-gradient(red,blue);'
            'background-clip:text,text;-webkit-text-fill-color:transparent">SAMPLE</div>',
            True,
            id="grad-list",
        ),
        pytest.param(
            '<div style="background-color:#000;color:#000;-webkit-background-clip:text">SAMPLE</div>',
            # The colour is clipped to the glyphs, so nothing matches it behind them: visible in Chrome.
            True,
            id="grad-solid",
        ),
        pytest.param(
            '<style>@layer a{.x{display:none}} .x{display:revert-layer}</style><div class="x">SAMPLE</div>',
            False,
            id="layer-revertlayer",
        ),
        pytest.param(
            '<style>.x{display:none}</style><div class="x" style="display:revert-layer">SAMPLE</div>',
            False,
            id="inline-revertlayer",
        ),
        pytest.param(
            '<div style="clip-path:circle(0 at center left)">SAMPLE</div>',
            False,
            id="circle-centerleft",
        ),
        pytest.param(
            '<div style="position:absolute;inset:-9999px;margin:auto;width:200px;height:50px">SAMPLE</div>',
            False,
            id="inset-automargin",
        ),
        pytest.param(
            '<div style="position:absolute;left:-9999px;right:-9999px;margin:auto;width:200px">SAMPLE</div>',
            False,
            id="left-automargin",
        ),
        pytest.param(
            '<div style="position:absolute;left:-webkit-calc(-10000px)">SAMPLE</div>',
            # Constant math is computed: 0px visible in Chrome.
            False,
            id="wkcalc",
        ),
        pytest.param(
            '<div style="position:relative;left:-2000px"><div style="position:fixed">SAMPLE</div></div>',
            # Without offsets a fixed box keeps its static, off-screen position: 0px visible in Chrome.
            False,
            id="fixed-static-in-rel",
        ),
        pytest.param(
            '<div style="position:absolute;left:-2000px"><div style="position:fixed">SAMPLE</div></div>',
            # Without offsets a fixed box keeps its static, off-screen position: 0px visible in Chrome.
            False,
            id="fixed-static-in-abs",
        ),
        pytest.param(
            '<div style="position:relative;left:-5000px;filter:blur(0px)">'
            '<div style="position:fixed;left:10px;top:10px">SAMPLE</div></div>',
            True,
            id="fixed-filter-cb",
        ),
        pytest.param(
            '<ruby>K<rp>(<img alt="SAMPLE" title="SAMPLE">)</rp><rt>kan</rt></ruby>',
            False,
            id="rp-img",
        ),
        pytest.param(
            '<ruby>K<rp><a href="https://e.com/SAMPLE">(</a></rp><rt>kan</rt></ruby>',
            False,
            id="rp-a",
        ),
        pytest.param(
            '<div style="height:0e0px;overflow:hidden">SAMPLE</div>', # 0e0px is a zero length: 0px visible in Chrome.
 False, id="h-0e0"
        ),
        pytest.param("<div popover>SAMPLE</div>", True, id="popover"),
        pytest.param("<canvas>SAMPLE</canvas>", True, id="canvas"),
        pytest.param('<meter value="1">SAMPLE</meter>', True, id="meter"),
        pytest.param(
            '<div style="height:1300px;margin-top:0">x</div><div style="position:relative;top:-1200px">SAMPLE</div>',
            False,
            id="rel-down",
        ),
        pytest.param(
            '<style>@supports (display:block){@layer b,a;}</style>'
            '<style>@layer a{.x{display:none}}@layer b{.x{display:block}}</style><div class="x">SAMPLE</div>',
            True,
            id="lay-supports",
        ),
        pytest.param(
            '<style>@media (min-width:1px){@layer b{.x{color:red}}}@layer a{.x{display:none}}@layer '
            'b{.x{display:block}}</style><div class="x">SAMPLE</div>',
            True,
            id="lay-minwidth",
        ),
        pytest.param(
            '<style>@import url("x.css") layer(b);@layer a{.x{display:none}}@layer '
            'b{.x{display:block}}</style><div class="x">SAMPLE</div>',
            True,
            id="lay-import",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent"><mark>SAMPLE</mark></div>',
            False,
            id="fill-mark",
        ),
        pytest.param(
            '<div style="background:#fff;color:#fff"><a href="x"><font color="#ffffff">SAMPLE</font></a></div>',
            False,
            id="link-in",
        ),
        pytest.param(
            '<div style="opacity:.2"><div style="display:contents;opacity:inherit">'
            '<div style="opacity:inherit">SAMPLE</div></div></div>',
            False,
            id="op-inh-contents",
        ),
        pytest.param(
            '<div style="opacity:.2"><span style="filter:opacity(20%)">SAMPLE</span></div>',
            False,
            id="op-filter-comp",
        ),
        pytest.param(
            '<div style="transform:scale(.05);transform-origin:0 0;font-size:400px">SAMPLE</div>',
            # 400px text at .05 is 20px: visible in Chrome.
            True,
            id="scale-font",
        ),
        pytest.param(
            '<div style="zoom:.05;font-size:400px">SAMPLE</div>', # 400px text at .05 is 20px: visible in Chrome.
 True, id="zoom-font"
        ),
        pytest.param(
            '<div style="transform:scale(.25);transform-origin:0 0">'
            '<div style="position:relative;left:-1200px;width:3000px;text-align:right;'
            'font-size:60px">SAMPLE</div></div>',
            False,
            id="off-scale",
        ),
        pytest.param(
            '<div style="position:relative;left:-1200px;width:2000px;text-align:right">SAMPLE</div>',
            False,
            id="rel-wide",
        ),
        pytest.param(
            '<div style="position:relative;left:-1000px;padding-left:1000px">SAMPLE</div>',
            # The padding moves the content back on screen: visible in Chrome.
            True,
            id="rel-padding",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;overflow:hidden;position:relative">'
            '<span style="position:fixed;left:9px;top:70px">SAMPLE</span></div>',
            True,
            id="dim-img-rel",
        ),
        pytest.param(
            '<table><tr style="width:1px;height:1px;overflow:hidden"><td>SAMPLE</td></tr></table>',
            True,
            id="clip1-tr",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;height:bogus;overflow:hidden">SAMPLE</div>',
            False,
            id="clip1-badlast",
        ),
        pytest.param(
            '<body link="#ffffff" text="#ffffff" bgcolor="#ffffff"><p><a href="https://e.com/">SAMPLE</a></p></body>',
            False,
            id="font-in-body-link",
        ),
        pytest.param(
            '<table><tr><td bgcolor="#ffffff" style="background-color:;color:#fff">SAMPLE</td></tr></table>',
            False,
            id="td-bg-img",
        ),
        pytest.param(
            '<table><tr><td bgcolor="#ffffff" style="background:;color:#fff">SAMPLE</td></tr></table>',
            False,
            id="td-bg-empty",
        ),
        pytest.param(
            '<table><tr><td bgcolor="#ffffff" style="background-color:revert;color:#fff">SAMPLE</td></tr></table>',
            False,
            id="td-bg-revert",
        ),
        pytest.param(
            '<div style="background:#fff;color:#fff"><font color="#000000" style="color:">SAMPLE</font></div>',
            True,
            id="font-empty",
        ),
        pytest.param(
            '<div style="background:#fff"><font color="#ffffff" style="color:">SAMPLE</font></div>',
            False,
            id="font-empty-leak",
        ),
        pytest.param(
            '<div style="display:var(--d,block);zoom:.01">SAMPLE</div>',
            False,
            id="disp-var-zoom",
        ),
        pytest.param(
            '<div style="display:var(--d);transform:scale(0)">SAMPLE</div>',
            False,
            id="disp-var-undefined",
        ),
        pytest.param(
            '<p style="display:var(--d);transform:scale(0)">SAMPLE</p>',
            False,
            id="disp-var-revert-p",
        ),
        pytest.param(
            '<div style="background:linear-gradient(red,blue);-webkit-background-clip:text;'
            '-webkit-text-fill-color:transparent"><span style="background:#fff">SAMPLE</span></div>',
            False,
            id="grad-child-img",
        ),
        pytest.param(
            '<div style="background:#fff;background-clip:text;color:transparent">SAMPLE</div>',
            False,
            id="grad-white-self",
        ),
        pytest.param(
            '<div style="background:linear-gradient(red,blue);background-clip:text">'
            '<div style="background:#fff;-webkit-text-fill-color:transparent">SAMPLE</div></div>',
            False,
            id="grad-childbg-fill",
        ),
        pytest.param(
            '<h1 style="-webkit-text-fill-color:transparent;-webkit-text-stroke:2px #1a73e8">SAMPLE</h1>',
            True,
            id="stroke-hollow",
        ),
        pytest.param(
            '<div style="-webkit-text-fill-color:transparent;text-shadow:0 0 0 #000">SAMPLE</div>',
            True,
            id="shadow-fill",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;min-width:100%;min-height:40px;overflow:hidden">SAMPLE</div>',
            True,
            id="clip1-minw-auto",
        ),
        pytest.param(
            '<a href="x" style="display:inline-block;width:1px;height:1px;padding:10px 120px 10px 10px;'
            'overflow:hidden;white-space:nowrap">SAMPLE</a>',
            True,
            id="clip1-inline-block-pad",
        ),
        pytest.param(
            '<div style="width:1px;height:1px;overflow:hidden;overflow-x:visible;overflow-y:visible">SAMPLE</div>',
            True,
            id="ov-xy2",
        ),
        pytest.param(
            '<div style="position:absolute;left:-600px"><div style="position:inherit;left:inherit">SAMPLE</div></div>',
            True,
            id="pos-inherit",
        ),
        pytest.param(
            '<div style="transform:matrix(1,1,1,1,0,0)">SAMPLE</div>',
            # A zero determinant flattens the box to a line: 0px visible in Chrome.
            False,
            id="matrix-singular",
        ),
        pytest.param(
            '<div style="transform:perspective(1px) translateZ(-100px)">SAMPLE</div>',
            True,
            id="m3d-persp",
        ),
        pytest.param(
            '<div style="transform:matrix3d(1,0,0,0,1,0,0,0,0,0,1,0,0,0,0,1)">SAMPLE</div>',
            True,
            id="m3d-zrow",
        ),
        pytest.param(
            '<div style="zoom:.3"><div style="zoom:inherit"><div style="zoom:inherit">SAMPLE</div></div></div>',
            # Inherited zoom compounds (.3 * .3 * .3): 0px visible in Chrome.
            False,
            id="zoom-inherit",
        ),
        pytest.param(
            '<div style="scale:0e99999999999999999999;color:#000">SAMPLE</div>',
            False,
            id="scale-e0-ch",
        ),
    ],
)
def test_rendered_text(html, visible):
    _assert_rendered(html, visible)


def _assert_rendered(html, visible):
    if not visible:
        assert may_contain_hidden_html("<p>Sibling</p>" + html)
    # A body colour attribute also styles the sibling, so give it its own paint.
    html = '<p style="color:black;background:white">Sibling</p>' + html
    cleaned = strip_hidden_html(html, HiddenTextStats())
    assert "Sibling" in cleaned
    assert ("SAMPLE" in cleaned) == visible


@pytest.mark.parametrize(
    ("sheet", "inline", "visible"),
    [
        ("CoLoR:transparent!important", "color:unknown!important", False),
        ("width:1px;height:1px;overflow:hidden", "height:INVALID!important", False),
        ("color:transparent!important", "color:ReVeRt-LaYeR!important", False),
        ("FILTER:opacity(0)", "filter:ReVeRt!important", True),
        (
            "background:linear-gradient(red,blue) text!important",
            "background:none;color:transparent",
            True,
        ),
        (
            "background-clip:text!important",
            "background:red;-webkit-text-fill-color:transparent",
            # The red background is clipped to the glyphs: visible in Chrome.
            True,
        ),
        ("width:1px;height:1px;overflow:hidden!important", "overflow:visible", False),
        ("width:1px;height:1px;overflow:hidden", "OVERFLOW:visible!important", True),
    ],
)
def test_inline_and_sheet_cascade(sheet, inline, visible):
    _assert_rendered(
        f'<style>.item{{{sheet}}}</style><div class=item style="{inline}">SAMPLE</div>',
        visible,
    )


def test_long_filter_list():
    html = '<p style="filter:' + "contrast(1) " * 10000 + 'opacity(0)">SAMPLE</p>'
    assert reference_seconds(lambda: _assert_rendered(html, False), repeats=1)[1] < 2


def test_nested_clip_boxes():
    html = '<div style="width:1px;height:1px;overflow:hidden">' * 5000 + "SAMPLE" + "</div>" * 5000
    assert reference_seconds(lambda: _assert_rendered(html, False), repeats=1)[1] < 2


@pytest.mark.parametrize(
    "tag", ["dialog", "datalist", "rp", "iframe", "noembed", "noframes"]
)
def test_nonrendered_reason(tag):
    stats = HiddenTextStats()
    source = f"<p>Visible</p><{tag}>Sample</{tag}>"
    assert "Sample" not in strip_hidden_html(source, stats)
    assert stats.as_diagnostics() == {"count": 1, "reasons": ["html_not_rendered"]}


@pytest.mark.parametrize(
    ("gradient", "visible"),
    [
        ("linear-gradient(transparent,#ffffff00)", False),
        ("linear-gradient(rgba(10,20,30,0),#ffffff01)", True),
    ],
)
def test_gradient_needs_visible_stop(gradient, visible):
    _assert_rendered(
        f'<div style="background:{gradient} text;color:transparent">SAMPLE</div>',
        visible,
    )


@pytest.mark.parametrize(("media", "visible"), [
    (r"custom\,screen", True),
    (r"print, s\63 reen", False),
    ("screen\u00a0", True),
])
def test_media_identifier_boundaries(media, visible):
    _assert_rendered(f"<style>@media {media} {{.x{{display:none}}}}</style><div class=x>SAMPLE</div>", visible)


def test_gradient_current_color_uses_element_paint():
    background = "background:linear-gradient(currentColor,transparent) text"
    _assert_rendered(f'<div style="{background};color:transparent">SAMPLE</div>', False)
    _assert_rendered(f'<div style="{background};-webkit-text-fill-color:transparent;color:red">SAMPLE</div>', True)


@pytest.mark.parametrize(("html", "visible"), [
    # A positioned or transformed clip box also clips the descendants it contains.
    pytest.param(
        '<div style="position:relative;width:1px;height:1px;overflow:hidden">'
        '<p style="position:absolute;left:20px;top:20px">SAMPLE</p></div>', False, id="tiny-clip-rel-abs"),
    pytest.param(
        '<div style="transform:rotate(0deg);width:1px;height:1px;overflow:hidden">'
        '<p style="position:fixed;left:20px;top:20px">SAMPLE</p></div>', False, id="tiny-clip-tr-fixed"),
    pytest.param(
        '<div style="position:relative;width:1px;height:1px;overflow:hidden">'
        '<p style="position:fixed;left:20px;top:20px">SAMPLE</p></div>', True, id="tiny-clip-rel-fixed"),
    pytest.param(
        '<div style="width:1px;height:1px;overflow:hidden;min-width:auto;min-height:auto">SAMPLE</div>',
        False, id="tiny-clip-min-auto"),
    pytest.param(
        '<div style="width:1px;height:1px;overflow:hidden;padding:0.01px">SAMPLE</div>', False, id="tiny-clip-pad-tiny"),
    pytest.param(
        '<div style="width:1px;height:1px;overflow:hidden;min-width:0%;padding:0%">SAMPLE</div>',
        False, id="tiny-clip-zero-pct"),
    pytest.param(
        '<div style="width:0;overflow:hidden;min-height:50px">SAMPLE</div>', False, id="zero-clip-other-axis"),
    pytest.param('<div style="max-height:0;overflow-x:clip">SAMPLE</div>', True, id="clip-one-axis"),
    pytest.param('<div style="max-height:0;overflow-x:hidden">SAMPLE</div>', False, id="hidden-both-axes"),
    pytest.param(
        '<div style="overflow:hidden;overflow:revert-layer;max-height:0">SAMPLE</div>', True, id="overflow-revert-layer"),
    # Offsets.
    pytest.param(
        '<div style="position:absolute;left:calc(-100 * abs(100% - 600px))">SAMPLE</div>', True, id="offset-abs-pct"),
    pytest.param(
        '<div style="position:absolute;left:min(100% - 1000px, -100%)">SAMPLE</div>', True, id="offset-min-pct"),
    pytest.param('<div style="position:absolute;left:calc(-100vw)">SAMPLE</div>', True, id="offset-viewport"),
    pytest.param(
        '<div style="position:absolute;left:calc(-9999px - 1vw)">SAMPLE</div>', False, id="offset-viewport-and-px"),
    pytest.param(
        '<div style="position:absolute;left:-10000px"><span style="position:fixed;right:0">SAMPLE</span></div>',
        True, id="fixed-right"),
    pytest.param(
        '<div style="position:absolute;left:-10000px"><span style="position:fixed;right:auto">SAMPLE</span></div>',
        False, id="fixed-right-auto"),
    pytest.param(
        '<div style="padding-left:1000px"><div style="position:absolute;left:-1000px">SAMPLE</div></div>',
        False, id="abs-ignores-static-padding"),
    pytest.param(
        '<div style="position:relative;left:-1000px;padding-left:1000px">'
        '<div style="position:absolute;left:0">SAMPLE</div></div>', False, id="abs-from-padding-edge"),
    pytest.param(
        '<span style="position:relative;transform:scale(0)">SAMPLE</span>', True, id="relative-stays-inline"),
    # Scale and zoom.
    pytest.param('<div style="display:contents;zoom:.001">SAMPLE</div>', False, id="zoom-contents"),
    pytest.param('<div style="zoom:.06"><div style="zoom:inherit">SAMPLE</div></div>', False, id="zoom-inherit-low"),
    pytest.param('<div style="zoom:calc(-1)">SAMPLE</div>', True, id="zoom-calc-negative"),
    pytest.param('<div style="font-size:2.1px;transform:scale(.06)">SAMPLE</div>', False, id="scale-small-font"),
    pytest.param('<div style="font-size:16px;transform:scale(.5)">SAMPLE</div>', True, id="scale-half"),
    pytest.param('<div style="transform:matrix(2,1,1,1,0,0)">SAMPLE</div>', True, id="matrix-regular"),
    pytest.param(
        '<div style="transform:matrix(1e-9999,0,0,1e-9999,0,0)">SAMPLE</div>', False, id="matrix-underflow"),
    # Containment does not apply to table cells.
    pytest.param(
        '<table><tr><td style="content-visibility:hidden">SAMPLE</td></tr></table>', True, id="cv-td"),
    pytest.param('<table><tr><td hidden="until-found">SAMPLE</td></tr></table>', True, id="uf-td"),
    # Paint.
    pytest.param(
        '<div style="background:#fff"><div style="color:transparent;background-color:#fff;'
        '-webkit-background-clip:text">SAMPLE</div></div>', False, id="clip-solid-on-same"),
    pytest.param(
        '<div style="color:transparent;background-color:red;-webkit-background-clip:text"><b>SAMPLE</b></div>',
        True, id="clip-solid-child"),
    pytest.param(
        '<div style="background-color:#fff;color:#fff;background-clip:border-box,text">SAMPLE</div>',
        False, id="clip-unused-layer"),
    pytest.param(
        '<div style="-webkit-text-stroke:1px #000"><span style="color:transparent">SAMPLE</span></div>',
        True, id="stroke-inherited"),
    pytest.param(
        '<div style="text-shadow:0 0 2px #000"><span style="-webkit-text-fill-color:transparent">SAMPLE</span></div>',
        True, id="shadow-inherited"),
    pytest.param(
        '<div style="text-shadow:0 0 2px #000"><span style="color:transparent;text-shadow:none">SAMPLE</span></div>',
        False, id="shadow-reset"),
    pytest.param('<div style="color:transparent;text-shadow:-9999px 0 #000">SAMPLE</div>', False, id="shadow-far"),
    pytest.param('<div style="color:transparent;text-shadow:0 0 999px #000">SAMPLE</div>', False, id="shadow-blurred"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke:.001px #000">SAMPLE</div>', False, id="stroke-thin"),
    pytest.param(
        '<div style="background:#fff;color:transparent;-webkit-text-stroke:1px #fff">SAMPLE</div>',
        False, id="stroke-on-same"),
    pytest.param(
        '<div style="color:transparent;text-shadow:0 0 #000;text-shadow:0 0 red blue">SAMPLE</div>',
        True, id="shadow-invalid-dropped"),
    pytest.param('<div style="color:transparent;text-shadow:var(--s)">SAMPLE</div>', True, id="shadow-unresolved"),
    pytest.param(
        '<div style="-webkit-text-fill-color:transparent"><b style="-webkit-text-fill-color:initial">SAMPLE</b></div>',
        True, id="fill-initial"),
    pytest.param(
        '<div style="-webkit-text-fill-color:transparent">'
        '<b style="-webkit-text-fill-color:color-mix(in srgb,red,blue)">SAMPLE</b></div>', True, id="fill-uncomputed"),
    pytest.param(
        '<style>a:link{color:inherit}</style><div style="background:#fff;color:#fff"><a href="x">SAMPLE</a></div>',
        False, id="link-rule-inherit"),
    pytest.param(
        '<style>a:any-link{color:#fff}</style><div style="background:#fff;color:#fff"><a href="x">SAMPLE</a></div>',
        False, id="link-rule-same"),
    # Filters.
    pytest.param('<div style="filter:opacity(calc(.02))">SAMPLE</div>', False, id="filter-math"),
    pytest.param('<div style="filter:opacity(-50%)">SAMPLE</div>', True, id="filter-negative-pct"),
    pytest.param(
        '<div style="filter:drop-shadow(1px red 1px) opacity(0)">SAMPLE</div>', True, id="filter-split-lengths"),
    pytest.param(
        '<div style="filter:drop-shadow(1px 1px 2px red) url(a.svg#b) opacity(0)">SAMPLE</div>',
        False, id="filter-valid-list"),
    # Only ASCII letters and whitespace count.
    pytest.param('<div style="-web\u212ait-text-fill-color:transparent">SAMPLE</div>', True, id="kelvin-property"),
    pytest.param('<div style="filter:opacity(\u00a00)">SAMPLE</div>', True, id="nbsp-argument"),
    pytest.param("<style>@media \u017fcreen{.x{display:none}}</style><p class=x>SAMPLE</p>", True, id="long-s-media"),
    pytest.param("<style>@media\u00a0screen{.x{display:none}}</style><p class=x>SAMPLE</p>", True, id="nbsp-media"),
])
def test_reviewed_rendering(html, visible):
    _assert_rendered(html, visible)


@pytest.mark.parametrize(("sheet", "inline", "visible"), [
    # revert-layer gives way to the declaration the layers before it leave.
    ("", "display:revert-layer!important;display:none", False),
    ("", "display:none;display:revert-layer", True),
    ("@layer a{.x{display:none}}@layer b{.x{display:block;display:revert-layer}}", "", False),
    ("@layer a{.x{padding:40px 200px}}.x{width:1px;height:1px;overflow:hidden;padding:0;padding:revert-layer}", "", True),
    ("@layer a{.x{background:#fff}}.x{color:#fff;background:#000;background:revert-layer}", "", False),
    ("@layer a{.x{position:absolute;left:-9999px}}.x{inset:0;inset:revert-layer}", "", False),
    ("@layer a{.x{font-size:0}}.x{font:16px serif;font:revert-layer}", "", False),
    # Importance is read after escapes are decoded.
    (r"@layer a{.x{display:none!\69mportant}}.x{display:block!important}", "", False),
    # A layer order that depends on a condition or an import is not known.
    ("@supports (display:grid){@layer reset,show;}@layer show{.x{display:block}}@layer reset{.x{display:none}}", "", True),
    ("@supports (display:grid){@layer reset{p{color:red}}}@layer reset{.x{display:none}}", "", True),
    ("@import url(a.css) L\\61yer;@layer a{.x{display:none}}", "", True),
    ("@import url(layer.css) supports(layer(a));@layer a{.x{display:none}}", "", False),
    ("</style><style media='(min-width:9px)'>@layer b,a;</style><style>@layer a{.x{display:none}}", "", True),
    ("</style><style media=print>p{margin:0}</style><style>@layer a{.x{display:none}}", "", False),
    # The end of a sheet ends its last statement.
    ("@layer b,a</style><style>@layer a{.x{display:none}}@layer b{.x{display:block}}", "", False),
    # Names CSS does not accept drop the rule.
    ("@layer initial{.x{display:none}}", "", True), ("@layer a.ReVeRt-LaYeR{.x{display:none}}", "", True),
    ("@layer a,b{.x{display:none}}", "", True), ("@layer a.{.x{display:none}}", "", True),
    ("@layer a.b,a.c;@layer a.c{.x{display:none}}@layer a.b{.x{display:block}}", "", False),
])
def test_cascade_layers(sheet, inline, visible):
    _assert_rendered(f'<style>{sheet}</style><div class=x style="{inline}">SAMPLE</div>', visible)


def test_layers_do_not_share_cached_styles():
    # The same declarations in another layer order give another result.
    rules = ".x{display:block!important}", ".x{display:none!important}"
    _assert_rendered(f"<style>@layer a{{{rules[0]}}}@layer b{{{rules[1]}}}</style><div class=x>SAMPLE</div>", True)
    sheet = (
        "@layer a{.one{display:block!important}.two{display:block!important}}"
        "@layer b{.one{display:none!important}}.two{display:none!important}.three{display:none!important}"
        "@layer c{.three{display:block!important}}"
    )
    html = f"<style>{sheet}</style><p class=one>ONE</p><p class=two>TWO</p><p class=three>THREE</p><p style='display:none'>FOUR</p>"
    cleaned = strip_hidden_html(html, HiddenTextStats())
    assert all(word in cleaned for word in ("ONE", "TWO", "THREE")) and "FOUR" not in cleaned
    _assert_rendered(f"<style>@layer b,a;@layer a{{{rules[0]}}}@layer b{{{rules[1]}}}</style><div class=x>SAMPLE</div>", False)
    _assert_rendered(f"<style>{rules[0]}{rules[1]}</style><div class=x>SAMPLE</div>", False)


@pytest.mark.parametrize("keyword", ["inherit", "initial", "unset", "revert", "revert-layer"])
@pytest.mark.parametrize("prop", [
    "inset", "inset-inline", "inset-block-end", "right", "padding", "padding-left", "min-width", "overflow", "filter",
    "-webkit-filter", "content-visibility", "zoom", "-webkit-text-fill-color", "background-clip", "-webkit-text-stroke",
    "text-shadow", "font", "background", "-webkit-text-stroke-width", "-webkit-text-stroke-color",
])
def test_every_property_takes_the_css_wide_keywords(prop, keyword):
    from dead_letter.core.hidden_text import _valid_declaration

    assert _valid_declaration(prop, keyword)
    assert _StyleReader().declarations(f"{prop}:{keyword}")


@pytest.mark.parametrize(("fragment", "reason"), [
    ('<div style="content-visibility:hidden">SAMPLE</div>', "css_content_visibility_hidden"),
    ('<div style="scale:.05">SAMPLE</div>', "css_transform_scale_low"),
    ('<div style="zoom:.05">SAMPLE</div>', "css_transform_scale_low"),
    ('<div style="transform:matrix(1,1,1,1,0,0)">SAMPLE</div>', "css_transform_scale_zero"),
    ('<div style="width:1px;height:1px;overflow:hidden">SAMPLE</div>', "css_zero_size_clip"),
    ('<div style="filter:opacity(0)">SAMPLE</div>', "css_opacity_zero"),
    ("<dialog><img src=x alt=SAMPLE></dialog>", "html_not_rendered"),
])
def test_reason(fragment, reason):
    stats = HiddenTextStats()
    assert "SAMPLE" not in strip_hidden_html("<p>Visible</p>" + fragment, stats)
    assert stats.as_diagnostics() == {"count": 1, "reasons": [reason]}


def test_rule_in_a_clipped_box():
    html = '<p>Visible</p><div style="max-height:0;overflow:hidden"><hr><p>SAMPLE</p></div>'
    assert strip_hidden_html(html, HiddenTextStats()) == "<body><p>Visible</p></body>"


@pytest.mark.parametrize("number", ["1e400", "calc(1e400)", "calc(-1e400 * 1e200)", "calc(infinity)", "calc(nan)", "1e-999999999999"])
def test_extreme_matrix_entries(number):
    strip_hidden_html(f'<div style="transform:matrix({number},{number},1,{number},0,0)">SAMPLE</div>', HiddenTextStats())
    _assert_rendered(f'<div style="transform:matrix({number},0,0,0,0,0)">SAMPLE</div>', False)


def test_unrendered_text_in_head():
    from dead_letter.core._html_parser import parse_html
    from dead_letter.core.hidden_text import strip_hidden_from_tree

    stats = HiddenTextStats()
    tree = parse_html("<head><noframes>SAMPLE</noframes></head><body><p>Visible</p></body>")
    assert strip_hidden_from_tree(tree, stats)
    assert "SAMPLE" not in tree.html
    assert stats.as_diagnostics() == {"count": 1, "reasons": ["html_not_rendered"]}


@pytest.mark.parametrize("style", [
    "text-shadow:" + ",".join(f"0 0 #{i:06x}" for i in range(20_000)),
    "background:" + ",".join(["linear-gradient(transparent,transparent) text"] * 5_000),
    "transform:scale(0." + "0" * 100_000 + "1)",
    "zoom:." + "9" * 100_000,
    "left:calc(" + "a" * 100_000 + ")",
    "transform:" + "matrix(1,1,1,2,0,0) " * 5_000,
], ids=["shadows", "layers", "scale-digits", "zoom-digits", "name", "matrices"])
def test_long_values_take_linear_time(style):
    html = f'<div style="color:transparent;{style}">' + "<p>Index</p>" * 2_000 + "</div>"
    assert reference_seconds(lambda: strip_hidden_html(html, HiddenTextStats()), repeats=1)[1] < 2


# Regressions from the cross-family review of the port. Each id names its finding.

def _reasons(html):
    stats = HiddenTextStats()
    cleaned = strip_hidden_html(html, stats)
    return cleaned, stats


def _markdown_body(tmp_path, html):
    message = EmailMessage()
    message.set_content(html, subtype="html")
    source = tmp_path / "message.eml"
    source.write_bytes(bytes(message))
    result = convert(source, output=tmp_path / "message.md")
    assert result.success and result.output is not None
    return result.output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


@pytest.mark.parametrize("html", [
    # The browser never sees a <style> element in these.
    '<div data-a="<style" style="filter:opacity(0)" data-b="></style>">SAMPLE</div>',
    "<div data-a='<style' style='filter:opacity(0)' data-b='></style>'>SAMPLE</div>",
    '<div data-a="<style data-x=" style=filter:opacity(0) data-b=">y</style>">SAMPLE</div>',
    '<!--<style>--><div style="filter:opacity(0)">SAMPLE</div><!--</style>-->',
    '<!--<style data-x="--><div style=filter:opacity(0)>SAMPLE</div><!--"></style>-->',
    '<textarea><!--</textarea><div data-a="--><style data-x=" style=filter:opacity(0) data-b=">y</style>">SAMPLE</div>',
    # A custom element, not a sheet.
    '<style-x style="filter:opacity(0)">SAMPLE</style>',
    # A stray quote in the open tag.
    '<p>a</p><style a"b><p style=filter:opacity(0)>SAMPLE</p></style>',
])
def test_f1_false_style_tags_do_not_hide_attributes_from_the_precheck(html):
    assert may_contain_hidden_html(html)


@pytest.mark.parametrize("html", [
    '<div data-a="<style" style="filter:opacity(0)" data-b="></style>">SAMPLE</div>',
    '<div data-a="<style data-x=" style=filter:opacity(0) data-b=">y</style>">SAMPLE</div>',
    '<!--<style>--><div style="filter:opacity(0)">SAMPLE</div><!--</style>-->',
    '<style-x style="filter:opacity(0)">SAMPLE</style-x>',
])
def test_f1_false_style_tags_are_stripped(html):
    _assert_rendered(html, False)


@pytest.mark.parametrize("opening", [
    "<style>", '<style type="text/css">', '<style title="day">', "<STYLE type=text/css media='all'>",
    f'<style data-note="{"x" * 5000}">', "<style\n>",
])
def test_f1_plain_sheets_still_skip_the_walk(opening):
    head = '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0//EN" "x.dtd"><html lang=en><!-- note --><meta content="a > b"/>'
    link = "<a href=https://example.org/?a=b&amp;c=d>Shop</a> 1 < 2"
    assert not may_contain_hidden_html(f"{head}{opening}p{{margin:0}}</style>{link}{opening}b{{margin:0}}</style><p>Text</p>")
    assert may_contain_hidden_html(f"{head}{opening}p{{display:none}}</style><p>Text</p>")


@pytest.mark.parametrize("unit", ["<!--", '<a b="', "<a b='", "< ", "<a ", "<style ", "<style>", '<p a="<style">', "</"])
def test_f1_scan_takes_linear_time(unit):
    def scan():
        may_contain_hidden_html(unit * 100_000 + "<style>p{margin:0}</style>")
        may_contain_hidden_html("<p>" + unit * 100_000)

    assert reference_seconds(scan, repeats=1)[1] < 2


_LINK = '<a href="https://example.org" title="SAMPLE">'
_CLIP = '<div style="height:0;overflow:hidden">'


@pytest.mark.parametrize(("html", "reason"), [
    pytest.param(f"{_CLIP}{_LINK}X<br></a></div>", "css_zero_size_clip", id="br"),
    pytest.param(f"{_CLIP}{_LINK}X<wbr></a></div>", "css_zero_size_clip", id="wbr"),
    pytest.param(f"{_CLIP}{_LINK}X<!--c--></a></div>", "css_zero_size_clip", id="comment"),
    pytest.param(f"{_CLIP}{_LINK}<button>X</button></a></div>", "css_zero_size_clip", id="button"),
    pytest.param(f"{_CLIP}{_LINK}</a></div>", "css_zero_size_clip", id="title-only"),
    pytest.param(f"{_CLIP}{_LINK}<br></a></div>", "css_zero_size_clip", id="title-and-br"),
    pytest.param(f"{_CLIP}{_LINK}<table><tr><td>X</td></tr></table></a></div>", "css_zero_size_clip", id="table"),
    pytest.param(f"{_CLIP}{_LINK}X<style>p{{margin:0}}</style></a></div>", "css_zero_size_clip", id="style"),
    pytest.param(f'<div style="visibility:hidden">{_LINK}<b>X<br></b></a></div>', "css_visibility_hidden", id="visibility"),
    pytest.param(f'<div style="scale:.05">{_LINK}X<br></a></div>', "css_transform_scale_low", id="scale"),
    pytest.param(f'<div style="scale:.05">{_LINK}<button>X</button></a></div>', "css_transform_scale_low", id="scale-button"),
    pytest.param(f'<div style="font-size:0">{_LINK}X<br></a></div>', "css_font_size_zero", id="font"),
    pytest.param(
        f'<div style="position:absolute;left:-9999px">{_LINK}X<br></a></div>', "css_offscreen_position", id="offscreen"),
])
def test_f2_hidden_link_titles_do_not_reach_the_markdown(tmp_path, html, reason):
    assert _markdown_body(tmp_path, html) == ""
    _cleaned, stats = _reasons(html)
    assert stats.as_diagnostics() == {"count": 1, "reasons": [reason]}
    body = _markdown_body(tmp_path, f"<p>Before</p>{html}<p>After</p>")
    assert body.split() == ["Before", "After"]


def test_f2_visible_content_of_hidden_links_is_kept(tmp_path):
    fixed = f'{_CLIP}{_LINK}<span style="position:fixed;left:0;top:0">KEEP</span></a></div>'
    assert _markdown_body(tmp_path, fixed) == '[KEEP](https://example.org "SAMPLE")'
    in_button = f'{_CLIP}{_LINK}<button>X<span style="position:fixed;left:0;top:0">KEEP</span></button></a></div>'
    assert "KEEP" in _markdown_body(tmp_path, in_button)
    # The usual way to remove the gap below an image: the title belongs to a visible link.
    image = f'<div style="font-size:0">{_LINK}<img src="https://example.org/a.png" alt="Shop"></a></div>'
    assert strip_hidden_html(image, HiddenTextStats()) == image
    bare_image = '<div style="font-size:0"><a href="https://example.org"><img src="https://example.org/a.png" alt="Shop"></a></div>'
    assert strip_hidden_html(bare_image, HiddenTextStats()) == bare_image
    # A hidden link with no title and no visible label drops its href too.
    for bare in (
        f'{_CLIP}<a href="https://example.org"></a></div>',
        f'{_CLIP}<a href="https://example.org"><br></a></div>',
        f'{_CLIP}<a href="https://example.org"><table><tr><td></td></tr></table></a></div>',
    ):
        assert _markdown_body(tmp_path, bare) == ""
        assert _reasons(bare)[1].as_diagnostics() is None
    # A break between visible words stays.
    words = (
        '<div style="visibility:hidden">X<b style="visibility:visible">ONE</b><br>'
        '<b style="visibility:visible">TWO</b></div>'
    )
    assert "<br>" in strip_hidden_html(words, HiddenTextStats())


def test_f2_nested_hidden_links_take_linear_time():
    def strip():
        for style in ("font-size:0", "height:0;overflow:hidden;display:block"):
            html = f"<p>Visible</p><div style='{style}'>" + f"<object>{_LINK}X" * 4_000 + "<br><!--c-->" * 4_000
            assert "SAMPLE" not in strip_hidden_html(html, HiddenTextStats())

    assert reference_seconds(strip, repeats=1)[1] < 2


def _relative_time(html: str, control: str) -> float:
    """How many times longer ``html`` takes to strip than ``control``, a harmless input of the same size.

    A fixed limit does not work here: a slow CI runner needs as long for the
    linear code as a fast machine needs for the quadratic code.
    """
    ratios = []
    for _ in range(3):
        times = []
        for source in (html, control):
            start = time.process_time()
            strip_hidden_html(source, HiddenTextStats())
            times.append(time.process_time() - start)
        ratios.append(times[0] / times[1])
    return median(ratios)


def test_f3_colliding_numeric_values_take_linear_time():
    prime = 2**61 - 1  # Python hashes every multiple of it alike.
    colliding, distinct = (
        "".join(f'<p style="zoom:{k * prime + offset * k}">x</p>' for k in range(1, 4_001)) for offset in (0, 1)
    )
    assert _relative_time(colliding, distinct) < 4


def test_f3_cache_keys_hold_no_parsed_numbers():
    reader = _StyleReader()
    reader.read("zoom:2305843009213693951", ((0, "opacity:.5"), (1, "scale:3")))
    assert all(type(part) in (int, type(None)) for key in reader.styles for pair in key for part in pair)
    assert all(type(source) is str for source in reader.sources)
    assert all(type(part) is str for key in reader.values for part in key)


@pytest.mark.parametrize(("html", "visible"), [
    # Layout-dependent offsets and sizes: the widest value any layout gives.
    pytest.param(
        '<div style="position:absolute;left:min(1000% - 6000px, 6000px - 1000%)">SAMPLE</div>', True, id="f4-interior-peak"),
    pytest.param(
        '<div style="position:absolute;top:min(1000vh - 9000px, 9000px - 1000vh)">SAMPLE</div>', True, id="f4-viewport-peak"),
    pytest.param(
        '<div style="position:absolute;left:min(100% - 1000px, -2000px)">SAMPLE</div>', False, id="f4-bounded-above"),
    pytest.param('<div style="position:absolute;left:clamp(-9999px, 5%, -5000px)">SAMPLE</div>', False, id="f4-clamp"),
    pytest.param('<div style="position:absolute;left:calc(1px * -5000 - 10%)">SAMPLE</div>', False, id="f4-product"),
    pytest.param('<div style="position:absolute;left:calc(-9999px / (1% / 1px))">SAMPLE</div>', True, id="f4-division-by-zero"),
    pytest.param('<div style="position:absolute;left:calc(-9999px * sin(1% / 1px))">SAMPLE</div>', True, id="f4-function"),
    pytest.param(
        '<div style="width:min(100%, 1200px - 100%);overflow:hidden">SAMPLE</div>', True, id="f5-width-peak"),
    pytest.param('<div style="width:min(0px, 10%);overflow:hidden">SAMPLE</div>', False, id="f5-width-zero"),
    pytest.param(
        '<div style="width:calc(100vw - 1919px);height:calc(100vw - 1919px);overflow:hidden">SAMPLE</div>',
        True, id="f5-viewport-size"),
    pytest.param(
        '<div style="position:relative;left:-1200px"><div style="position:relative;left:100%">SAMPLE</div></div>',
        True, id="f6-literal-pct"),
    pytest.param(
        '<div style="position:relative;left:-1200px"><div style="position:relative;left:calc(100%)">SAMPLE</div></div>',
        True, id="f6-calc-pct"),
    pytest.param(
        '<div style="position:relative;left:-1200px"><div style="position:relative;left:100vw">SAMPLE</div></div>',
        True, id="f6-literal-vw"),
    pytest.param(
        '<div style="position:relative;left:-1200px"><div style="position:relative;left:-100%">SAMPLE</div></div>',
        False, id="f6-negative-pct"),
    pytest.param('<div style="color:transparent;text-shadow:1vw 0 #000">SAMPLE</div>', True, id="f6-shadow-vw"),
    pytest.param('<div style="color:transparent;text-shadow:calc(1vw) 0 #000">SAMPLE</div>', True, id="f6-shadow-calc-vw"),
    # Clip boxes: each axis is clipped, sized and opened on its own.
    pytest.param(
        '<div style="width:1px;height:1px;overflow-y:clip;min-height:30px">SAMPLE</div>', True, id="f7-one-axis"),
    pytest.param('<div style="width:1px;height:1px;overflow:clip">SAMPLE</div>', False, id="f7-both-axes"),
    pytest.param(
        '<div style="max-width:1px;max-height:1px;overflow:hidden">SAMPLE</div>', False, id="f8-max-sizes"),
    pytest.param('<div style="width:300px;max-width:1px;height:1px;overflow:hidden">SAMPLE</div>', False, id="f8-mixed"),
    pytest.param('<div style="height:0;overflow:hidden;padding-top:100px">SAMPLE</div>', False, id="f9-top"),
    pytest.param('<div style="height:0;overflow:hidden;padding-bottom:100px">SAMPLE</div>', True, id="f9-bottom"),
    pytest.param('<div style="width:0;overflow:hidden;padding-left:100px">SAMPLE</div>', False, id="f9-left"),
    pytest.param('<div style="width:0;overflow:hidden;padding-right:100px">SAMPLE</div>', True, id="f9-right"),
    # Containing blocks.
    pytest.param(
        '<div style="position:sticky;height:0;overflow:hidden"><p style="position:absolute;top:0">SAMPLE</p></div>',
        False, id="f10-sticky-clips-absolute"),
    pytest.param('<div style="position:sticky;top:-10000px">SAMPLE</div>', True, id="f10-sticky-not-shifted"),
    pytest.param(
        '<div style="position:sticky;height:0;overflow:hidden"><p style="position:fixed;top:0">SAMPLE</p></div>',
        True, id="f10-fixed-escapes"),
    pytest.param(
        '<div style="height:0;overflow:hidden"><p style="position:sticky;top:0">SAMPLE</p></div>',
        False, id="f10-sticky-does-not-escape"),
    pytest.param('<span style="position:sticky;transform:scale(0)">SAMPLE</span>', True, id="f10-sticky-stays-inline"),
    pytest.param(
        '<div style="filter:blur(0);position:absolute;left:-9999px"><p style="position:fixed;left:0">SAMPLE</p></div>',
        True, id="f11-filter-no-fixed-cb"),
    # filter: inherit.
    pytest.param(
        '<div style="filter:opacity(.2)"><div style="filter:inherit">SAMPLE</div></div>', False, id="f12-inherit"),
    pytest.param(
        '<div style="filter:opacity(.2)"><div style="display:contents;filter:inherit">'
        '<div style="filter:inherit">SAMPLE</div></div></div>', False, id="f12-through-contents"),
    pytest.param(
        '<div style="filter:opacity(.2)"><div><div style="filter:inherit">SAMPLE</div></div></div>', True, id="f12-not-inherited"),
    pytest.param(
        '<div style="filter:opacity(.2)"><div style="filter:unset">SAMPLE</div></div>', True, id="f12-unset"),
    # Turns that leave the axes in place.
    *(pytest.param(f'<div style="{style}">SAMPLE</div>', visible, id=f"f13-{name}") for name, style, visible in (
        ("rotate-0", "transform:scaleX(.01) rotate(0deg)", False),
        ("rotate-bare-0", "transform:scaleX(.01) rotate(0)", False),
        ("rotate-180", "transform:scaleX(.01) rotate(180deg)", False),
        ("rotatez-turn", "transform:scaleX(.01) rotateZ(.5turn)", False),
        ("rotate-grad", "transform:scaleX(.01) rotate(-200grad)", False),
        ("rotate-math", "transform:scaleX(.01) rotate(calc(90deg * 2))", False),
        ("rotate-90", "transform:scaleX(.01) rotate(90deg)", True),
        ("rotate-1", "transform:scaleX(.01) rotate(1deg)", True),
        ("rotatex-0", "transform:scaleX(.01) rotateX(0deg)", False),
        ("rotatey-45", "transform:scaleX(.01) rotateY(45deg)", True),
        ("rotate3d-0", "transform:scaleX(.01) rotate3d(1,1,0,0deg)", False),
        ("rotate3d-90", "transform:scaleX(.01) rotate3d(0,0,1,90deg)", True),
        ("skew-0", "transform:scaleX(.01) skew(0)", False),
        ("skew-0-0", "transform:scaleX(.01) skew(0deg,0)", False),
        ("skew-0-45", "transform:scaleX(.01) skew(0,45deg)", True),
        ("skewx-0", "transform:scaleX(.01) skewX(0deg)", False),
        ("skewy-45", "transform:scaleX(.01) skewY(45deg)", True),
        ("property-0", "rotate:0deg;scale:.01 1", False),
        ("property-axis-0", "rotate:x 0deg;transform:scaleX(.01)", False),
        ("property-vector-0", "rotate:0deg 1 1 0;transform:scaleX(.01)", False),
        ("property-90", "scale:.01 1;rotate:90deg", False),
    )),
    pytest.param(
        '<div style="scale:.01 1"><div style="rotate:0deg">SAMPLE</div></div>', False, id="f13-property-child"),
    pytest.param(
        '<div style="scale:.01 1"><div style="rotate:90deg">SAMPLE</div></div>', True, id="f13-property-child-90"),
    pytest.param('<div style="font-size:1px;transform:scale(20)">SAMPLE</div>', False, id="f14-unscaled-font"),
    # Strokes and shadows.
    pytest.param(
        '<div style="font-size:32px;color:white;background:white;-webkit-text-stroke:2px black">SAMPLE</div>',
        True, id="f15-stroke-on-matching"),
    pytest.param(
        '<div style="color:white;background:white;text-shadow:0 0 2px #000">SAMPLE</div>', True, id="f15-shadow-on-matching"),
    pytest.param(
        '<div style="color:white;background:white;-webkit-text-stroke:2px white">SAMPLE</div>', False, id="f15-same-stroke"),
    pytest.param(
        '<div style="background:linear-gradient(red,blue) text"><p style="color:white;background:white">SAMPLE</p></div>',
        False, id="f15-no-glyph-recovery"),
    *(pytest.param(
        f'<div style="{prop}:{value}"><span style="color:transparent;{prop}:{keyword}">SAMPLE</span></div>',
        visible, id=f"f16-{prop}-{keyword}")
      for prop, value in (("-webkit-text-stroke", "1px #000"), ("text-shadow", "0 0 2px #000"))
      for keyword, visible in (
          ("unset", True), ("inherit", True), ("revert", True), ("initial", False),
          ("none", prop == "-webkit-text-stroke"),  # none is invalid for -webkit-text-stroke
      )),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke-width:1px;-webkit-text-stroke-color:red">SAMPLE</div>',
        True, id="f17-longhands"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke:1px red;-webkit-text-stroke-width:0">SAMPLE</div>',
        False, id="f17-width-reset"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke:1px red;-webkit-text-stroke-color:transparent">SAMPLE</div>',
        False, id="f17-color-reset"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke-color:red">SAMPLE</div>', False, id="f17-color-alone"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke-width:1px;-webkit-text-stroke:red">SAMPLE</div>',
        False, id="f17-shorthand-resets-width"),
    pytest.param(
        '<div style="color:transparent;-webkit-text-stroke:1px red;-webkit-text-stroke-width:-1px">SAMPLE</div>',
        True, id="f17-invalid-width"),
    pytest.param(
        '<div style="-webkit-text-stroke-width:thin"><b style="color:transparent;-webkit-text-stroke-color:red">SAMPLE</b></div>',
        True, id="f17-inherited-width"),
    pytest.param(
        '<style>@layer a{.x{-webkit-text-stroke:1px red}}.x{color:transparent;'
        '-webkit-text-stroke-width:0;-webkit-text-stroke:revert-layer}</style><p class=x>SAMPLE</p>',
        True, id="f17-revert-layer"),
    # Backgrounds.
    *(pytest.param(
        '<div style="background:linear-gradient(red,blue) text;color:transparent">'
        f'<span style="{style}">SAMPLE</span></div>', visible, id=f"f18-{name}") for name, style, visible in (
            ("none", "background:none", True), ("transparent", "background-color:transparent", True),
            ("invisible-image", "background-image:linear-gradient(transparent,transparent)", True),
            ("painted", "background:#fff", False))),
    pytest.param(
        '<div style="display:contents;color:transparent;background:red;background-clip:text">SAMPLE</div>',
        False, id="f19-contents-text-clip"),
    pytest.param('<div style="display:contents;background:red;color:red">SAMPLE</div>', True, id="f19-contents-background"),
    pytest.param(
        '<div style="background:#fff"><div style="display:contents;background:#000;color:#fff">SAMPLE</div></div>',
        False, id="f19-contents-parent-background"),
    pytest.param(
        '<div style="background-color:#fff;background-image:linear-gradient(transparent,transparent);color:#fff">SAMPLE</div>',
        False, id="f20-transparent-gradient"),
    pytest.param(
        '<div style="background-color:#fff;background-image:linear-gradient(transparent,red);color:#fff">SAMPLE</div>',
        True, id="f20-visible-gradient"),
    pytest.param(
        '<div style="background-color:#fff;background-image:linear-gradient(red,red),linear-gradient(transparent,transparent);'
        'background-clip:text,border-box;color:#fff">SAMPLE</div>', False, id="f20-per-layer-clip"),
    pytest.param(
        '<div style="background:#fff;background-clip:text;color:transparent">SAMPLE</div>', False, id="f21-white-canvas"),
])
def test_review_rendering(html, visible):
    _assert_rendered(html, visible)


@pytest.mark.parametrize("prop", ["left", "top"])
@pytest.mark.parametrize("value", ["0%", "1%", "50%", "100%", "-100%", "1vw", "100vh", "-10000vw", "5cqmin"])
def test_f6_literals_and_math_agree(prop, value):
    literal, math = (getattr(_parse_style(f"{prop}:{text}"), prop) for text in (value, f"calc({value})"))
    assert literal == math
    assert (literal > 0) == (value[0] not in "-0")


@pytest.mark.parametrize(("fragment", "reason"), [
    ('<div style="content-visibility:hidden"><img src="https://example.org/a.png" alt="SAMPLE"></div>',
     "css_content_visibility_hidden"),
    ('<div style="display:none"><img src="https://example.org/a.png" title="SAMPLE"></div>', "css_display_none"),
    ('<img style="display:none" src="https://example.org/a.png" alt="SAMPLE">', "css_display_none"),
    ('<div style="opacity:0"><a href="https://example.org" title="SAMPLE"></a></div>', "css_opacity_zero"),
    ('<div hidden><a href="https://example.org" title="SAMPLE"><br></a></div>', "html_hidden_attr"),
    ('<dialog><a href="https://example.org/SAMPLE"></a></dialog>', "html_not_rendered"),
])
def test_f22_markdown_attributes_count_for_every_reason(fragment, reason):
    cleaned, stats = _reasons("<p>Visible</p>" + fragment)
    assert "SAMPLE" not in cleaned
    assert stats.as_diagnostics() == {"count": 1, "reasons": [reason]}


def test_f22_empty_hidden_links_and_images_are_not_counted():
    for fragment in ('<a href="https://example.org"></a>', '<img src="https://example.org/a.png" alt="">'):
        assert _reasons(f'<p>Visible</p><div style="display:none">{fragment}</div>')[1].as_diagnostics() is None


def test_f23_nested_indents_take_linear_time():
    box = '<div style="text-indent:-9999px;overflow:hidden;white-space:nowrap">'
    # Every box holds all the elements before the break.
    html = box * 4_000 + "<b></b>" * 100_000 + "X<br>" + "</div>" * 4_000
    assert _relative_time(html, html.replace("-9999px", "+9999px")) < 4
    assert "X" in strip_hidden_html(html, HiddenTextStats())
    # Only a box around the break shows a second line.
    _assert_rendered(f"{box}SAMPLE<br>text</div>", True)
    _assert_rendered(f"{box}SAMPLE</div><p>a<br>b</p>", False)


# Regressions from the g2 delta review (G2-1 through G2-16).

def test_g2_1_nested_huge_font_size_never_produces_nan():
    html = (
        '<div style="font-size:16px">'
        + '<div style="font-size:1e30em">' * 11
        + '<div style="font-size:1e-323%;zoom:.1">SAMPLE</div>'
        + "</div>" * 12
    )
    cleaned, stats = _reasons("<p>Visible</p>" + html)
    assert "SAMPLE" not in cleaned
    assert stats.count >= 1


def test_g2_2_crlf_css_escape_precheck_matches_dom_walk():
    html = "<style>p{fi\\6c\r\nter:opacity(0)}</style><p>SAMPLE</p>"
    assert may_contain_hidden_html(html)
    cleaned, stats = _reasons("<p>Visible</p>" + html)
    assert "SAMPLE" not in cleaned
    assert "css_opacity_zero" in stats.reasons


def test_g2_3_empty_image_and_nested_anchor_do_not_label_outer_anchor(tmp_path):
    empty_img = '<a style="font-size:0" href="https://e.org" title="HIDE"><img alt=""></a>'
    assert _markdown_body(tmp_path, empty_img) == ""
    data_img = (
        '<a style="font-size:0" href="https://e.org" title="HIDE">'
        '<img src="data:image/png;base64,AA==" alt=""></a>'
    )
    assert _markdown_body(tmp_path, data_img) == ""
    nested = (
        '<a style="font-size:0" href="https://e.org" title="HIDE">'
        '<object><a style="font-size:16px" href="https://e.org/x">KEEP</a></object></a>'
    )
    body = _markdown_body(tmp_path, nested)
    assert "HIDE" not in body
    assert "[KEEP](https://e.org/x)" in body


@pytest.mark.parametrize("style", ["scale:.01;color:transparent", "scale:.01;font-size:0"])
def test_g2_4_image_scale_not_masked_by_paint_or_font_size(style):
    html = f'<p>Visible</p><div style="{style}"><img src="https://e.org/a.png" alt="HIDE"></div>'
    cleaned, stats = _reasons(html)
    assert "HIDE" not in cleaned
    assert stats.as_diagnostics() == {"count": 1, "reasons": ["css_transform_scale_low"]}


def test_g2_5_visibility_override_inside_button_survives():
    html = '<div style="visibility:hidden"><button><span style="visibility:visible">READ</span></button></div>'
    cleaned, stats = _reasons(html)
    assert "READ" in cleaned
    assert stats.as_diagnostics() is None
    hidden_btn = '<p>Visible</p><div style="visibility:hidden"><button>HIDE</button></div>'
    cleaned_hidden, stats_hidden = _reasons(hidden_btn)
    assert "HIDE" not in cleaned_hidden
    assert stats_hidden.as_diagnostics() == {"count": 1, "reasons": ["css_visibility_hidden"]}


@pytest.mark.parametrize(("html", "visible"), [
    pytest.param('<div style="transform:scaleX(.01) rotate3d(0,0,1,180deg)">SAMPLE</div>', False, id="g2-6-rot3d-z-180"),
    pytest.param('<div style="transform:scaleX(.01) rotate3d(1,0,0,180deg)">SAMPLE</div>', False, id="g2-6-rot3d-x-180"),
    pytest.param('<div style="transform:scaleX(.01) rotate3d(1,1,0,180deg)">SAMPLE</div>', True, id="g2-6-rot3d-diag-180"),
    pytest.param('<div style="scale:.01 1"><div style="rotate:1 0 0 180deg">SAMPLE</div></div>', False, id="g2-6-prop-axis-180"),
    pytest.param('<div style="scale:.01 1"><div style="rotate:x 180deg">SAMPLE</div></div>', False, id="g2-6-prop-x-180"),
    pytest.param('<div style="transform:scaleX(.01) rotate(calc(pi * 1rad))">SAMPLE</div>', False, id="g2-6-pi-rad"),
    pytest.param('<p style="position:relative;left:-1200px;padding-left:hypot(1200px,1%)">SAMPLE</p>', True, id="g2-8-hypot-pad"),
    pytest.param('<p style="position:relative;left:-1200px;padding-left:200ch">SAMPLE</p>', True, id="g2-8-literal-ch"),
    pytest.param('<p style="position:relative;left:-1200px;padding-left:calc(200ch)">SAMPLE</p>', True, id="g2-8-calc-ch"),
    pytest.param('<div style="position:relative;left:clamp(-5000px, 0px / 0, 0px)">SAMPLE</div>', True, id="g2-9-clamp-nan"),
    pytest.param('<div style="overflow:hidden;height:1px;max-width:.001%">SAMPLE</div>', False, id="g2-10-maxw-pct"),
    pytest.param('<div style="overflow:hidden;height:1px;max-width:calc(.001%)">SAMPLE</div>', False, id="g2-10-maxw-calc-pct"),
    pytest.param(
        '<div style="overflow:hidden;width:0;min-width:1px;padding-right:1px;height:40px">SAMPLE</div>',
        True, id="g2-11-minw-plus-pad"),
    pytest.param(
        '<p style="color:transparent;-webkit-text-stroke:1px red;-webkit-text-stroke:none">SAMPLE</p>',
        True, id="g2-12-stroke-none-invalid"),
    pytest.param(
        '<p style="font-size:16px;color:transparent;-webkit-text-stroke:.01em red">SAMPLE</p>',
        False, id="g2-13-tiny-em-stroke"),
    pytest.param(
        '<p style="font-size:100px;color:transparent;-webkit-text-stroke:.01em red">SAMPLE</p>',
        True, id="g2-13-visible-em-stroke"),
    pytest.param(
        '<div style="color:transparent;background:linear-gradient(red,blue) text">'
        '<span style="background:linear-gradient(currentcolor,transparent)">SAMPLE</span></div>',
        True, id="g2-14-curcolor-grad"),
    pytest.param(
        '<div style="color:transparent;background:linear-gradient(red,blue) text">'
        '<span style="background:var(--missing,transparent)">SAMPLE</span></div>',
        True, id="g2-14-var-bg"),
    pytest.param(
        '<div style="color:transparent;background:linear-gradient(red,blue) text">'
        '<span style="background:0 0/calc(10px)">SAMPLE</span></div>',
        True, id="g2-14-bg-size-calc"),
    pytest.param(
        '<p style="background-image:linear-gradient(red,blue);background-image:light-dark(red);'
        'background-clip:text;color:transparent">SAMPLE</p>',
        True, id="g2-15-invalid-light-dark"),
])
def test_g2_delta_regressions(html, visible):
    _assert_rendered(html, visible)


def test_g2_16_visibility_hidden_image_counts_diagnostic():
    html = '<p>Visible</p><div style="visibility:hidden"><img src="https://e.org/a.png" alt="HIDE"></div>'
    cleaned, stats = _reasons(html)
    assert "HIDE" not in cleaned
    assert stats.as_diagnostics() == {"count": 1, "reasons": ["css_visibility_hidden"]}
    # Image inside a titled link counts once, not twice.
    linked = (
        '<p>Visible</p><div style="visibility:hidden">'
        '<a href="https://e.org" title="T"><img src="https://e.org/a.png" alt="HIDE"></a></div>'
    )
    cleaned_linked, stats_linked = _reasons(linked)
    assert "HIDE" not in cleaned_linked and "T" not in cleaned_linked
    assert stats_linked.as_diagnostics() == {"count": 1, "reasons": ["css_visibility_hidden"]}
