"""The hidden-text pre-check: what it may rule out, and how long it may take.

``may_contain_hidden_html(html) is False`` skips the DOM walk, so it is a promise
that the walk would have changed nothing. The walk is the oracle here.
"""

from __future__ import annotations

import email
import email.policy
import random
import re
import sys
from pathlib import Path

import pytest

from dead_letter.core._hidden_css_tokens import _fold_case, _has_hidden_trigger
from dead_letter.core._html_parser import parse_html
from dead_letter.core.hidden_text import (
    HiddenTextStats,
    may_contain_hidden_html,
    strip_hidden_from_tree,
)
from tests.timing import reference_seconds

BENCHMARKS = Path(__file__).parents[2] / "benchmarks"

KELVIN = "\u212a"  # lowers to "k"
LONG_S = "\u017f"  # "s" to re.IGNORECASE, unchanged by str.lower()
DOTTED_I = "\u0130"  # two characters once lowered
DOTLESS_I = "\u0131"  # "i" to re.IGNORECASE, unchanged by str.lower()


# The single case-insensitive scan that _has_hidden_trigger() replaced. It defines
# what stage 1 has to find, and is too slow to run on every message.
_REFERENCE_RE = re.compile(
    r"display\s*:\s*none"
    r"|<(?:title|noscript|template|dialog|datalist|noembed|noframes|rp|iframe)\b"
    r"|\bhidden\b"
    r"|visibility\s*:\s*collapse"
    r"|mso-hide"
    r"|opacity\s*:"
    r"|(?<![\w-])(?:left|top|margin(?:-left|-top))\s*:\s*(?:-|[a-z]+\()"
    r"|(?<![\w-])margin\s*:[^;\"'<>}:(\\/-]*+[-(\\/]"
    r"|scale|matrix(?:3d)?\(|(?<![\w-])translate(?:[xyz]|3d)?\s*\(|(?<![\w-])translate\s*:"
    r"|(?:zoom|(?:-webkit-)?filter|(?:-webkit-)?mask(?:-image)?|-webkit-text-fill-color|content-visibility|inset(?:-[a-z-]+)?)\s*:"
    r"|\bclip(?:-path)?\b"
    r"|text-indent\s*:\s*(?:-|[a-z]+\()"
    r"|(?:transparent|currentcolor)\b"
    r"|(?:rgba|hsla)\s*\("
    r"|style\s*=\s*(?:[^\"'\s>]|\"(?:[^\"&\\/]|/(?!\*))*+(?:[&\\]|/\*)|'(?:[^'&\\/]|/(?!\*))*+(?:[&\\]|/\*))"
    r"|font(?:-size)?\s*:",
    re.IGNORECASE,
)


def _walk(html: str) -> tuple[bool, int]:
    stats = HiddenTextStats()
    return strip_hidden_from_tree(parse_html(html), stats), stats.count


def _assert_sound(html: str) -> bool:
    """Check the promise on one document; return what the pre-check said."""
    found = may_contain_hidden_html(html)
    if not found:
        assert _walk(html) == (False, 0), ascii(html[:200])
    return found


def _bench_html() -> list[tuple[str, str]]:
    bodies = []
    for path in sorted(BENCHMARKS.rglob("*.eml")):
        message = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
        for part in message.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True)
                assert isinstance(payload, bytes)
                bodies.append((path.name, payload.decode("utf-8", "replace")))
    return bodies


# --- Case folding --------------------------------------------------------


def test_fold_keeps_offsets_and_matches_what_ignorecase_matches() -> None:
    text = "".join(map(chr, range(sys.maxunicode + 1)))
    folded = _fold_case(text)
    assert len(folded) == len(text)
    # One character at a time too: lowering may depend on the neighbours.
    assert all(len(_fold_case(char)) == 1 for char in text if not char.isascii())
    for pattern in (r"\w", r"\s"):
        assert [m.start() for m in re.finditer(pattern, text)] == [m.start() for m in re.finditer(pattern, folded)]
    for letter in "abcdefghijklmnopqrstuvwxyz":
        ignored_case = [m.start() for m in re.finditer(letter, text, re.IGNORECASE)]
        assert ignored_case == [m.start() for m in re.finditer(letter, folded)], letter


