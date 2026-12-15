"""HTML presentational colour attributes follow the legacy colour rules (#374).

``font color``, ``body text`` and ``bgcolor`` are parsed with the HTML "rules for
parsing a legacy colour value": no alpha channel, and ``transparent`` is ignored.
CSS colours (style attributes, style sheets) keep CSS parsing, alpha included.
"""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.core import _html_parser, convert
from dead_letter.core.hidden_text import (
    REASON_COLOR_TRANSPARENT,
    REASON_MATCHING_BG_COLOR,
    HiddenTextStats,
    _parse_legacy_color,
    strip_hidden_from_tree,
    strip_hidden_html,
)


def _strip(fragment: str) -> tuple[str, HiddenTextStats]:
    stats = HiddenTextStats()
    html = f"<html><body><p>Visible greeting.</p>{fragment}</body></html>"
    return strip_hidden_html(html, stats), stats


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Worked results of the WHATWG steps.
        ("transparent", None),
        (" TransParent\t", None),
        ("", None),
        ("#ffffff00", (255, 255, 0, 1.0)),
        ("#fff0", (255, 240, 0, 1.0)),
        ("#0000", (0, 0, 0, 1.0)),
        ("#fff", (255, 255, 255, 1.0)),
        ("#ABC", (170, 187, 204, 1.0)),
        ("White", (255, 255, 255, 1.0)),
        ("ffffff", (255, 255, 255, 1.0)),
        ("chucknorris", (192, 0, 0, 1.0)),
        ("#1234567890abcdef", (18, 120, 205, 1.0)),
        ("#00000000ff00000000ff00000000ff", (255, 255, 255, 1.0)),
        ("   ", (0, 0, 0, 1.0)),
    ],
)
def test_legacy_colour_parsing_follows_html_rules(value: str, expected: tuple | None) -> None:
    assert _parse_legacy_color(value) == expected


@pytest.mark.parametrize(
    "fragment",
    [
        '<p><font color="transparent">VISIBLE_TEXT</font></p>',
        '<p><font color="#ffffff00">VISIBLE_TEXT</font></p>',
        '<p><font color="#fff0">VISIBLE_TEXT</font></p>',
        '<p><font color="#0000">VISIBLE_TEXT</font></p>',
        # Opaque yellow / black on a declared white background stay readable.
        '<table><tr><td bgcolor="#ffffff"><font color="#ffffff00">VISIBLE_TEXT</font></td></tr></table>',
        '<table><tr><td bgcolor="#ffffff"><font color="#0000">VISIBLE_TEXT</font></td></tr></table>',
        # "transparent" is ignored, so the inherited (visible) colour applies.
        '<table><tr><td bgcolor="#ffffff"><font color="#000000">'
        '<font color="transparent">VISIBLE_TEXT</font></font></td></tr></table>',
        '<table><tr><td bgcolor="transparent"><font color="#ffffff">VISIBLE_TEXT</font></td></tr></table>',
    ],
)
def test_legacy_colour_values_a_reader_sees_are_kept(fragment: str) -> None:
    out, stats = _strip(fragment)

    assert "VISIBLE_TEXT" in out
    assert stats.count == 0


@pytest.mark.parametrize(
    "fragment",
    [
        '<table><tr><td bgcolor="#ffffff"><font color="#ffffff">SECRET_PAYLOAD</font></td></tr></table>',
        '<table><tr><td bgcolor="white"><font color="#FFF">SECRET_PAYLOAD</font></td></tr></table>',
        '<table><tr><td bgcolor="ffffff"><font color=" #fefefe ">SECRET_PAYLOAD</font></td></tr></table>',
        '<table><tr><td bgcolor="#000000"><font color="#0000">SECRET_PAYLOAD</font></td></tr></table>',
        '<table bgcolor="#ffff00"><tr><td><font color="#ffffff00">SECRET_PAYLOAD</font></td></tr></table>',
    ],
)
def test_legacy_colours_equal_to_the_background_are_still_stripped(fragment: str) -> None:
    out, stats = _strip(fragment)

    assert "SECRET_PAYLOAD" not in out
    assert "Visible greeting." in out
    assert REASON_MATCHING_BG_COLOR in stats.reasons


def test_body_text_attribute_uses_legacy_rules() -> None:
    stats = HiddenTextStats()
    hidden = '<html><body bgcolor="#000000" text="#0000"><p>SECRET_PAYLOAD</p></body></html>'
    assert "SECRET_PAYLOAD" not in strip_hidden_html(hidden, stats)
    assert REASON_MATCHING_BG_COLOR in stats.reasons

    stats = HiddenTextStats()
    shown = '<html><body bgcolor="#ffffff" text="#ffffff00"><p>VISIBLE_TEXT</p></body></html>'
    assert "VISIBLE_TEXT" in strip_hidden_html(shown, stats)
    assert stats.count == 0


