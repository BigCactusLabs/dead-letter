"""Issue #389: CSS invisible-text carriers that depend on ancestor state.

Low opacity (multiplied down the tree), off-screen absolute/fixed position
(offsets carried down the tree), and zero scale on transformable elements.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.hidden_text import (
    REASON_DISPLAY_NONE,
    REASON_OFFSCREEN_POSITION,
    REASON_OPACITY_LOW,
    REASON_OPACITY_ZERO,
    REASON_TRANSFORM_SCALE_LOW,
    REASON_TRANSFORM_SCALE_ZERO,
    REASON_VISIBILITY_HIDDEN,
    HiddenTextStats,
    may_contain_hidden_html,
    strip_hidden_html,
)
from tests.timing import reference_seconds

PAYLOAD = "SECRET_PAYLOAD"
KEEP = "KEEP_TEXT"


def _strip(html: str) -> tuple[str, HiddenTextStats]:
    stats = HiddenTextStats()
    return strip_hidden_html(html, stats), stats


def _assert_stripped(html: str, reason: str, count: int = 1) -> str:
    assert may_contain_hidden_html(html) is True, html
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned, html
    assert stats.count == count, (html, stats.count)
    assert stats.reasons == {reason}, (html, stats.reasons)
    # Only a count and labels are reported, never the removed text.
    assert PAYLOAD not in repr(stats.as_diagnostics())
    return cleaned


def _assert_kept(html: str) -> None:
    cleaned, stats = _strip(html)
    assert PAYLOAD not in html or PAYLOAD in cleaned, html
    assert KEEP in cleaned, html
    assert stats.count == 0, (html, stats.reasons)


# --- Opacity -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("0", REASON_OPACITY_ZERO),
        ("0.0", REASON_OPACITY_ZERO),
        ("calc(0)", REASON_OPACITY_ZERO),
        ("0%", REASON_OPACITY_ZERO),
        ("-1", REASON_OPACITY_ZERO),  # clamped to 0
        ("-0.5%", REASON_OPACITY_ZERO),
        ("0.05", REASON_OPACITY_LOW),
        (".05", REASON_OPACITY_LOW),
        ("5%", REASON_OPACITY_LOW),
        ("1e-8", REASON_OPACITY_LOW),
        ("5e-2", REASON_OPACITY_LOW),
        ("5E-2", REASON_OPACITY_LOW),
        ("0.01", REASON_OPACITY_LOW),
        ("0.05 !important", REASON_OPACITY_LOW),
    ],
)
def test_low_opacity_is_stripped(value: str, reason: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="opacity:{value}">{PAYLOAD}</div>', reason)


@pytest.mark.parametrize(
    "value",
    ["0.06", "6%", "1", "100%", "0.5", "5", "1e0", "0px", "0.05px", "NaN", "inf", "0.05 0.05", "0.", "zero"],
)
def test_visible_or_invalid_opacity_is_kept(value: str) -> None:
    _assert_kept(f'<div style="opacity:{value}">{KEEP}</div>')


def test_nested_opacity_multiplies() -> None:
    # 0.2 * 0.2 = 0.04: stripped although each alone is visible.
    cleaned = _assert_stripped(
        f'<div style="opacity:0.2">{KEEP}<span style="opacity:0.2">{PAYLOAD}</span></div>', REASON_OPACITY_LOW
    )
    assert KEEP in cleaned
    # 0.2 * 0.25 = 0.05 exactly: stripped.
    _assert_stripped(
        f'<div style="opacity:0.2"><span style="opacity:25%">{PAYLOAD}</span></div>', REASON_OPACITY_LOW
    )
    # A child cannot raise the opacity its parent leaves it.
    _assert_kept(f'<div style="opacity:0.2"><span style="opacity:1">{KEEP}</span></div>')
    # Unstyled descendants keep the parent's product.
    _assert_kept(f'<div style="opacity:0.3"><p><b><span style="opacity:0.3">{KEEP}</span></b></p></div>')
    _assert_stripped(
        f'<div style="opacity:0.3"><p><b><span style="opacity:0.1">{PAYLOAD}</span></b></p></div>',
        REASON_OPACITY_LOW,
    )


def test_opacity_one_inside_low_parent_is_stripped() -> None:
    # The parent itself is at 0.04, so the whole subtree goes, child included.
    _assert_stripped(
        f'<div style="opacity:0.04"><span style="opacity:1">{PAYLOAD}</span></div>', REASON_OPACITY_LOW
    )
    html = (
        '<style>.outer{opacity:.2}.mid{opacity:.2}</style>'
        f'<div class="outer"><div class="mid"><span style="opacity:1">{PAYLOAD}</span></div></div>'
    )
    _assert_stripped(html, REASON_OPACITY_LOW)


def test_same_class_visible_under_one_parent_and_stripped_under_another() -> None:
    html = (
        "<html><head><style>.faint{opacity:0.2}</style></head><body>"
        f'<p class="faint">{KEEP}</p>'
        f'<div class="faint"><p class="faint">{PAYLOAD}</p></div>'
        "</body></html>"
    )
    cleaned = _assert_stripped(html, REASON_OPACITY_LOW)
    assert KEEP in cleaned


@pytest.mark.parametrize(
    ("sheet", "inline", "hidden"),
    [
        (".x{opacity:0.05}", "", True),
        (".x{opacity:0.05}", "opacity:1", False),  # inline wins
        (".x{opacity:0.05 !important}", "opacity:1", True),  # important sheet wins
        (".x{opacity:1}", "opacity:0.05", True),
        (".x{opacity:1 !important}", "opacity:0.05", False),
        (".x{opacity:1 !important}", "opacity:0.05 !important", True),  # important inline wins
        (".x{opacity:0.05}", "opacity:bogus", True),  # an invalid declaration is dropped
        ("", "opacity:0.05;opacity:1px", True),
        ("", "opacity:0.05 !important;opacity:1", True),
    ],
)
def test_opacity_cascade(sheet: str, inline: str, hidden: bool) -> None:
    html = f'<style>{sheet}</style><p>Visible.</p><div class="x" style="{inline}">{PAYLOAD}{KEEP}</div>'
    if hidden:
        _assert_stripped(html, REASON_OPACITY_LOW)
    else:
        _assert_kept(html)


# --- Off-screen position -------------------------------------------------


@pytest.mark.parametrize(
    "style",
    [
        "position:absolute;left:-1000px",
        "position:absolute;left:-10000px",
        "position:absolute;top:-10000px",
        "position:fixed;left:-1000px",
        "position:absolute;left:-62.5em",  # 62.5 * 16 = 1000
        "position:absolute;left:-62.5rem",
        "position:absolute;left:-750pt",  # 750 * 96/72 = 1000
        "position:absolute;top:-10.42in",
        "position:absolute;left:-1e4px",
        "POSITION:ABSOLUTE;LEFT:-1000PX",
        "left:-1000px;position:absolute",
        "position:absolute;left:-1000px !important",
    ],
)
def test_offscreen_position_is_stripped(style: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION)


@pytest.mark.parametrize("style", ["position:absolute;left:calc(-10000px)", "position:relative;left:-10000px"])
def test_constant_offscreen_length(style: str) -> None:
    _assert_stripped(f'<div style="{style}">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION)


@pytest.mark.parametrize(
    "style",
    [
        "position:absolute;left:-999px",
        "position:absolute;left:-62em",  # 992px
        "position:absolute;left:-749pt",
        "position:absolute;top:-10.41in",
        "position:absolute;left:-100%",
        "position:absolute;left:-10000vw",
        "position:absolute;left:auto",
        "position:static;left:-10000px",
        "position:sticky;top:-10000px",
        "left:-10000px",
        "position:absolute;left:-10000px;left:calc(1px)",
        # F9: only a unitless zero is a length; a nonzero unitless offset is dropped.
        "position:absolute;left:-1000",
        "position:absolute;top:-10000",
        "position:fixed;left:-1e4",
    ],
)
def test_onscreen_or_unknown_position_is_kept(style: str) -> None:
    _assert_kept(f'<div style="{style}">{KEEP}</div>')


def test_offsets_accumulate_through_absolute_ancestors() -> None:
    html = (
        '<div style="position:absolute;left:-600px">'
        f'{KEEP}<p><span style="position:absolute;left:-400px">{PAYLOAD}</span></p></div>'
    )
    cleaned = _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    assert KEEP in cleaned
    # A static descendant stays where its positioned ancestor is; a relative one can move back.
    _assert_stripped(
        f'<div style="position:absolute;left:-5000px"><p style="left:9000px">{PAYLOAD}</p></div>',
        REASON_OFFSCREEN_POSITION,
    )
    _assert_kept(
        f'<div style="position:absolute;left:-5000px"><p style="position:relative;left:9000px">{KEEP}</p></div>',
    )


def test_positioned_descendant_can_bring_text_back_on_screen() -> None:
    # A fixed child is placed against the viewport, not the off-screen parent.
    html = (
        f'<div style="position:absolute;left:-10000px">{PAYLOAD}'
        f'<span style="position:fixed;left:0;top:0">{KEEP}</span></div>'
    )
    cleaned = _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    assert KEEP in cleaned
    # An absolute child offset back on screen.
    html = (
        f'<div style="position:absolute;left:-10000px">{PAYLOAD}'
        f'<div style="position:absolute;left:10000px">{KEEP}</div></div>'
    )
    cleaned = _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    assert KEEP in cleaned
    # A fixed child that is itself off screen stays hidden.
    html = (
        f'<div style="position:absolute;left:0">{KEEP}'
        f'<span style="position:fixed;top:-2000px">{PAYLOAD}</span></div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)


def test_fixed_child_inside_transformed_offscreen_parent_is_stripped() -> None:
    # A transformed ancestor is the containing block for position:fixed.
    for transform in (
        "transform:translateX(0)", "transform:rotate(0deg)", "scale:1", "translate:0", "rotate:45deg",
    ):
        html = (
            f'<p>{KEEP}</p><div style="position:absolute;left:-10000px;{transform}">'
            f'<span style="position:fixed;left:0;top:0">{PAYLOAD}</span></div>'
        )
        _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    # An invalid transform establishes nothing.
    html = (
        '<div style="position:absolute;left:-10000px;transform:bogus(1)">'
        f'<span style="position:fixed;left:0">{KEEP}</span></div>'
    )
    _assert_kept(html)


def test_fixed_child_is_placed_against_the_nearest_transformed_ancestor() -> None:
    # F5: an on-screen transformed grandparent contains the fixed child, so
    # its left:0 is on screen although the parent between them is not.
    html = (
        f'<div style="transform:scale(1)"><div style="position:absolute;left:-10000px">{PAYLOAD}'
        f'<span style="position:fixed;left:0">{KEEP}</span></div></div>'
    )
    cleaned = _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    assert KEEP in cleaned
    # An off-screen transformed ancestor carries its fixed descendants off screen.
    html = (
        f'<p>{KEEP}</p><div style="position:absolute;left:-10000px;transform:scale(1)">'
        f'<div><p><span style="position:fixed;left:0">{PAYLOAD}</span></p></div></div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    # The fixed child's own offsets apply from that ancestor's position.
    html = (
        f'<p>{KEEP}</p><div style="position:absolute;top:-8000px;transform:scale(1)">'
        f'<span style="position:fixed;top:5000px">{PAYLOAD}</span></div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    html = (
        '<div style="position:absolute;top:-8000px;transform:scale(1)">'
        f'<span style="position:fixed;top:7500px">{KEEP}</span></div>'
    )
    _assert_kept(html)
    # The nearest transformed ancestor wins over a farther one.
    html = (
        '<div style="position:absolute;left:-10000px;transform:scale(1)">'
        '<div style="position:absolute;left:10000px;transform:scale(1)">'
        f'<span style="position:fixed;left:-500px">{KEEP}</span></div></div>'
    )
    _assert_kept(html)
    html = (
        f'<p>{KEEP}</p><div style="transform:scale(1)">'
        '<div style="position:absolute;left:-10000px;transform:rotate(1deg)">'
        f'<span style="position:fixed;left:0">{PAYLOAD}</span></div></div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    # A transform on a non-transformable inline box contains nothing.
    html = (
        '<div style="position:absolute;left:-10000px"><span style="transform:scale(1)">'
        f'<b style="position:fixed;left:0">{KEEP}</b></span></div>'
    )
    _assert_kept(html)


def test_offscreen_position_from_style_sheet() -> None:
    html = (
        "<style>.off{position:absolute;left:-5000px}.back{position:absolute;left:5000px}</style>"
        f'<p>{KEEP}</p><div class="off">{PAYLOAD}</div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    # Same class visible at the top and hidden under an off-screen parent.
    html = (
        "<style>.box{position:absolute;left:-600px}</style>"
        f'<div class="box">{KEEP}</div><div class="box"><div class="box">{PAYLOAD}</div></div>'
    )
    cleaned = _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    assert KEEP in cleaned


@pytest.mark.parametrize(
    ("sheet", "inline", "hidden"),
    [
        (".x{position:absolute;left:-5000px}", "", True),
        (".x{position:absolute;left:-5000px}", "position:static", False),
        (".x{position:absolute !important;left:-5000px}", "position:static", True),
        (".x{position:absolute;left:-5000px}", "left:0", False),
        (".x{position:absolute;left:-5000px !important}", "left:0", True),
        (".x{position:absolute;left:0 !important}", "left:-5000px !important", True),
        (".x{position:absolute;left:-5000px}", "position:bogus;left:bogus", True),
    ],
)
def test_offscreen_position_cascade(sheet: str, inline: str, hidden: bool) -> None:
    html = f'<style>{sheet}</style><p>Visible.</p><div class="x" style="{inline}">{PAYLOAD}{KEEP}</div>'
    if hidden:
        _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    else:
        _assert_kept(html)


@pytest.mark.parametrize(
    "html",
    [
        f'<div style="position:absolute;left:-5000px"><img src="https://example.com/a.png" alt="{PAYLOAD}"></div>',
        f'<img style="position:absolute;top:-5000px" src="https://example.com/a.png" alt="{PAYLOAD}">',
        f'<div style="position:absolute;left:-5000px"><img src="https://example.com/a.png" title="{PAYLOAD}"></div>',
        f"<style>.off{{position:absolute;left:-5000px}}</style><img class=off src=x.png alt={PAYLOAD}>",
    ],
)
def test_offscreen_image_is_removed_with_its_alt_text(html: str) -> None:
    # F1: html-to-markdown writes a surviving image's alt and title text.
    cleaned = _assert_stripped(f"<p>{KEEP}</p>{html}", REASON_OFFSCREEN_POSITION)
    assert "<img" not in cleaned


def test_offscreen_image_without_text_is_removed_but_not_counted() -> None:
    html = f'<div style="position:absolute;left:-5000px"><img src="cid:x" alt=" "></div><p>{KEEP}</p>'
    cleaned, stats = _strip(html)
    assert "<img" not in cleaned
    assert stats.count == 0


@pytest.mark.parametrize(
    "image_style",
    ["position:fixed;left:0", "position:absolute;left:10000px", "position:fixed;left:0;top:0"],
)
def test_image_repositioned_on_screen_is_kept(image_style: str) -> None:
    html = (
        '<div style="position:absolute;left:-10000px">'
        f'<img style="{image_style}" src="https://example.com/a.png" alt="{KEEP}"></div>'
    )
    cleaned, stats = _strip(html)
    assert "<img" in cleaned and KEEP in cleaned
    assert stats.count == 0


def test_offscreen_image_alt_text_never_reaches_markdown(tmp_path: Path) -> None:
    html = (
        f"<html><body><p>{KEEP}</p>"
        '<div style="position:absolute;left:-5000px">'
        '<img src="https://example.com/a.png" alt="ALT_PAYLOAD" title="TITLE_PAYLOAD"></div>'
        '<div style="position:absolute;left:-10000px">'
        '<img style="position:fixed;left:0" src="https://example.com/b.png" alt="FIXED_ALT"></div>'
        '<div style="position:absolute;left:-10000px">'
        '<img style="position:absolute;left:10000px" src="https://example.com/c.png" alt="BACK_ALT"></div>'
        "</body></html>"
    )
    eml = _write_eml(tmp_path, html)
    kept = convert(eml, output=tmp_path / "kept.md", options=ConvertOptions(strip_hidden_text=False))
    kept_md = Path(kept.output).read_text()
    for text in ("ALT_PAYLOAD", "TITLE_PAYLOAD", "FIXED_ALT", "BACK_ALT", KEEP):
        assert text in kept_md
    stripped = convert(eml, output=tmp_path / "stripped.md", options=ConvertOptions(strip_hidden_text=True))
    stripped_md = Path(stripped.output).read_text()
    assert "ALT_PAYLOAD" not in stripped_md and "TITLE_PAYLOAD" not in stripped_md
    for text in ("FIXED_ALT", "BACK_ALT", KEEP):
        assert text in stripped_md


# --- Zero scale ----------------------------------------------------------


@pytest.mark.parametrize(
    "style",
    [
        "transform:scale(0)",
        "transform:scale(0, 1)",
        "transform:scale(1, 0)",
        "transform:scale(0,1)",
        "transform:scaleX(0)",
        "transform:scaleY(0)",
        "transform:scale3d(0, 1, 1)",
        "transform:scale3d(1, 0, 1)",
        "transform:scale(0%)",
        "transform:scale(-0)",
        "transform:scale(0e0)",
        "transform:translate(10px, 5%) rotate(45deg) scale(0)",
        "transform:skew(10deg)scale(0)",
        "transform:matrix(1, 0, 0, 1, 0, 0) scaleX(0) perspective(100px)",
        "transform:scale(0) !important",
        "TRANSFORM:SCALEX(0)",
        "scale:0",
        "scale:0%",
        "scale:1 0",
        "scale:0 1",
        "scale:0 1 1",
        # F3: nested calls are tokenized, and a known zero axis beside them is kept.
        "transform:translate(calc(1px)) scale(0)",
        "transform:translate(calc(1px), calc(2% + 1px)) scale(0)",
        "transform:rotate(calc(10deg * 2)) scaleY(0)",
        "transform:translateX(min(1px, max(2px, 3px))) scale(0, 1)",
        "transform:translate(calc((1px + 2px) * 2)) scale3d(1, 0, 1)",
        "transform:scale(0) translate(calc(1px))",
        "transform:translate(calc(1px)) scale(0",  # closed at the end, as CSS does
    ],
)
def test_zero_scale_on_block_is_stripped(style: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>', REASON_TRANSFORM_SCALE_ZERO)


@pytest.mark.parametrize(
    "style",
    [
        "transform:scaleZ(0)",
        "transform:scale3d(1, 1, 0)",
        "transform:none",
        "transform:scale(0) invalid(1)",
        "transform:scale()",
        "transform:scale(0, 1, 2)",
        "transform:scale(0 1)",
        "transform:scale(0px)",
        "transform:scale(0),",
        "transform:none scale(0)",
        "transform:rotate(1px) scale(0)",
        # F3: every function in the list is validated, nested calls included.
        "transform:translate(calc(1px)) bogus(1)",
        "transform:translate(calc(1px)) scale(0) bogus(1)",
        "transform:translate(calc(bogus(1px))) scale(0)",
        # F3 (g2): empty math calls and wrong-dimension math arguments drop the transform.
        "transform:translate(calc()) scale(0)",
        "transform:translate(calc(1deg)) scale(0)",
        "transform:rotate(calc(1px)) scale(0)",
        "transform:scale(calc(1px)) scale(0)",
        # F2/F3 (g2): unresolved var()/env() may compute to none; never delete visible text.
        "transform:translate(var(--x)) scale(0)",
        "transform:scale(0) var(--more)",
        "transform:scale(0);transform:var(--more)",
        "transform:translate(calc(1px) 2px) scale(0)",
        "transform:translate(calc(1px)) scale(0))",
        "transform:scale(0)(1)",
        "transform:scale (0)",
        "transform:scale(0) bogus(1) var(--x)",  # computes to none
        "transform:scale(0;",
        "scale:none",
        "scale:1 1 0",
        "scale:0 1 1 1",
        "scale:0px",
    ],
)
def test_visible_or_invalid_scale_is_kept(style: str) -> None:
    _assert_kept(f'<div style="{style}">{KEEP}</div>')


@pytest.mark.parametrize("tag", ["span", "a", "b", "em", "strong", "font", "code", "label"])
def test_zero_scale_on_plain_inline_is_kept(tag: str) -> None:
    _assert_kept(f'<p><{tag} style="transform:scale(0)">{KEEP}</{tag}></p>')
    _assert_kept(f'<p><{tag} style="scale:0">{KEEP}</{tag}></p>')


@pytest.mark.parametrize(
    "style",
    [
        "display:inline-block;transform:scale(0)",
        "display:block;transform:scale(0)",
        "display:inline-flex;scale:0",
        "display:table-cell;transform:scaleX(0)",
        "position:absolute;transform:scale(0)",
        "float:left;transform:scale(0)",
    ],
)
def test_zero_scale_on_transformable_span_is_stripped(style: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><span style="{style}">{PAYLOAD}</span>', REASON_TRANSFORM_SCALE_ZERO)


def test_zero_scale_transformability_follows_display() -> None:
    # A div made inline is not transformable; a flex item is blockified.
    _assert_kept(f'<div style="display:inline;transform:scale(0)">{KEEP}</div>')
    _assert_kept(f'<div style="display:contents;transform:scale(0)">{KEEP}</div>')
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:flex"><span style="transform:scale(0)">{PAYLOAD}</span></div>',
        REASON_TRANSFORM_SCALE_ZERO,
    )
    for tag in ("p", "td", "li", "section", "table"):
        html = f'<table><tr><td>{KEEP}</td></tr></table><{tag} style="transform:scale(0)">{PAYLOAD}</{tag}>'
        if tag == "td":
            html = f'<table><tr><td>{KEEP}</td><td style="transform:scale(0)">{PAYLOAD}</td></tr></table>'
        elif tag == "li":
            html = f'<ul><li>{KEEP}</li><li style="transform:scale(0)">{PAYLOAD}</li></ul>'
        elif tag == "table":
            html = f'<p>{KEEP}</p><table style="transform:scale(0)"><tr><td>{PAYLOAD}</td></tr></table>'
        _assert_stripped(html, REASON_TRANSFORM_SCALE_ZERO)


def test_zero_scale_collapses_the_whole_subtree() -> None:
    html = (
        f'<p>{KEEP}</p><div style="transform:scale(0)">'
        f'<div style="transform:scale(100)"><span style="position:fixed;left:0">{PAYLOAD}</span></div></div>'
    )
    _assert_stripped(html, REASON_TRANSFORM_SCALE_ZERO)


@pytest.mark.parametrize(
    ("sheet", "inline", "hidden"),
    [
        (".x{transform:scale(0)}", "", True),
        (".x{transform:scale(0)}", "transform:none", False),
        (".x{transform:scale(0) !important}", "transform:none", True),
        (".x{transform:none !important}", "transform:scale(0)", False),
        (".x{transform:scale(0)}", "transform:scale(0) bogus(1)", True),  # invalid inline is dropped
        (".x{transform:scale(0)}", "transform:translate(calc(1px)) bogus(1)", True),
        (".x{transform:scale(0)}", "transform:translate(calc(1px))", False),
        (".x{scale:0}", "", True),
        (".x{scale:0}", "scale:1", False),
        (".x{scale:0 !important}", "scale:1", True),
        (".x{display:inline}", "transform:scale(0)", False),
        (".x{display:block !important}", "display:inline;transform:scale(0)", True),
    ],
)
def test_zero_scale_cascade(sheet: str, inline: str, hidden: bool) -> None:
    html = f'<style>{sheet}</style><p>Visible.</p><div class="x" style="{inline}">{PAYLOAD}{KEEP}</div>'
    if hidden:
        _assert_stripped(html, REASON_TRANSFORM_SCALE_ZERO)
    else:
        _assert_kept(html)


def test_existing_subtree_reasons_take_precedence() -> None:
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:none;opacity:0;transform:scale(0)">{PAYLOAD}</div>',
        REASON_DISPLAY_NONE,
    )


# --- Transformability (F7) and display/float validation (F8) -------------


@pytest.mark.parametrize("tag", ["o:p", "v:textbox", "custom-tag", "x-y", "nobr", "ruby"])
def test_zero_scale_on_unknown_or_custom_inline_tag_is_kept(tag: str) -> None:
    # Unknown and custom tags default to display: inline, which takes no transform.
    _assert_kept(f'<p><{tag} style="transform:scale(0)">{KEEP}</{tag}></p>')
    _assert_kept(f'<p><{tag} style="scale:0">{KEEP}</{tag}></p>')


@pytest.mark.parametrize(
    "style",
    ["display:block;transform:scale(0)", "position:absolute;transform:scale(0)", "float:left;scale:0"],
)
def test_zero_scale_on_blockified_custom_tag_is_stripped(style: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><o:p style="{style}">{PAYLOAD}</o:p>', REASON_TRANSFORM_SCALE_ZERO)


def test_zero_scale_on_custom_tag_in_flex_container_is_stripped() -> None:
    html = f'<p>{KEEP}</p><div style="display:flex"><o:p style="transform:scale(0)">{PAYLOAD}</o:p></div>'
    _assert_stripped(html, REASON_TRANSFORM_SCALE_ZERO)


@pytest.mark.parametrize(
    "style",
    ["display:inline;transform:scale(0)", "transform:scale(0)", "display:inline;scale:1 0", "display:inline flow;scale:0"],
)
def test_zero_scale_on_replaced_element_applies_at_any_display(style: str) -> None:
    html = f'<p>{KEEP}</p><img style="{style}" src="https://example.com/a.png" alt="{PAYLOAD}">'
    assert may_contain_hidden_html(html)
    cleaned, _stats = _strip(html)
    assert "<img" not in cleaned and PAYLOAD not in cleaned and KEEP in cleaned
    _assert_stripped(
        f'<p>{KEEP}</p><button style="{style}">{PAYLOAD}</button>', REASON_TRANSFORM_SCALE_ZERO
    )


@pytest.mark.parametrize(
    ("style", "hidden"),
    [
        ("display:block;display:bogus;transform:scale(0)", True),
        ("display:block;display:block inline;transform:scale(0)", True),
        ("display:block;display:inline-box;transform:scale(0)", True),
        ("display:block !important;display:bogus !important;transform:scale(0)", True),
        ("display:inline flow-root;transform:scale(0)", True),
        ("display:block flow;transform:scale(0)", True),
        ("display:flow-root;transform:scale(0)", True),
        ("display:list-item;transform:scale(0)", True),
        ("display:inline-block;display:var(--d);transform:scale(0)", False),
        ("display:inline flow;transform:scale(0)", False),
        ("display:inline list-item;transform:scale(0)", False),
        ("display:ruby;transform:scale(0)", False),
        ("display:inline-block;display:initial;transform:scale(0)", False),
        ("float:left;float:bogus;transform:scale(0)", True),
        ("float:right;float:top;transform:scale(0)", True),
        ("float:inline-start;transform:scale(0)", True),
        ("float:left;float:none;transform:scale(0)", False),
        ("float:bogus;transform:scale(0)", False),
    ],
)
def test_invalid_display_or_float_never_displaces_a_valid_one(style: str, hidden: bool) -> None:
    html = f'<p>Visible.</p><span style="{style}">{PAYLOAD}{KEEP}</span>'
    if hidden:
        _assert_stripped(html, REASON_TRANSFORM_SCALE_ZERO)
    else:
        _assert_kept(html)


def test_display_on_block_elements_is_validated() -> None:
    _assert_kept(f'<div style="display:inline;display:blockk;transform:scale(0)">{KEEP}</div>')
    _assert_kept(f'<div style="display:initial;transform:scale(0)">{KEEP}</div>')
    _assert_kept(f'<div style="display:unset;transform:scale(0)">{KEEP}</div>')
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:revert;transform:scale(0)">{PAYLOAD}</div>',
        REASON_TRANSFORM_SCALE_ZERO,
    )
    # A dropped display value cannot cancel display:none either.
    _assert_stripped(f'<p>{KEEP}</p><div style="display:none;display:bogus">{PAYLOAD}</div>', REASON_DISPLAY_NONE)
    _assert_stripped(
        f'<style>.x{{display:none}}</style><p>{KEEP}</p><div class=x style="display:nonee">{PAYLOAD}</div>',
        REASON_DISPLAY_NONE,
    )
    _assert_kept(f'<div style="display:none;display:block">{KEEP}</div>')


def test_display_contents_passes_the_flex_context_through() -> None:
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:flex"><div style="display:contents">'
        f'<span style="transform:scale(0)">{PAYLOAD}</span></div></div>',
        REASON_TRANSFORM_SCALE_ZERO,
    )
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:grid"><div style="display:contents"><b style="display:contents">'
        f'<span style="scale:0">{PAYLOAD}</span></b></div></div>',
        REASON_TRANSFORM_SCALE_ZERO,
    )
    # Without a flex/grid parent the inline span stays untransformable.
    _assert_kept(
        f'<div style="display:block"><div style="display:contents">'
        f'<span style="transform:scale(0)">{KEEP}</span></div></div>'
    )
    # Only the children of the contents box become items, not their descendants.
    _assert_kept(
        f'<div style="display:flex"><div style="display:contents"><p>'
        f'<span style="transform:scale(0)">{KEEP}</span></p></div></div>'
    )
    # The contents box has no box of its own to scale.
    _assert_kept(f'<div style="display:flex"><span style="display:contents;transform:scale(0)">{KEEP}</span></div>')


# --- rotate / translate longhands (F6) ----------------------------------


@pytest.mark.parametrize(
    "longhand",
    [
        "rotate:45deg",
        "rotate:x 45deg",
        "rotate:45deg z",
        "rotate:1 1 1 45deg",
        "rotate:45deg 0 0 1",
        "rotate:calc(45deg)",
        "rotate:45deg;rotate:bogus",
        "translate:10px",
        "translate:10px 20%",
        "translate:1px 2px 3px",
        "translate:0",
        "translate:calc(1px) 2px",
        "translate:1px;translate:5",
    ],
)
def test_valid_rotate_or_translate_contains_fixed_children(longhand: str) -> None:
    html = (
        f'<p>{KEEP}</p><div style="position:absolute;left:-10000px;{longhand}">'
        f'<span style="position:fixed;left:0">{PAYLOAD}</span></div>'
    )
    _assert_stripped(html, REASON_OFFSCREEN_POSITION)


@pytest.mark.parametrize(
    "longhand",
    [
        "rotate:0",  # the rotate property takes no unitless zero angle
        "rotate:45",
        "rotate:45px",
        "rotate:x y 45deg",
        "rotate:1 1 45deg",
        "rotate:bogus",
        "rotate:bogus(1)",
        "rotate:none",
        "rotate:45deg;rotate:none",
        "rotate:var(--r)",  # unresolved var() may compute to none; keep visible fixed child
        "translate:var(--t)",
        "scale:var(--s)",
        "rotate:calc(1px)",
        "translate:calc(1deg)",
        "translate:1px 2px 3%",
        "translate:1px 2px 3px 4px",
        "translate:10deg",
        "translate:5",
        "translate:nope(1)",
        "translate:none",
    ],
)
def test_invalid_rotate_or_translate_contains_nothing(longhand: str) -> None:
    html = (
        f'<div style="position:absolute;left:-10000px;{longhand}">'
        f'<span style="position:fixed;left:0">{KEEP}</span></div>'
    )
    _assert_kept(html)


# --- Cascade validity of function values (F2) and offsets (F9) -----------


@pytest.mark.parametrize(
    ("style", "reason"),
    [
        ("opacity:0.05;opacity:bogus(1)", REASON_OPACITY_LOW),
        ("opacity:0.05 !important;opacity:bogus(1) !important", REASON_OPACITY_LOW),
        ("opacity:0.05;opacity:calc(bogus(1))", REASON_OPACITY_LOW),
        ("opacity:0.05;opacity:calc(1))", REASON_OPACITY_LOW),
        ("opacity:0.05;opacity:calc(1) 1", REASON_OPACITY_LOW),
        ("opacity:0.05;opacity:(1)", REASON_OPACITY_LOW),
        ("opacity:0.05;opacity:calc (1)", REASON_OPACITY_LOW),
        ("position:absolute;left:-5000px;left:nope(1)", REASON_OFFSCREEN_POSITION),
        ("position:absolute;left:-5000px;left:calc(1px)px", REASON_OFFSCREEN_POSITION),
        ("position:absolute;left:-5000px !important;left:nope(1) !important", REASON_OFFSCREEN_POSITION),
        ("position:absolute;position:bogus(1);left:-5000px", REASON_OFFSCREEN_POSITION),
        ("position:absolute;top:-5000px;top:minimum(1px)", REASON_OFFSCREEN_POSITION),
        ("display:block;transform:scale(0);transform:nope(1)", REASON_TRANSFORM_SCALE_ZERO),
        ("display:block;scale:0;scale:bogus(1)", REASON_TRANSFORM_SCALE_ZERO),
        ("display:block;scale:0;scale:calc(1) bogus(1)", REASON_TRANSFORM_SCALE_ZERO),
        ("display:block;scale:0;scale:calc(bogus(1))", REASON_TRANSFORM_SCALE_ZERO),
    ],
)
def test_malformed_function_values_never_override(style: str, reason: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>', reason)


@pytest.mark.parametrize(
    "style",
    [
        "opacity:0.05;opacity:calc(1)",
        "opacity:0.05;opacity:min(1, 2)",
        "opacity:0.05;opacity:clamp(0.5, 1, 1)",
        "opacity:0.05;opacity:calc((1 + 1) / 2)",
        "opacity:0.05;opacity:calc(1 + max(0, 1))",
        "opacity:0.05;opacity:var(--o)",
        "opacity:0.05;opacity:calc(var(--o) * 1)",
        "opacity:0.05;opacity:env(--o, 1)",
        "opacity:0.05;opacity:calc(1",  # closed at the end of the style, as CSS does
        "position:absolute;left:-5000px;left:calc(1px)",
        "position:absolute;left:-5000px;left:max(1px, 2px)",
        "position:absolute;left:-5000px;left:var(--x)",
        "position:absolute;left:-5000px;position:var(--p)",
        "display:block;scale:0;scale:calc(1)",
        "display:block;scale:0;scale:var(--s)",
        "display:block;transform:scale(0);transform:translate(calc(1px))",
    ],
)
def test_valid_function_values_override(style: str) -> None:
    _assert_kept(f'<div style="{style}">{KEEP}</div>')


@pytest.mark.parametrize(
    ("style", "hidden"),
    [
        ("position:absolute;left:-5000px;left:0", False),
        ("position:absolute;left:-5000px;left:-0", False),
        ("position:absolute;left:-5000px;left:+0", False),
        ("position:absolute;left:-5000px;left:0.0", False),
        ("position:absolute;left:-5000px;left:0e5", False),
        ("position:absolute;left:-5000px;left:-1000", True),  # a nonzero unitless offset is dropped
        ("position:absolute;left:-5000px;left:5", True),
        ("position:absolute;top:-5000px;top:1", True),
    ],
)
def test_only_a_unitless_zero_offset_is_valid(style: str, hidden: bool) -> None:
    html = f'<p>Visible.</p><div style="{style}">{PAYLOAD}{KEEP}</div>'
    if hidden:
        _assert_stripped(html, REASON_OFFSCREEN_POSITION)
    else:
        _assert_kept(html)


# --- Off-screen text-indent cancelled by <br> (F4) -----------------------

_INDENT = "text-indent:-9999px;overflow:hidden;white-space:nowrap"


@pytest.mark.parametrize(
    ("hider", "reason", "count"),
    [
        ("opacity:0", REASON_OPACITY_ZERO, 1),
        ("opacity:0.03", REASON_OPACITY_LOW, 1),
        ("transform:scale(0)", REASON_TRANSFORM_SCALE_ZERO, 1),
        ("scale:1 0", REASON_TRANSFORM_SCALE_ZERO, 1),
        ("position:absolute;left:-5000px", REASON_OFFSCREEN_POSITION, 2),
        ("visibility:hidden", REASON_VISIBILITY_HIDDEN, 2),
    ],
)
def test_br_cancelled_offscreen_indent_keeps_other_hiding(hider: str, reason: str, count: int) -> None:
    html = f'<p>{KEEP}</p><div style="{_INDENT};{hider}">{PAYLOAD}<br>{PAYLOAD}</div>'
    _assert_stripped(html, reason, count)
    html = f'<style>.i{{{_INDENT};{hider}}}</style><p>{KEEP}</p><div class=i>{PAYLOAD}<br>{PAYLOAD}</div>'
    _assert_stripped(html, reason, count)


def test_br_cancelled_offscreen_indent_still_carries_state_to_children() -> None:
    _assert_kept(f'<div style="{_INDENT}">{KEEP}<br>{KEEP}</div>')
    html = (
        f'<div style="{_INDENT};opacity:0.2">{KEEP}<br>'
        f'<span style="opacity:0.2">{PAYLOAD}</span></div>'
    )
    cleaned = _assert_stripped(html, REASON_OPACITY_LOW)
    assert KEEP in cleaned


# --- opacity: inherit (F10) ----------------------------------------------


def test_opacity_inherit_multiplies_by_the_parent_own_opacity() -> None:
    # 0.2 * 0.2 = 0.04.
    _assert_stripped(
        f'<p>{KEEP}</p><div style="opacity:0.2"><span style="opacity:inherit">{PAYLOAD}</span></div>',
        REASON_OPACITY_LOW,
    )
    _assert_stripped(
        f'<style>.f{{opacity:0.2}}</style><p>{KEEP}</p><div class=f><span style="opacity:inherit">{PAYLOAD}</span></div>',
        REASON_OPACITY_LOW,
    )
    # The <p> between them has its own opacity, 1: 0.3 * 1.
    _assert_kept(f'<div style="opacity:0.3"><p><span style="opacity:inherit">{KEEP}</span></p></div>')
    # An inherited opacity becomes the child's own: 0.3 * 0.3 * 0.3 = 0.027.
    html = (
        f'<div style="opacity:0.3">{KEEP}<span style="opacity:inherit">'
        f'<b style="opacity:inherit">{PAYLOAD}</b></span></div>'
    )
    cleaned = _assert_stripped(html, REASON_OPACITY_LOW)
    assert KEEP in cleaned
    # unset and initial are 1: opacity is not an inherited property.
    _assert_kept(f'<div style="opacity:0.2"><span style="opacity:unset">{KEEP}</span></div>')
    _assert_kept(f'<div style="opacity:0.2"><span style="opacity:initial">{KEEP}</span></div>')
    # inherit wins the cascade over an earlier own value.
    _assert_kept(f'<div><span style="opacity:0.01;opacity:inherit">{KEEP}</span></div>')


# --- Numeric precision and ASCII digits (F13) ----------------------------


@pytest.mark.parametrize(
    "value",
    [
        "0.0500000000005",
        "0.050000000000000000000000000000001",
        "5.0000000001%",
        "1e9999999999999999999999",  # past Decimal's exponent range: clamped to 1
        "\u0660",  # ARABIC-INDIC DIGIT ZERO is not a CSS digit
        "\u0660.\u0660\u0665",
        "\uff10",  # FULLWIDTH DIGIT ZERO
    ],
)
def test_opacity_just_above_the_limit_or_with_non_ascii_digits_is_kept(value: str) -> None:
    _assert_kept(f'<div style="opacity:{value}">{KEEP}</div>')


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("1e-400", REASON_OPACITY_LOW),  # tiny, not zero
        ("1e-9999999999999999999999", REASON_OPACITY_LOW),
        ("0e-400", REASON_OPACITY_ZERO),
        ("-1e999", REASON_OPACITY_ZERO),
        ("0.05000", REASON_OPACITY_LOW),
    ],
)
def test_extreme_opacity_numbers(value: str, reason: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="opacity:{value}">{PAYLOAD}</div>', reason)


def test_opacity_products_are_exact() -> None:
    for outer, inner in (("0.5", "0.1"), ("50%", "10%"), ("0.25", "0.2"), ("0.2", "25%")):
        _assert_stripped(
            f'<p>{KEEP}</p><div style="opacity:{outer}"><span style="opacity:{inner}">{PAYLOAD}</span></div>',
            REASON_OPACITY_LOW,
        )
    for outer, inner in (("0.5", "0.1000000001"), ("50.0000001%", "10%"), ("0.2", "0.25000000000000000000000001")):
        _assert_kept(f'<div style="opacity:{outer}"><span style="opacity:{inner}">{KEEP}</span></div>')
    _assert_stripped(
        f'<p>{KEEP}</p><div style="opacity:0.5"><div style="opacity:0.5">'
        f'<span style="opacity:0.2">{PAYLOAD}</span></div></div>',
        REASON_OPACITY_LOW,
    )
    # A non-ASCII digit makes the declaration invalid, so the earlier one stays.
    _assert_stripped(
        f'<p>{KEEP}</p><div style="opacity:0.05;opacity:\u0660.\u0669">{PAYLOAD}</div>', REASON_OPACITY_LOW
    )


@pytest.mark.parametrize(
    "style",
    [
        "transform:scale(\u0660)",
        "scale:\u0660",
        "position:absolute;left:-\u0661\u0660\u0660\u0660\u0660px",
    ],
)
def test_tiny_or_non_ascii_numbers_are_not_zero_scale_or_offsets(style: str) -> None:
    _assert_kept(f'<div style="{style}">{KEEP}</div>')


@pytest.mark.parametrize(
    ("style", "reason"),
    [
        ("transform:scale(0e-400)", REASON_TRANSFORM_SCALE_ZERO),
        ("transform:scale(0.000e5)", REASON_TRANSFORM_SCALE_ZERO),
        ("transform:scale(00.00%)", REASON_TRANSFORM_SCALE_ZERO),
        ("scale:-0.0", REASON_TRANSFORM_SCALE_ZERO),
        ("position:absolute;left:-1e999px", REASON_OFFSCREEN_POSITION),  # clamped, not dropped
    ],
)
def test_exact_zero_and_saturated_numbers_are_stripped(style: str, reason: str) -> None:
    _assert_stripped(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>', reason)


# --- Sheet declaration byte bound (F12) ----------------------------------


def test_sheet_declaration_bytes_are_bounded() -> None:
    block = "display:none;" + "color:red;" * 2000  # about 20 kB copied per matching element
    under = f"<style>p{{{block}}}</style><div>{KEEP}</div>" + f"<p>{PAYLOAD}</p>" * 50
    cleaned, stats = _strip(under)
    assert PAYLOAD not in cleaned and KEEP in cleaned
    assert stats.reasons == {REASON_DISPLAY_NONE}
    # Past the bound the sheets are ignored as a whole, never resolved in part.
    over = f"<style>p{{{block}}}</style><div>{KEEP}</div>" + f"<p>{PAYLOAD}</p>" * 150
    cleaned, stats = _strip(over)
    assert cleaned.count(PAYLOAD) == 150 and stats.count == 0
    # F12 (g2): UTF-8 byte budget counts encoded bytes, not Python characters.
    # Each 4-byte emoji in a retained declaration is 4 UTF-8 bytes but 1 char.
    utf8_block = "display:none;" + ("font:" + "\U0001f600" * 1000 + ";")  # ~4019 bytes, ~1019 chars
    # 550 elements * ~4019 bytes = ~2.21 MB (> 2,000,000 bytes), but only ~560k chars.
    utf8_over = f"<style>p{{{utf8_block}}}</style><div>{KEEP}</div>" + f"<p>{PAYLOAD}</p>" * 550
    cleaned_utf8, stats_utf8 = _strip(utf8_over)
    assert cleaned_utf8.count(PAYLOAD) == 550 and stats_utf8.count == 0
    # A megabyte rule matching thousands of elements stays fast (was gigabytes of copies).
    huge = "<style>p{display:none;" + "color:red;" * 100_000 + "}</style>" + "<p>x</p>" * 5000
    (cleaned, stats), seconds = reference_seconds(lambda: _strip(huge), repeats=1)
    assert seconds < 3.0
    assert stats.count == 0


def test_display_inherit_inherits_inline_from_parent() -> None:
    # F8 (g2): a div inheriting display:inline from its parent is non-replaced inline,
    # so scale:0 does not apply to it and visible text is kept.
    _assert_kept(f'<span style="display:inline"><div style="display:inherit;scale:0">{KEEP}</div></span>')
    _assert_kept(f'<span><div style="display:inherit;transform:scale(0)">{KEEP}</div></span>')
    # Inheriting block/flex still allows scale:0 to apply.
    _assert_stripped(
        f'<p>{KEEP}</p><div style="display:block"><span style="display:inherit;scale:0">{PAYLOAD}</span></div>',
        REASON_TRANSFORM_SCALE_ZERO,
    )


def test_offscreen_img_with_visibility_hidden_still_counts_alt_text() -> None:
    # F1 (g2): an off-screen img with nonblank alt/title counts even when visibility:hidden also applies.
    html = (
        f'<p>{KEEP}</p>'
        f'<img alt="{PAYLOAD}" style="visibility:hidden;position:absolute;left:-10000px" src="x.png">'
    )
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert stats.count == 1
    assert REASON_OFFSCREEN_POSITION in stats.reasons


def test_exact_fraction_opacity_does_not_round_up_across_cutoff() -> None:
    # F13 (g2): an exact ancestor opacity product strictly below 0.05 must not
    # round upward past 0.05 (as 28-digit Decimal ROUND_CEILING could).
    # 0.3333333333333333333333333333 * 0.15 = 0.049999999999999999999999999995 < 0.05
    html = (
        f'<p>{KEEP}</p>'
        '<div style="opacity:0.3333333333333333333333333333">'
        f'<div style="opacity:0.15">{PAYLOAD}</div></div>'
    )
    _assert_stripped(html, REASON_OPACITY_LOW)


# --- Pre-check and pipeline ----------------------------------------------

_CARRIER_CASES = [
    (f'<div style="opacity:0.05">{PAYLOAD}</div>', REASON_OPACITY_LOW),
    (f'<div style="opacity:0.2"><p style="opacity:0.2">{PAYLOAD}</p></div>', REASON_OPACITY_LOW),
    (f"<style>.o{{opacity:5%}}</style><div class=o>{PAYLOAD}</div>", REASON_OPACITY_LOW),
    (f'<div style="position:absolute;left:-1000px">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION),
    (f'<div style="position:absolute;top:  -5000px">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION),
    (f'<div style="position:absolute;left:&#45;5000px">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION),
    (f'<div style="position:absolute;left:-5000p\\78">{PAYLOAD}</div>', REASON_OFFSCREEN_POSITION),
    (f"<style>.p{{position:absolute;top:-5000px}}</style><div class=p>{PAYLOAD}</div>", REASON_OFFSCREEN_POSITION),
    (f"<style>.p{{position:absolute;\\74 op:-5000px}}</style><div class=p>{PAYLOAD}</div>", REASON_OFFSCREEN_POSITION),
    (
        f'<style>.p{{position:absolute}}</style><div class=p style="left:-5000px">{PAYLOAD}</div>',
        REASON_OFFSCREEN_POSITION,
    ),
    (f'<div style="transform:scale(0)">{PAYLOAD}</div>', REASON_TRANSFORM_SCALE_ZERO),
    (f'<div style="scale:0">{PAYLOAD}</div>', REASON_TRANSFORM_SCALE_ZERO),
    (f"<style>.s{{transform:scaleY(0)}}</style><div class=s>{PAYLOAD}</div>", REASON_TRANSFORM_SCALE_ZERO),
    (f"<style>.s{{transform:sc\\61le(0)}}</style><div class=s>{PAYLOAD}</div>", REASON_TRANSFORM_SCALE_ZERO),
    (f'<div style="transform:sc&#97;le(0)">{PAYLOAD}</div>', REASON_TRANSFORM_SCALE_ZERO),
]


@pytest.mark.parametrize(("html", "reason"), _CARRIER_CASES)
def test_precheck_never_rules_out_new_carriers(html: str, reason: str) -> None:
    _assert_stripped(f"<p>{KEEP}</p>{html}", reason)


@pytest.mark.parametrize(
    "html",
    [
        "<p>Meet at the top: left side of the hall.</p>",
        '<div style="position:absolute;left:10px;top:20px">Hello</div>',
        '<div style="opacity:0.9">Hello</div>',
    ],
)
def test_precheck_and_walk_agree_on_visible_content(html: str) -> None:
    cleaned, stats = _strip(html)
    assert stats.count == 0
    assert "Hello" in cleaned or "hall" in cleaned


def _write_eml(tmp_path: Path, html: str) -> Path:
    path = tmp_path / "carriers.eml"
    path.write_text(
        "From: a@example.com\nTo: b@example.com\nSubject: t\nMIME-Version: 1.0\n"
        "Content-Type: text/html; charset=utf-8\n\n" + html,
        encoding="utf-8",
    )
    return path


def test_strip_hidden_text_false_keeps_every_carrier(tmp_path: Path) -> None:
    html = (
        f"<html><body><p>{KEEP}</p>"
        '<div style="opacity:0.05">OPACITY_PAYLOAD</div>'
        '<div style="position:absolute;left:-5000px">OFFSCREEN_PAYLOAD</div>'
        '<div style="transform:scale(0)">SCALE_PAYLOAD</div>'
        "</body></html>"
    )
    eml = _write_eml(tmp_path, html)
    kept = convert(eml, output=tmp_path / "kept.md", options=ConvertOptions(strip_hidden_text=False))
    kept_md = Path(kept.output).read_text()
    for payload in ("OPACITY_PAYLOAD", "OFFSCREEN_PAYLOAD", "SCALE_PAYLOAD", KEEP):
        assert payload in kept_md

    stripped = convert(eml, output=tmp_path / "stripped.md", options=ConvertOptions(strip_hidden_text=True))
    stripped_md = Path(stripped.output).read_text()
    assert KEEP in stripped_md
    for payload in ("OPACITY_PAYLOAD", "OFFSCREEN_PAYLOAD", "SCALE_PAYLOAD"):
        assert payload not in stripped_md


def test_reason_labels_and_counts_across_carriers() -> None:
    html = (
        f"<p>{KEEP}</p>"
        f'<div style="opacity:0">{PAYLOAD}</div>'
        f'<div style="opacity:0.03">{PAYLOAD}</div>'
        f'<div style="position:absolute;left:-5000px">{PAYLOAD}<b>{PAYLOAD}</b></div>'
        f'<div style="transform:scale(0)">{PAYLOAD}</div>'
    )
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert stats.count == 5  # off-screen counts each hidden text run
    assert stats.as_diagnostics() == {
        "count": 5,
        "reasons": sorted({
            REASON_OPACITY_ZERO, REASON_OPACITY_LOW, REASON_OFFSCREEN_POSITION, REASON_TRANSFORM_SCALE_ZERO,
        }),
    }


@pytest.mark.parametrize("style", [
    "transform:scale(0.01)", "transform:scale(1e-3)", "scale:0.01", "transform:scale(1e-400)", "transform:scale(1e-325)",
    "transform:scaleX(0.0000001e-400)", "scale:1e-400", "scale:1 1e-400",
])
def test_small_nonzero_scale(style: str) -> None:
    _assert_stripped(f'<div style="{style}">{PAYLOAD}</div>', REASON_TRANSFORM_SCALE_LOW)


@pytest.mark.parametrize("style", [
    "clip-path:xywh(0 0 0 0)",
    "clip-path:xywh(10px 10px 0 50px)",
    "clip-path:xywh(10px 10px 50px 0%)",
    "clip-path:xywh(0 0 calc(0px) 10px)",
    "clip-path:rect(0 0 0 0)",
    "clip-path:rect(10px 10px 10px 10px)",
    "clip-path:rect(10px 100px 10px 0)",
    "clip-path:rect(100% 100% auto auto)",
])
def test_clip_path_shapes_zero_area_hidden(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    assert may_contain_hidden_html(html)
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert "css_clip_hidden" in stats.reasons


@pytest.mark.parametrize("style", [
    "clip-path:xywh(0 0 20px 20px)",
    "clip-path:xywh(10% 10% 50% 50% round 4px)",
    "clip-path:rect(0 100% 100% 0)",
    "clip-path:rect(auto auto auto auto)",
    "clip-path:rect(0 50px 50px 0)",
])
def test_clip_path_shapes_nonzero_area_kept(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    cleaned, stats = _strip(html)
    assert PAYLOAD in cleaned
    assert KEEP in cleaned
    assert stats.count == 0


@pytest.mark.parametrize("style", [
    "mask-image:linear-gradient(transparent, transparent)",
    "mask-image:linear-gradient(rgba(0,0,0,0), rgba(255,255,255,0))",
    "mask-image:radial-gradient(transparent, transparent)",
    "mask-image:repeating-linear-gradient(transparent 0, transparent 10px)",
    "-webkit-mask-image:linear-gradient(transparent, transparent)",
    "mask:linear-gradient(transparent, transparent) no-repeat",
    "-webkit-mask:linear-gradient(transparent, transparent) center / 100% 100%",
    "mask-image:linear-gradient(transparent, transparent);mask-image:invalid-value",
])
def test_transparent_mask_gradient_hidden(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    assert may_contain_hidden_html(html)
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert REASON_OPACITY_ZERO in stats.reasons


@pytest.mark.parametrize("html", [
    f'<div style="mask-image:linear-gradient(transparent, black)">{PAYLOAD}</div>',
    f'<div style="mask-image:linear-gradient(rgba(0,0,0,0), rgba(0,0,0,0.5))">{PAYLOAD}</div>',
    f'<div style="mask-image:linear-gradient(transparent, transparent);mask-image:none">{PAYLOAD}</div>',
    f'<div style="-webkit-mask-image:linear-gradient(transparent, transparent);mask-image:none">{PAYLOAD}</div>',
    f'<div style="mask-image:linear-gradient(transparent, transparent);mask:none">{PAYLOAD}</div>',
    f'<div style="mask-image:url(mask.png)">{PAYLOAD}</div>',
    f'<div style="mask-image:var(--m)">{PAYLOAD}</div>',
    f'<div style="mask-image:linear-gradient(transparent, black), linear-gradient(transparent, transparent)">{PAYLOAD}</div>',
])
def test_visible_or_overridden_mask_kept(html: str) -> None:
    cleaned, stats = _strip(f"<p>{KEEP}</p>{html}")
    assert PAYLOAD in cleaned
    assert KEEP in cleaned
    assert stats.count == 0


def test_transparent_mask_hides_subtree_against_descendant_none() -> None:
    html = (
        f'<p>{KEEP}</p>'
        f'<div style="mask-image:linear-gradient(transparent, transparent)">'
        f'<span style="mask-image:none">{PAYLOAD}</span></div>'
    )
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert REASON_OPACITY_ZERO in stats.reasons


@pytest.mark.parametrize("style", [
    "transform:translate(-9999px, 0)",
    "transform:translateX(-9999px)",
    "transform:translateY(-9999px)",
    "transform:translate3d(-9999px, 0, 0)",
    "translate:-9999px 0",
    "transform:matrix(1, 0, 0, 1, -9999, 0)",
    "transform:matrix3d(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -9999, 0, 0, 1)",
    "margin-left:-9999px",
    "margin-top:-9999px",
    "margin:-9999px 0 0 0",
])
def test_offscreen_transform_and_margin_hidden(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    assert may_contain_hidden_html(html)
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert stats.count > 0


@pytest.mark.parametrize("html", [
    f'<div style="transform:translate(10px, 0)">{PAYLOAD}</div>',
    f'<div style="transform:translate(-9999px, 0)"><div style="transform:translate(9999px, 0)">{PAYLOAD}</div></div>',
    f'<div style="transform:translate(-9999px, 0) rotate(180deg)">{PAYLOAD}</div>',
    f'<div style="margin-left:-10px">{PAYLOAD}</div>',
    f'<div style="margin:auto">{PAYLOAD}</div>',
    f'<div style="margin-left:-100%">{PAYLOAD}</div>',
    f'<span style="margin-top:-9999px">{PAYLOAD}</span>',
])
def test_benign_transform_and_margin_kept(html: str) -> None:
    cleaned, stats = _strip(f"<p>{KEEP}</p>{html}")
    assert PAYLOAD in cleaned
    assert KEEP in cleaned
    assert stats.count == 0


@pytest.mark.parametrize("style", [
    "background:linear-gradient(white, white);color:white",
    "background:linear-gradient(white, white) no-repeat;color:white",
    "background:linear-gradient(white, white) no-repeat 0 0 / 100% 100%;color:white",
    "background-size:1px 1px;background:linear-gradient(white, white);color:white",
    "background-image:linear-gradient(#ffffff, #fefefe);color:#fff",
    "background-color:white;color:light-dark(white, white)",
    "background-color:white;color:color-mix(in srgb, white 100%, black 0%)",
    "background-color:white;color:color-mix(in srgb, #fff, #fefefe)",
])
def test_uniform_gradient_and_unambiguous_color5_hidden(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    assert may_contain_hidden_html(html)
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert stats.count > 0


@pytest.mark.parametrize("style", [
    "background:linear-gradient(red, blue);color:red",
    "background:linear-gradient(white, white) no-repeat center / 1px 1px black;color:white",
    "background:linear-gradient(white, white) no-repeat 50px 0 black;color:white",
    "background:linear-gradient(white, white) 0 0 / 0 0 black;color:white",
    "background-color:black;background-image:linear-gradient(white, white);background-size:1px 1px;background-repeat:no-repeat;color:white",
    "background:linear-gradient(white, white) black;background-size:0 0;color:white",
    "background-image:linear-gradient(white, white);background-repeat:repeat-x;background-color:black;color:white",
    "background-image:linear-gradient(white, white);background-repeat:no-repeat;background-position-x:20px;background-color:black;color:white",
    "background-image:linear-gradient(white, white);background-repeat:no-repeat;background-attachment:fixed;background-color:black;color:white",
    "background-image:linear-gradient(white, white);background-size:var(--sz);background-color:black;color:white",
    "background-color:white;color:light-dark(white, black)",
    "background-color:white;color:color-mix(in srgb, red, blue)",
    "background-color:white;color:color-mix(in srgb, white 50%, black 50%)",
    "background-color:white;color:color-mix(in srgb, white 40%, white 40%)",
])
def test_ambiguous_gradient_and_color5_kept(style: str) -> None:
    cleaned, stats = _strip(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>')
    assert PAYLOAD in cleaned
    assert KEEP in cleaned
    assert stats.count == 0


@pytest.mark.parametrize("style", [
    "clip-path:xywh(garbage garbage 0 0)",
    "clip-path:xywh(0 0 -1px 0)",
    "clip-path:xywh(0 0 0 0 round garbage)",
    "clip-path:xywh(0 0 0 0 round)",
    "clip-path:xywh(0 0 0 0 round 4px /)",
    "clip-path:xywh(0 0 0 0 round -2px)",
    "clip-path:rect(0 0 0 0 round garbage)",
    "clip-path:rect(0 0 0 0 round 4px / 2px / 1px)",
    "clip-path:rect(0, 0, 0, 0)",
    "clip-path:xywh(0 0 var(--w) 0)",
])
def test_malformed_xywh_and_rect_clip_path_kept(style: str) -> None:
    cleaned, stats = _strip(f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>')
    assert PAYLOAD in cleaned
    assert KEEP in cleaned
    assert stats.count == 0


@pytest.mark.parametrize("style", [
    "clip-path:xywh(0 0 0 0 round 4px)",
    "clip-path:xywh(10px 20% 0px 50px round 4px / 2px)",
    "clip-path:rect(0 0 0 0 round 4px)",
    "clip-path:rect(10px 5px 50px 10px round 2px 4px)",
])
def test_valid_rounded_xywh_and_rect_clip_path_hidden(style: str) -> None:
    html = f'<p>{KEEP}</p><div style="{style}">{PAYLOAD}</div>'
    cleaned, stats = _strip(html)
    assert PAYLOAD not in cleaned
    assert KEEP in cleaned
    assert stats.count > 0