@pytest.mark.parametrize("prefix", [DOTTED_I, DOTTED_I * 10, DOTTED_I * 500, f"<p>{DOTTED_I}stanbul</p>", "\u2014" + DOTTED_I])
@pytest.mark.parametrize("payload", [
    '<div style="opacity:0">inject</div>',
    '<div style="position:absolute;left:-9999px">inject</div>',
    '<div style="position:absolute;top:-9999px">inject</div>',
    '<div style="margin-left:-9999px">inject</div>',
    '<div style="transform:translate(-9999px)">inject</div>',
    '<div style="font-size:0">inject</div>',
    '<div style="COLOR:#FFF;BACKGROUND:#FFF">inject</div>',
    "<font color=white>a</font><table bgcolor=white><tr><td><font color=white>inject</font></td></tr></table>",
    "<div hidden>inject</div>",
])
def test_characters_that_grow_when_lowered_do_not_shift_the_scan(prefix: str, payload: str) -> None:
    assert may_contain_hidden_html(prefix + payload)
    changed, count = _walk(prefix + payload)
    assert changed and count


def test_short_offset_after_a_growing_character_is_found() -> None:
    assert may_contain_hidden_html(DOTTED_I * 10 + '<div style="left:-9999px">x</div>')


@pytest.mark.parametrize("html", [
    f"<style>p{{mas{KELVIN}:url(x)}}</style><p>hi</p>",
    f"<style>p{{-webkit-mas{KELVIN}-image:url(x)}}</style><p>hi</p>",
    f'<p style="mas{KELVIN}:url(x)">hi</p>',
    f'<p style="di{LONG_S}play:none">hi</p>',
    f'<p style="d{DOTLESS_I}splay:none">hi</p>',
    f'<p style="V{DOTTED_I}S{DOTTED_I}B{DOTTED_I}L{DOTTED_I}TY:collapse">hi</p>',
    f'<p style="transform:{LONG_S}cale(0)">hi</p>',
    f'<p {LONG_S}tyle=x>hi</p>',
    f"<p h{DOTLESS_I}dden>hi</p>",
])
def test_unicode_spellings_ignorecase_accepts_still_reach_the_walk(html: str) -> None:
    assert may_contain_hidden_html(html)


@pytest.mark.parametrize("html", [
    f'<p style="opacit{KELVIN}:0">hi</p>',
    f"<style>p{{opacit{KELVIN}:0}}</style><p>hi</p>",
    f"<{LONG_S}tyle>p{{display:none}}</{LONG_S}tyle><p>hi</p>",
    f'<p style="bac{KELVIN}ground:#fff;color:#fff">hi</p>',
    f"<style>p{{bac{KELVIN}ground:#fff;color:#fff}}</style><p>hi</p>",
    f'<p style="background:blac{KELVIN};color:#000">hi</p>',
    f"<table bgcolor=blac{KELVIN}><tr><td><font color=black>hi</font></td></tr></table>",
])
def test_unicode_lookalikes_keep_the_promise(html: str) -> None:
    _assert_sound(html)


def test_attribute_colours_are_read_before_folding() -> None:
    # "blac<KELVIN SIGN>" is not a colour name, so HTML reads its hex digits: #b0ac00.
    html = f'<table bgcolor="blac{KELVIN}"><tr><td><font color="#b0ac00">SAMPLE</font></td></tr></table>'
    assert _walk(html) == (True, 1)
    assert may_contain_hidden_html(html)


# --- Name boundaries -----------------------------------------------------


_BOUNDED = ["left:-9999px", "top:-9999px", "margin:-9999px", "margin-left:-9999px", "left:calc(0px - 9999px)",
            "translate(-9999px)", "translatex(-9999px)", "translate3d(-9999px,0,0)", "translate:-9999px"]


@pytest.mark.parametrize("declaration", _BOUNDED)
@pytest.mark.parametrize("before", ["x", "9", "_", "-", "\u00e9", DOTTED_I, KELVIN, "x-", "--"])
def test_names_inside_longer_names_are_not_triggers(before: str, declaration: str) -> None:
    html = f'<p style="{before}{declaration}">Text</p>'
    assert not _assert_sound(html)
    # A rejected name does not stop the search for the next one.
    assert may_contain_hidden_html(f'<p style="{before}{declaration}; {declaration}">Text</p>')