@pytest.mark.parametrize(
    "fragment",
    [
        '<p><span style="color:#ffffff00">SECRET_PAYLOAD</span></p>',
        '<p><span style="color:#fff0">SECRET_PAYLOAD</span></p>',
        '<p><span style="color:transparent">SECRET_PAYLOAD</span></p>',
        # A CSS colour overrides the presentational attribute and keeps its alpha.
        '<p><font color="#0000ff" style="color:#0000">SECRET_PAYLOAD</font></p>',
        '<style>.x{color:#ffffff00}</style><p class="x">SECRET_PAYLOAD</p>',
    ],
)
def test_css_colours_keep_alpha(fragment: str) -> None:
    out, stats = _strip(fragment)

    assert "SECRET_PAYLOAD" not in out
    assert REASON_COLOR_TRANSPARENT in stats.reasons


def test_convert_keeps_font_text_with_legacy_only_colour_values(tmp_path: Path) -> None:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Legacy colours"
    msg.set_content(
        "<p>Start.</p><p>"
        '<font color="transparent">ONE</font> '
        '<font color="#ffffff00">TWO</font> '
        '<font color="#0000">THREE</font> '
        '<font color="#0000ff">FOUR</font>'
        "</p>",
        subtype="html",
    )
    eml = tmp_path / "message.eml"
    eml.write_bytes(bytes(msg))

    result = convert(eml, output=tmp_path / "message.md")

    assert result.success, result.error
    assert result.output is not None
    body = result.output.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    assert "ONE TWO THREE FOUR" in body


def test_legacy_colour_parsing_bounds_long_values() -> None:
    # Only the first 128 characters (after stripping) affect the result.
    value = "#" + "0" * 126 + "f" + "x" * 1_000_000
    assert _parse_legacy_color(value) == (0, 0, 240, 1.0)
    assert _parse_legacy_color("  red" + " " * 1_000_000) == (255, 0, 0, 1.0)
    assert _parse_legacy_color("\U0001F600" * 1_000_000) == (0, 0, 0, 1.0)


_LONG_LEGACY = "#" + "0" * 63 + "ab" * 30


def _walk_only(html: str) -> str:
    tree = _html_parser.parse_html(html)
    strip_hidden_from_tree(tree, HiddenTextStats())
    return tree.body.html


def _convert_body(tmp_path: Path, html: str) -> str:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "Pre-check"
    msg.set_content(html, subtype="html")
    eml = tmp_path / "message.eml"
    eml.write_bytes(bytes(msg))
    result = convert(eml, output=tmp_path / "message.md")
    assert result.success, result.error
    assert result.output is not None
    return result.output.read_text(encoding="utf-8").split("\n---\n", 1)[1]


def _hex(color: tuple | None) -> str:
    assert color is not None
    return "#%02x%02x%02x" % color[:3]


@pytest.mark.parametrize(
    ("fg_attr", "bg"),
    [
        # Whitespace-only is black under the legacy rules.
        ('color=" "', "#000000"),
        ("color='\t'", "#000000"),
        # A value with inner whitespace: its prefix "#ff" names another colour.
        ('color="#ff ff ff"', "#ffffff"),
        # Longer than the pre-check's 64-character window.
        (f'color="{_LONG_LEGACY}"', _hex(_parse_legacy_color(_LONG_LEGACY))),
        # A character reference: the walk sees the decoded value.
        ('color="&#35;ffffff"', "#ffffff"),
    ],
)
def test_precheck_never_skips_a_walk_that_strips_legacy_colours(
    tmp_path: Path, fg_attr: str, bg: str
) -> None:
    html = (
        "<p>Visible greeting.</p>"
        f'<table><tr><td bgcolor="{bg}"><font {fg_attr}>SECRET_PAYLOAD</font></td></tr></table>'
    )
    assert "SECRET_PAYLOAD" not in _walk_only(html)

    stripped, stats = _strip(html)
    assert "SECRET_PAYLOAD" not in stripped
    assert REASON_MATCHING_BG_COLOR in stats.reasons
    body = _convert_body(tmp_path, html)
    assert "SECRET_PAYLOAD" not in body
    assert "Visible greeting." in body


def test_long_legacy_value_prefix_names_another_colour() -> None:
    # Guards the parametrized case above: the 64-character prefix differs.
    assert _parse_legacy_color(_LONG_LEGACY[:64]) != _parse_legacy_color(_LONG_LEGACY)