@pytest.mark.parametrize("declaration", _BOUNDED)
@pytest.mark.parametrize("before", ["", " ", ";", "\n", "\t", ":", "}", ")", ",", "\u2014", "\u00a0"])
def test_names_after_punctuation_are_triggers(before: str, declaration: str) -> None:
    assert may_contain_hidden_html(f'<p style="{before}{declaration}">Text</p>')
    assert may_contain_hidden_html(f'<p style="{before}{declaration.upper()}">Text</p>')


@pytest.mark.parametrize("declaration", _BOUNDED)
def test_names_at_the_very_start_are_triggers(declaration: str) -> None:
    assert may_contain_hidden_html(declaration)


@pytest.mark.parametrize(("html", "expected"), [
    ("<p>hidden</p>", True), ("<p>unhidden</p>", False), ("<p>hiddenly</p>", False),
    ("<p>un-hidden</p>", True), ("<p>unhidden hidden</p>", True),
    ("<p>clip</p>", True), ("<p>eclipse clips</p>", False), ("<p>clip-path</p>", True), ("<p>paper-clip</p>", True),
    ('<p style="inset:0">x</p>', True), ('<p style="inset-block-start : 0">x</p>', True),
    ('<p class="inset-box">x</p>', False), ('<p class="inset-box" style="inset-inline:0">x</p>', True),
    ("<titles>x</titles>", False), ("<TITLE>x</TITLE>", True), ("<p>title</p>", False),
    ('<p style="margin:0 left">x</p>', False), ('<p style="margin-right:-5px">x</p>', False),
    ('<p style="background:url(a/b)">x</p>', False), ('<p style="a:/* */b">x</p>', True),
    ('<p style="a:\\62">x</p>', True), ("<p style='a:&#98;'>x</p>", True), ("<p style=a:b>x</p>", True),
    ('<p style="color:rgb(20 30 40)">Caption</p>', False),
])
def test_trigger_boundaries(html: str, expected: bool) -> None:
    assert _assert_sound(html) is expected


# --- The promise, and the scan it is held to -----------------------------


_PIECES = [
    "display", "hidden", "mso-hide", "opacity", "visibility", "collapse", "content-visibility", "left", "top", "margin",
    "margin-left", "margin-top", "text-indent", "scale", "matrix", "matrix3d", "translate", "translatex", "translate3d",
    "zoom", "filter", "-webkit-", "mask", "mask-image", "inset", "inset-", "inset-block", "clip", "clip-path",
    "-webkit-text-fill-color", "transparent", "currentcolor", "rgba", "hsla", "font", "font-size", "none", "calc(",
    "style=", 'style="', "style='", '<p style="', "<title", "<rp", "<td", "<p ", "<font ", "<table ", "</p>", "text",
    "background", "background-color", "bgcolor", "color", "color:#fff", "background:#fff", "bgcolor=white", "color=white",
    ":", ":", ":", "=", ";", "(", ")", "-", '"', "'", ">", " ", "\n", "\u00a0", "&", "\\", "/", "/*", "*/", "_", "9", "x",
    "-9999px", "0", "\u00e9", "\u2014", DOTTED_I, DOTLESS_I, LONG_S, KELVIN,
]
_SPELLINGS = {"i": "I" + DOTTED_I + DOTLESS_I, "s": "S" + LONG_S, "k": "K" + KELVIN}


def _random_documents(count: int) -> list[str]:
    rng = random.Random(21)

    def spell(piece: str) -> str:
        if rng.random() < 0.7:
            return piece
        return "".join(rng.choice(_SPELLINGS.get(c, c + c.upper()[:1])) if rng.random() < 0.3 else c for c in piece)

    return ["".join(spell(rng.choice(_PIECES)) for _ in range(rng.randrange(1, 14))) for _ in range(count)]


def test_stage_one_finds_exactly_what_the_reference_scan_finds() -> None:
    bodies = [html for _name, html in _bench_html()]
    found = {True: 0, False: 0}
    for html in [*bodies, *_random_documents(20_000)]:
        expected = _REFERENCE_RE.search(html) is not None
        assert _has_hidden_trigger(_fold_case(html)) is expected, ascii(html[:200])
        found[expected] += 1
    assert min(found.values()) > 4_000


def test_false_means_the_walk_is_a_no_op_on_benchmark_mail() -> None:
    bodies = _bench_html()
    assert len(bodies) >= 78
    ruled_out = [name for name, html in bodies if not _assert_sound(html)]
    # The pre-check is worth its time only while it rules out ordinary mail.
    assert len(ruled_out) >= 36
    assert "gmail-html__webhook-thread-4.eml" in ruled_out


def test_false_means_the_walk_is_a_no_op_on_synthetic_documents() -> None:
    ruled_out = sum(not _assert_sound(html) for html in _random_documents(6_000))
    assert ruled_out > 1_000


# --- Time ----------------------------------------------------------------


@pytest.mark.parametrize("unit", [
    'style="a:1" ', 'style="', "style='", 'style="/" ', "style ", "scal", "clip_", "eclipse ", "color:", "color ",
    "color=red ", "background ", "text ", "link", "inset-", "inset ", "xleft:a", "left:a", "left ", "margin-left:a",
    "margin:0 0 ", "margin:", "translate", "hidden_", "font ", "opacity ", "<t", "<title_", "currentcolors", "/", " ",
    DOTTED_I, DOTTED_I + "left:a",
])
def test_benign_repetition_takes_linear_time(unit: str) -> None:
    html = "<p>" + unit * 100_000
    _found, elapsed = reference_seconds(lambda: may_contain_hidden_html(html), repeats=1)
    assert elapsed < 1.0


# --- Security regressions surfaced by cross-family review (H1-H3) --------


@pytest.mark.parametrize("html", [
    '<p style="margin:0 -9999px">SAMPLE</p>',
    '<p style="margin:0 0 0 -9999px">SAMPLE</p>',
    '<p style="margin:0 calc(0px - 9999px)">SAMPLE</p>',
    "<style>p{margin:0 -9999px}</style><p>SAMPLE</p>",
    "<style>p{margin:/*:*/ 0 -9999px}</style><p>SAMPLE</p>",
    "<style>p{color:#0000}</style><p>SAMPLE</p>color:",
    "<body id=color:x text=red bgcolor=red>SAMPLE</body>",
    '<body text=\u00a0red bgcolor="#00ed00">SAMPLE</body>',
    '<body text="\u00a0red" bgcolor="#00ed00">SAMPLE</body>',
    '<body text=\x0bred bgcolor="#00ed00">SAMPLE</body>',
])
def test_hidden_precheck_closes_shorthand_overlap_and_nbsp_bypasses(html: str) -> None:
    from dead_letter.core import convert_bytes

    assert may_contain_hidden_html(html) is True
    assert _walk(html) == (True, 1)
    eml = (
        "From: a@example.test\r\nTo: b@example.test\r\nSubject: s\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html
    ).encode("utf-8")
    out = convert_bytes(eml)
    assert out.success
    assert "SAMPLE" not in out.markdown


def test_benign_positive_margin_shorthand_stays_ruled_out() -> None:
    assert not may_contain_hidden_html('<p style="margin:0; margin:10px 20px; margin:0 auto">Hello</p>')


@pytest.mark.parametrize("name", ["style", "opacity", "left", "left:", "translate", "inset", "color", "display:"])
def test_long_whitespace_after_a_name_takes_linear_time(name: str) -> None:
    html = f"<p>{name}" + " " * 200_000 + "x"
    _found, elapsed = reference_seconds(lambda: may_contain_hidden_html(html), repeats=1)
    assert elapsed < 1.0


def test_precheck_costs_less_than_the_walk_it_saves() -> None:
    ruled_out = [html for _name, html in _bench_html() if not may_contain_hidden_html(html)]

    def precheck() -> None:
        for html in ruled_out * 5:
            may_contain_hidden_html(html)

    def walk() -> None:
        for html in ruled_out * 5:
            _walk(html)

    assert reference_seconds(precheck, repeats=5)[1] < reference_seconds(walk, repeats=5)[1]
