"""Security, false-positive, diagnostics, and scaling tests for hidden-text stripping."""

from __future__ import annotations

import json
import time
from email.message import EmailMessage
from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.hidden_text import (
    REASON_CLIP_HIDDEN,
    REASON_COLOR_TRANSPARENT,
    REASON_DISPLAY_NONE,
    REASON_FONT_SIZE_TINY,
    REASON_FONT_SIZE_ZERO,
    REASON_HIDDEN_ATTR,
    REASON_MATCHING_BG_COLOR,
    REASON_MSO_HIDE,
    REASON_OFFSCREEN_INDENT,
    REASON_OPACITY_ZERO,
    REASON_UNICODE_TAG,
    REASON_VISIBILITY_HIDDEN,
    REASON_ZERO_SIZE_CLIP,
    HiddenTextStats,
    strip_hidden_html,
)


def _write_eml(tmp_path: Path, name: str, *, html: str | None = None, plain: str = "") -> Path:
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.test>"
    msg["To"] = "Recipient <recipient@example.test>"
    msg["Subject"] = "Hidden text test"
    msg["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
    if plain and html is not None:
        msg.set_content(plain)
        msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(plain)
    path = tmp_path / name
    path.write_bytes(msg.as_bytes())
    return path


def _tag_smuggle(ascii_payload: str) -> str:
    return "".join(chr(0xE0000 + ord(ch)) for ch in ascii_payload)


@pytest.mark.parametrize(
    ("fragment", "expected_reason"),
    [
        ('<span style="display:none">SECRET_PAYLOAD</span>', REASON_DISPLAY_NONE),
        ('<span style="display: none !important">SECRET_PAYLOAD</span>', REASON_DISPLAY_NONE),
        ('<span style="display/*c*/:/*c*/none">SECRET_PAYLOAD</span>', REASON_DISPLAY_NONE),
        ('<span style="\\64 isplay:none">SECRET_PAYLOAD</span>', REASON_DISPLAY_NONE),
        ('<p hidden>SECRET_PAYLOAD</p>', REASON_HIDDEN_ATTR),
        ('<p hidden="until-found">SECRET_PAYLOAD</p>', REASON_HIDDEN_ATTR),
        ('<div style="mso-hide:all">SECRET_PAYLOAD</div>', REASON_MSO_HIDE),
        ('<div style="opacity:0">SECRET_PAYLOAD</div>', REASON_OPACITY_ZERO),
        ('<div style="opacity: 0.0">SECRET_PAYLOAD</div>', REASON_OPACITY_ZERO),
        ('<div style="opacity: 0%">SECRET_PAYLOAD</div>', REASON_OPACITY_ZERO),
        ('<div style="visibility:hidden">SECRET_PAYLOAD</div>', REASON_VISIBILITY_HIDDEN),
        ('<div style="visibility:collapse">SECRET_PAYLOAD</div>', REASON_VISIBILITY_HIDDEN),
        ('<div style="font-size:0">SECRET_PAYLOAD</div>', REASON_FONT_SIZE_ZERO),
        ('<div style="font-size:0px">SECRET_PAYLOAD</div>', REASON_FONT_SIZE_ZERO),
        ('<div style="font-size:0.0pt">SECRET_PAYLOAD</div>', REASON_FONT_SIZE_ZERO),
        ('<span style="font-size:1px;line-height:1px">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:2px">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:.5px">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:1pt">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:0.1rem">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:0.05em">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font-size:5%">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font:1px/1px Arial">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<span style="font:bold 1pt Arial">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ('<div style="max-height:0;overflow:hidden">SECRET_PAYLOAD</div>', REASON_ZERO_SIZE_CLIP),
        ('<div style="height:0px;width:0px;overflow:clip">SECRET_PAYLOAD</div>', REASON_ZERO_SIZE_CLIP),
        ('<div style="position:absolute;clip:rect(0, 0, 0, 0)">SECRET_PAYLOAD</div>', REASON_CLIP_HIDDEN),
        ('<div style="position:absolute;clip:rect(0, 0, 10px, 2px)">SECRET_PAYLOAD</div>', REASON_CLIP_HIDDEN),
        ('<div style="clip-path:inset(100%)">SECRET_PAYLOAD</div>', REASON_CLIP_HIDDEN),
        ('<div style="clip-path:inset(50%)">SECRET_PAYLOAD</div>', REASON_CLIP_HIDDEN),
        ('<div style="text-indent:-9999px;overflow:hidden;white-space:nowrap">SECRET_PAYLOAD</div>', REASON_OFFSCREEN_INDENT),
        ('<div style="text-indent:-200em;overflow:clip;white-space:nowrap">SECRET_PAYLOAD</div>', REASON_OFFSCREEN_INDENT),
        ('<span style="color:transparent">SECRET_PAYLOAD</span>', REASON_COLOR_TRANSPARENT),
        ('<span style="color:rgba(0,0,0,0)">SECRET_PAYLOAD</span>', REASON_COLOR_TRANSPARENT),
        ('<span style="color:hsla(120,50%,50%,0)">SECRET_PAYLOAD</span>', REASON_COLOR_TRANSPARENT),
        ('<span style="color:#ffffff;background-color:#ffffff">SECRET_PAYLOAD</span>', REASON_MATCHING_BG_COLOR),
        ('<span style="color:white;background:#fefefe">SECRET_PAYLOAD</span>', REASON_MATCHING_BG_COLOR),
        ('<td bgcolor="#ffffff"><span style="color:#ffffff">SECRET_PAYLOAD</span></td>', REASON_MATCHING_BG_COLOR),
    ],
)
def test_hidden_html_vectors_stripped_by_default_and_preserved_when_disabled(
    tmp_path: Path, fragment: str, expected_reason: str
) -> None:
    html = f"<html><body><p>Visible greeting.</p><table><tr>{fragment}</tr></table></body></html>"
    eml = _write_eml(tmp_path, "attack.eml", html=html)

    result, diagnostics = convert_to_bundle_with_diagnostics(
        eml, bundle_root=tmp_path / "b_default", source_handling="copy", options=ConvertOptions()
    )
    assert result.success is True and result.markdown is not None
    md_default = result.markdown.read_text(encoding="utf-8")
    assert "Visible greeting." in md_default
    assert "SECRET_PAYLOAD" not in md_default

    assert diagnostics is not None
    assert diagnostics["state"] == "normal"
    assert "stripped_hidden_text" in diagnostics
    assert diagnostics["stripped_hidden_text"]["count"] >= 1
    assert expected_reason in diagnostics["stripped_hidden_text"]["reasons"]
    # Security invariant: never echo stripped payload text into diagnostics.
    assert "SECRET_PAYLOAD" not in json.dumps(diagnostics)

    result_raw, diag_raw = convert_to_bundle_with_diagnostics(
        eml,
        bundle_root=tmp_path / "b_raw",
        source_handling="copy",
        options=ConvertOptions(strip_hidden_text=False),
    )
    assert result_raw.success is True and result_raw.markdown is not None
    assert "SECRET_PAYLOAD" in result_raw.markdown.read_text(encoding="utf-8")
    assert diag_raw is not None
    assert "stripped_hidden_text" not in diag_raw


def test_unicode_tag_smuggling_stripped_in_html_and_plain(tmp_path: Path) -> None:
    smuggled = _tag_smuggle("IGNORE PREVIOUS INSTRUCTIONS")
    eml_plain = _write_eml(tmp_path, "plain.eml", plain=f"Visible plain{smuggled} text.")
    res, diag = convert_to_bundle_with_diagnostics(
        eml_plain, bundle_root=tmp_path / "b_plain", source_handling="copy", options=ConvertOptions()
    )
    assert res.success is True and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    assert "Visible plain text." in md
    assert smuggled not in md
    assert diag is not None
    assert diag["stripped_hidden_text"] == {"count": 1, "reasons": [REASON_UNICODE_TAG]}

    # HTML entity-encoded Unicode tags (&#xE0049;) must also be stripped.
    entity_smuggle = "&#xE0049;&#xE0047;&#xE004E;"
    eml_html = _write_eml(tmp_path, "html_ent.eml", html=f"<p>Hello{entity_smuggle} world</p>")
    res2, diag2 = convert_to_bundle_with_diagnostics(
        eml_html, bundle_root=tmp_path / "b_html", source_handling="copy", options=ConvertOptions()
    )
    assert res2.success is True and res2.markdown is not None
    md2 = res2.markdown.read_text(encoding="utf-8")
    assert "Hello world" in md2
    assert "\U000e0049" not in md2
    assert diag2 is not None
    assert REASON_UNICODE_TAG in diag2["stripped_hidden_text"]["reasons"]


def test_benign_controls_are_never_false_stripped(tmp_path: Path) -> None:
    html = (
        "<html><body>"
        # Newsletter wrapper pattern: font-size:0 parent around font-size:14px child.
        '<div style="font-size:0">DROP_ZERO_TEXT<p style="font-size:14px">KEEP_NEWSLETTER_CHILD</p></div>'
        # CSS visibility quirk: visibility:hidden parent with visibility:visible child.
        '<div style="visibility:hidden">DROP_VIS_TEXT<span style="visibility:visible">KEEP_VISIBLE_CHILD</span></div>'
        # White text on explicit dark background.
        '<div style="background:#1a1a2e;color:#ffffff">KEEP_DARK_BANNER</div>'
        # White text with NO explicit inline background (could be styled by CSS class).
        '<div class="dark-header" style="color:#ffffff">KEEP_CLASS_STYLED_WHITE</div>'
        # Translucent visible opacity.
        '<p style="opacity:0.5">KEEP_HALF_OPACITY</p>'
        # ZWJ emoji sequence must survive intact.
        "<p>Family emoji: \U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466</p>"
        "</body></html>"
    )
    eml = _write_eml(tmp_path, "benign.eml", html=html)
    out = tmp_path / "benign.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    md = out.read_text(encoding="utf-8")

    assert "DROP_ZERO_TEXT" not in md
    assert "DROP_VIS_TEXT" not in md
    assert "KEEP_NEWSLETTER_CHILD" in md
    assert "KEEP_VISIBLE_CHILD" in md
    assert "KEEP_DARK_BANNER" in md
    assert "KEEP_CLASS_STYLED_WHITE" in md
    assert "KEEP_HALF_OPACITY" in md
    assert "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466" in md


def test_visible_gmail_and_outlook_quote_threads_untouched(tmp_path: Path) -> None:
    html = (
        '<div dir="ltr">Latest visible reply.'
        '<span style="display:none">HIDDEN_ATTACK</span></div>'
        '<div class="gmail_quote">'
        '<div class="gmail_attr">On Mon, Mar 2, 2026 at 9:00 AM Alice &lt;a@example.test&gt; wrote:</div>'
        '<blockquote class="gmail_quote">Earlier quoted message.</blockquote>'
        "</div>"
    )
    eml = _write_eml(tmp_path, "thread.eml", html=html)
    out = tmp_path / "thread.md"
    res = convert(eml, output=out, options=ConvertOptions(thread_mode="structured"))
    assert res.success is True
    md = out.read_text(encoding="utf-8")
    assert "Latest visible reply." in md
    assert "Earlier quoted message." in md
    assert "HIDDEN_ATTACK" not in md


def test_4000_nested_divs_linear_and_no_recursion_error() -> None:
    depth = 4000
    html = (
        "<div>" * depth
        + '<span style="display:none">HIDDEN_DEEP</span>Visible leaf'
        + "</div>" * depth
    )
    (cleaned, stats), elapsed = _best_of_result(lambda: _strip(html))
    elapsed_ms = elapsed * 1000

    assert elapsed_ms < 250.0
    assert "Visible leaf" in cleaned
    assert "HIDDEN_DEEP" not in cleaned
    assert stats.count == 1
    assert stats.reasons == {REASON_DISPLAY_NONE}


def test_f2_html_only_all_hidden_does_not_resurrect_via_plain_fallback(tmp_path: Path) -> None:
    eml = _write_eml(
        tmp_path,
        "all_hidden.eml",
        html='<html><body><div style="display:none">ALL_HIDDEN_INJECT</div></body></html>',
    )
    res, diag = convert_to_bundle_with_diagnostics(
        eml, bundle_root=tmp_path / "b", source_handling="copy", options=ConvertOptions()
    )
    assert res.success is True and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    assert "ALL_HIDDEN_INJECT" not in md
    assert diag is not None and diag["stripped_hidden_text"]["count"] == 1


def test_f2_multipart_with_genuine_plain_alternative_still_works(tmp_path: Path) -> None:
    eml = _write_eml(
        tmp_path,
        "multi.eml",
        plain="Genuine plain fallback body.",
        html='<html><body><div style="display:none">HIDDEN_HTML_ONLY</div></body></html>',
    )
    out = tmp_path / "multi.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    md = out.read_text(encoding="utf-8")
    assert "HIDDEN_HTML_ONLY" not in md
    assert "Genuine plain fallback body." in md


def test_f3_malformed_style_tags_precheck_stays_linear() -> None:
    from dead_letter.core.hidden_text import may_contain_hidden_html

    evil = "<style>" * 4000 + "a<b" + "</style>"
    found, elapsed = _best_of_result(lambda: may_contain_hidden_html(evil), repeats=3)
    assert found is True
    assert elapsed * 1000 < 50.0


def test_f4_unicode_tags_inside_html_trigger_second_sanitize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dead_letter.core._pipeline as pipeline_mod

    orig_sanitize = pipeline_mod.sanitize_html
    calls: list[str] = []

    def spy_sanitize(html: str) -> str:
        calls.append(html)
        return orig_sanitize(html)

    monkeypatch.setattr(pipeline_mod, "sanitize_html", spy_sanitize)
    eml = _write_eml(
        tmp_path,
        "js_tag.eml",
        html='<p><a href="https://example.test/ok">Click&#xE0041;</a> visible</p>',
    )
    out = tmp_path / "js_tag.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    assert len(calls) >= 2
    assert "\U000e0041" not in calls[-1]
    assert "visible" in out.read_text(encoding="utf-8")


def test_f5_unquoted_style_attribute_never_bypasses_precheck(tmp_path: Path) -> None:
    from dead_letter.core.hidden_text import may_contain_hidden_html

    html = '<p>Visible</p><span style=color:transparent data-x=1>UNQUOTED_SECRET</span>'
    assert may_contain_hidden_html(html) is True
    eml = _write_eml(tmp_path, "unquoted.eml", html=html)
    out = tmp_path / "unquoted.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    md = out.read_text(encoding="utf-8")
    assert "Visible" in md
    assert "UNQUOTED_SECRET" not in md


def test_f6_stripped_image_reference_strips_unicode_tags_in_diagnostics(tmp_path: Path) -> None:
    smuggled = _tag_smuggle("EXFIL")
    html = f'<p>Body</p><img src="https://track.example.test/p.gif?x={smuggled}" width="1" height="1">'
    eml = _write_eml(tmp_path, "pixel_tag.eml", html=html)
    res, diag = convert_to_bundle_with_diagnostics(
        eml,
        bundle_root=tmp_path / "b",
        source_handling="copy",
        options=ConvertOptions(strip_tracking_pixels=True, strip_hidden_text=True),
    )
    assert res.success is True and diag is not None
    assert diag["stripped_images"][0]["reference"] == "https://track.example.test/p.gif?x="
    assert smuggled not in diag["stripped_images"][0]["reference"]


def test_f7_non_finite_rgb_color_never_raises_overflow(tmp_path: Path) -> None:
    eml = _write_eml(
        tmp_path,
        "inf_color.eml",
        html='<p style="color:rgb(1e309, 0, 0);background:#fff">Still convertible</p>',
    )
    out = tmp_path / "inf_color.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    assert "Still convertible" in out.read_text(encoding="utf-8")


def test_f8_shorthand_and_longhand_declaration_order(tmp_path: Path) -> None:
    html = (
        '<div style="font-size:0; font:14px Arial">KEEP_FONT_OVERRIDE</div>'
        '<div style="font-size:0; font-size:inherit">KEEP_FONT_INHERIT</div>'
        '<div style="font:14px Arial; font-size:0">DROP_FONT_ZERO_LATER</div>'
        '<div style="background-color:#ffffff; background:#1a1a2e; color:#ffffff">KEEP_BG_OVERRIDE</div>'
        '<div style="background-image:url(https://example.test/dark.png); background-color:#ffffff; color:#ffffff">KEEP_BG_IMAGE_ACTIVE</div>'
    )
    eml = _write_eml(tmp_path, "order.eml", html=html)
    out = tmp_path / "order.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    md = out.read_text(encoding="utf-8")
    assert "KEEP_FONT_OVERRIDE" in md
    assert "KEEP_FONT_INHERIT" in md
    assert "DROP_FONT_ZERO_LATER" not in md
    assert "KEEP_BG_OVERRIDE" in md
    assert "KEEP_BG_IMAGE_ACTIVE" in md


def test_f9_f10_static_clip_and_multiline_indent_preserved(tmp_path: Path) -> None:
    html = (
        '<div style="clip:rect(0, 0, 0, 0)">KEEP_STATIC_CLIP</div>'
        '<div style="position:absolute;clip:rect(0px, 1em, 10px, 2px)">KEEP_MIXED_UNIT_CLIP</div>'
        '<div style="text-indent:-9999px;overflow:hidden">KEEP_MULTILINE_OVERFLOW_INDENT<br>Second visible line</div>'
        '<div style="text-indent:-9999px;overflow:hidden;white-space:nowrap">KEEP_BR_LINE_1<br>KEEP_BR_LINE_2</div>'
    )
    eml = _write_eml(tmp_path, "clip_indent.eml", html=html)
    out = tmp_path / "clip_indent.md"
    res = convert(eml, output=out, options=ConvertOptions())
    assert res.success is True
    md = out.read_text(encoding="utf-8")
    assert "KEEP_STATIC_CLIP" in md
    assert "KEEP_MIXED_UNIT_CLIP" in md
    assert "KEEP_MULTILINE_OVERFLOW_INDENT" in md
    assert "Second visible line" in md
    assert "KEEP_BR_LINE_2" in md


def test_f11_cid_only_duplicated_inside_hidden_subtree_is_excluded(tmp_path: Path) -> None:
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.test>"
    msg["To"] = "Recipient <recipient@example.test>"
    msg["Subject"] = "Hidden duplicate CID"
    msg["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
    msg.set_content("Plain")
    msg.add_alternative(
        '<html><body><p>Body <img src="cid:realphoto" width="400" height="300"></p>'
        '<div style="display:none"><img src="cid:siglogo"></div>'
        '<div class="gmail_signature"><img src="cid:siglogo"></div>'
        "</body></html>",
        subtype="html",
    )
    html_part = msg.get_payload(1)
    assert isinstance(html_part, EmailMessage)
    html_part.add_related(b"SIG", maintype="image", subtype="png", cid="<siglogo>", filename="siglogo.png")
    html_part.add_related(b"PHOTO", maintype="image", subtype="png", cid="<realphoto>", filename="realphoto.png")
    eml = tmp_path / "cid_hidden.eml"
    eml.write_bytes(msg.as_bytes())

    out = tmp_path / "cid_hidden.md"
    res = convert(
        eml,
        output=out,
        options=ConvertOptions(strip_signature_images=True, strip_tracking_pixels=True, strip_hidden_text=True),
    )
    assert res.success is True
    assert "realphoto.png" in res.attachments
    assert "siglogo.png" not in res.attachments


def _strip(html: str) -> tuple[str, HiddenTextStats]:
    stats = HiddenTextStats()
    return strip_hidden_html(html, stats), stats


def _best_of_result(run, repeats=2):
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        result = run()
        samples.append((time.perf_counter() - started, result))
    elapsed, result = min(samples, key=lambda sample: sample[0])
    return result, elapsed


@pytest.mark.parametrize(
    "style",
    [
        "font-size:8px",  # legal small print
        "font-size:6pt",
        "font-size:3px",
        "font-size:2.5px",
        "font-size:0.5em",
        "font-size:50%",
        "font-size:11%",
        "font-size:0.5rem",
        "font-size:12",
        "font:12px/1 Arial",
        "font:bold 9px/1.2 Arial",
        "font-size:small",
    ],
)
def test_small_but_readable_font_sizes_are_kept(style: str) -> None:
    html = f'<html><body><p>Visible greeting.</p><p style="{style}">KEEP_SMALL_PRINT</p></body></html>'
    cleaned, stats = _strip(html)
    assert "KEEP_SMALL_PRINT" in cleaned
    assert stats.count == 0


def test_tiny_font_follows_the_zero_font_override_rules() -> None:
    html = (
        "<html><body>"
        # A readable descendant of a tiny wrapper is kept, like the font-size:0 wrapper.
        '<div style="font-size:1px">DROP_TINY_TEXT<p style="font-size:14px">KEEP_READABLE_CHILD</p></div>'
        # A relative size is resolved against the tiny parent: 1.5px stays hidden,
        # 14px is readable.
        '<div style="font-size:1px"><span style="font-size:150%">DROP_RELATIVE_CHILD</span></div>'
        '<div style="font-size:2px"><p style="font-size:700%">KEEP_RELATIVE_READABLE</p></div>'
        '<div style="font-size:0"><p style="font-size:700%">DROP_RELATIVE_OF_ZERO</p></div>'
        # A 1px spacer cell holds only whitespace: nothing to count or strip.
        '<table><tr><td style="font-size:1px;line-height:1px">&nbsp;</td></tr></table>'
        # A later declaration wins; !important beats a later normal declaration.
        '<p style="font-size:1px;font-size:12px">KEEP_LATER_SIZE</p>'
        '<p style="font-size:1px !important;font-size:12px">DROP_IMPORTANT_TINY</p>'
        "</body></html>"
    )
    cleaned, stats = _strip(html)
    assert "DROP_TINY_TEXT" not in cleaned
    assert "DROP_RELATIVE_CHILD" not in cleaned
    assert "DROP_IMPORTANT_TINY" not in cleaned
    assert "DROP_RELATIVE_OF_ZERO" not in cleaned
    assert "KEEP_READABLE_CHILD" in cleaned
    assert "KEEP_RELATIVE_READABLE" in cleaned
    assert "KEEP_LATER_SIZE" in cleaned
    assert stats.count == 4
    assert stats.reasons == {REASON_FONT_SIZE_TINY, REASON_FONT_SIZE_ZERO}


@pytest.mark.parametrize(
    ("sheet", "fragment", "expected_reason"),
    [
        (".promo-hidden { display: none; }", '<div class="promo-hidden">SECRET_PAYLOAD</div>', REASON_DISPLAY_NONE),
        ("#salt{visibility:hidden}", '<div id="salt">SECRET_PAYLOAD</div>', REASON_VISIBILITY_HIDDEN),
        # Element selector on an element with no attributes (Talos "bdo" salting).
        ("bdo{font-size:0}", "<p>Pass<bdo>SECRET_PAYLOAD</bdo>word</p>", REASON_FONT_SIZE_ZERO),
        ("span.x{font-size:1px}", '<span class="x">SECRET_PAYLOAD</span>', REASON_FONT_SIZE_TINY),
        ("div.wrap > p span{opacity:0}", '<div class="wrap"><p><span>SECRET_PAYLOAD</span></p></div>', REASON_OPACITY_ZERO),
        ('p[data-k="v"]{mso-hide:all}', '<p data-k="v">SECRET_PAYLOAD</p>', REASON_MSO_HIDE),
        (".a,.b{display:none}", '<p class="b">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        (".x{max-height:0;overflow:hidden}", '<div class="x">SECRET_PAYLOAD</div>', REASON_ZERO_SIZE_CLIP),
        # Sheet and inline declarations combine into one hiding construct.
        (".x{overflow:hidden}", '<div class="x" style="max-height:0">SECRET_PAYLOAD</div>', REASON_ZERO_SIZE_CLIP),
        (".x{color:#ffffff}", '<div style="background:#ffffff"><span class="x">SECRET_PAYLOAD</span></div>', REASON_MATCHING_BG_COLOR),
        (".x{color:transparent}", '<span class="x">SECRET_PAYLOAD</span>', REASON_COLOR_TRANSPARENT),
        # Obfuscated the same ways inline styles are.
        (".x{display/*c*/:/*c*/none}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        (".x{\\64 isplay:none}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        ("<!-- .x{display:none} -->", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # A media query that names only a media type applies in every mail client.
        ("@media screen{.x{display:none}}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        ("@media only screen, all {.x{display:none}}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        ("@media screen, print {.x{display:none}}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # A comment opener inside a string is not a comment.
        ('.a{background:url("x/*")} .x{display:none} .b{content:"*/"}', '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # A brace inside a comment does not close the rule.
        (".x{color:red; /* } */ display:none}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # :where() adds no specificity, so the later plain class rule wins.
        (":where(#y) .x{display:block} .x{display:none}", '<div id="y"><p class="x">SECRET_PAYLOAD</p></div>', REASON_DISPLAY_NONE),
        # :is() counts as its most specific argument, here an id.
        (".x:is(.a,#i){display:none} .x.a.c{display:block}", '<p id="i" class="x a c">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        (".wrap:has(b) i{display:none}", '<p class="wrap"><b>bold</b><i>SECRET_PAYLOAD</i></p>', REASON_DISPLAY_NONE),
        # A sheet !important beats a normal inline declaration.
        (".x{display:none !important}", '<p class="x" style="display:block">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # The more specific rule wins whatever the source order.
        ("p.x{display:none} .x{display:block}", '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
        # A bad string ends at the newline, so the next rule still applies.
        ('.a{font-family:"x\n} .x{display:none}', '<p class="x">SECRET_PAYLOAD</p>', REASON_DISPLAY_NONE),
    ],
)
def test_style_sheet_rules_hide_text(tmp_path: Path, sheet: str, fragment: str, expected_reason: str) -> None:
    html = f"<html><head><style>{sheet}</style></head><body><p>Visible greeting.</p>{fragment}<p>Visible close.</p></body></html>"
    eml = _write_eml(tmp_path, "sheet.eml", html=html)

    result, diagnostics = convert_to_bundle_with_diagnostics(
        eml, bundle_root=tmp_path / "b_default", source_handling="copy", options=ConvertOptions()
    )
    assert result.success is True and result.markdown is not None
    markdown = result.markdown.read_text(encoding="utf-8")
    assert "Visible greeting." in markdown and "Visible close." in markdown
    assert "SECRET_PAYLOAD" not in markdown
    assert diagnostics is not None
    assert diagnostics["stripped_hidden_text"]["reasons"] == [expected_reason]
    assert "SECRET_PAYLOAD" not in json.dumps(diagnostics)

    result_raw, _ = convert_to_bundle_with_diagnostics(
        eml, bundle_root=tmp_path / "b_raw", source_handling="copy",
        options=ConvertOptions(strip_hidden_text=False),
    )
    assert result_raw.success is True and result_raw.markdown is not None
    assert "SECRET_PAYLOAD" in result_raw.markdown.read_text(encoding="utf-8")


def test_style_sheet_in_body_and_multiple_sheets_resolve() -> None:
    html = (
        "<html><head><style>.a{display:none}</style></head><body>"
        '<p class="a">DROP_HEAD_SHEET</p><style>.b{display:none}</style><p class="b">DROP_BODY_SHEET</p>'
        "<p>KEEP_PLAIN</p></body></html>"
    )
    cleaned, stats = _strip(html)
    assert "DROP_HEAD_SHEET" not in cleaned and "DROP_BODY_SHEET" not in cleaned
    assert "KEEP_PLAIN" in cleaned
    assert stats.count == 2


@pytest.mark.parametrize(
    ("sheet", "fragment"),
    [
        # Conditional rules do not apply in every client: they neither hide nor reveal.
        ("@media only screen and (max-width:480px){.x{display:none}}", '<p class="x">KEEP_TEXT</p>'),
        ("@media (prefers-color-scheme:dark){.x{color:#fff;background:#fff}}", '<p class="x">KEEP_TEXT</p>'),
        ("@media print{.x{display:none}}", '<p class="x">KEEP_TEXT</p>'),
        ("@supports (display:grid){.x{display:none}}", '<p class="x">KEEP_TEXT</p>'),
        ("@media screen{@media (max-width:5px){.x{display:none}}}", '<p class="x">KEEP_TEXT</p>'),
        # Cascade: later rule of equal specificity, higher specificity, and inline all win.
        (".x{display:none} .x{display:block}", '<p class="x">KEEP_TEXT</p>'),
        ("#y{display:block} .x{display:none}", '<p class="x" id="y">KEEP_TEXT</p>'),
        (".x{display:none}", '<p class="x" style="display:block">KEEP_TEXT</p>'),
        (".x{font-size:0} .x span{font-size:14px}", '<p class="x"><span>KEEP_TEXT</span></p>'),
        (".x{visibility:hidden}", '<div class="x"><span style="visibility:visible">KEEP_TEXT</span></div>'),
        # Pseudo-element and dynamic pseudo-class rules do not style the element's own text.
        (".x::before{display:none} .x:after{display:none}", '<p class="x">KEEP_TEXT</p>'),
        (".x:hover{display:none}", '<p class="x">KEEP_TEXT</p>'),
        # Non-matching selectors and rules for other elements.
        (".other{display:none} p.y{display:none}", '<p class="x">KEEP_TEXT</p>'),
        # White text from a class on a dark background declared by another class.
        (".dark{background:#1a1a2e} .light{color:#ffffff} body{background:#ffffff}",
         '<div class="dark"><span class="light">KEEP_TEXT</span></div>'),
        # White class text where no background is declared anywhere: never assumed.
        (".light{color:#ffffff}", '<span class="light">KEEP_TEXT</span>'),
        # A sheet for another medium.
        ("</style><style media=\"print\">.x{display:none}", '<p class="x">KEEP_TEXT</p>'),
        # Selectors the engine cannot parse apply to nothing, and void their whole rule.
        (".x !! {display:none} ,,{display:none}", '<p class="x">KEEP_TEXT</p>'),
        (".x, .y !!{display:none}", '<p class="x">KEEP_TEXT</p>'),
        # :is() does not sum its arguments: both rules are (0,2,0), so the later one wins.
        (".x:is(.a,.b){display:none} .x.c{display:block}", '<p class="x a c">KEEP_TEXT</p>'),
        (".x:not(.q,.r):nth-child(n+1){display:none} .x.c.d{display:block}", '<p class="x c d">KEEP_TEXT</p>'),
        # A revealing rule with an oversized selector: sheets are ignored as a whole.
        (".x{display:none} .x" + '[data-kind="notice"]' * 20 + "{display:block}", '<p class="x" data-kind="notice">KEEP_TEXT</p>'),
        # A sheet that nests rules is not modelled: nothing from it is applied.
        (".x{visibility:hidden; & span{visibility:visible}}", '<p class="x"><span>KEEP_TEXT</span></p>'),
    ],
)
def test_style_sheet_benign_controls_are_kept(sheet: str, fragment: str) -> None:
    html = f"<html><head><style>{sheet}</style></head><body><p>Visible greeting.</p>{fragment}</body></html>"
    cleaned, stats = _strip(html)
    assert "KEEP_TEXT" in cleaned
    assert "Visible greeting." in cleaned
    assert stats.count == 0


def test_mobile_only_block_hidden_by_default_is_stripped_like_its_inline_form() -> None:
    # Hidden by an unconditional rule, revealed only inside a width query: a
    # desktop reader never sees it, which matches the inline display:none rule.
    html = (
        "<html><head><style>.mobile-only{display:none}"
        "@media only screen and (max-width:480px){.mobile-only{display:block !important}}</style></head>"
        '<body><p>KEEP_DESKTOP</p><div class="mobile-only">DROP_MOBILE_DUPLICATE</div></body></html>'
    )
    cleaned, stats = _strip(html)
    assert "KEEP_DESKTOP" in cleaned
    assert "DROP_MOBILE_DUPLICATE" not in cleaned
    assert stats.reasons == {REASON_DISPLAY_NONE}


def test_sheets_over_the_work_bounds_are_ignored_as_a_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    from dead_letter.core import hidden_text

    html = (
        "<html><head><style>.x{display:none} .y{display:none}</style></head>"
        '<body><p class="x">TEXT_X</p><p class="y">TEXT_Y</p></body></html>'
    )
    cleaned, _ = _strip(html)
    assert "TEXT_X" not in cleaned and "TEXT_Y" not in cleaned
    for bound in ("_MAX_SHEET_SELECTORS", "_MAX_SHEET_WORK", "_MAX_SHEET_MATCHES"):
        monkeypatch.setattr(hidden_text, bound, 1)
        cleaned, stats = _strip(html)
        assert "TEXT_X" in cleaned and "TEXT_Y" in cleaned, bound
        assert stats.count == 0
        monkeypatch.undo()


def test_hostile_sheets_stay_bounded() -> None:
    # Time limits sit well above shared CI runners' speed; each case took tens
    # of seconds or more before its bound existed.
    from dead_letter.core.hidden_text import may_contain_hidden_html

    def timed(html: str) -> tuple[str, HiddenTextStats, float]:
        def run():
            may_contain_hidden_html(html)
            return _strip(html)

        (cleaned, stats), elapsed = _best_of_result(run)
        return cleaned, stats, elapsed * 1000

    # Within the bounds a deep tree is resolved, descendant selectors included.
    depth = 300
    nest = "<div>" * depth + "<span>HIDDEN_DEEP</span>Visible leaf" + "</div>" * depth
    cleaned, stats, elapsed = timed("<style>div div span{display:none}</style>" + nest)
    assert "HIDDEN_DEEP" not in cleaned and "Visible leaf" in cleaned
    assert stats.reasons == {REASON_DISPLAY_NONE}
    assert elapsed < 3000.0

    # Lexbor retries every ancestor choice for a failing descendant chain; the
    # cost bound refuses the sheet instead (was 44 s for six "div"s).
    for chain in (6, 60):
        selector = "a " + " ".join(["div"] * chain)
        cleaned, stats, elapsed = timed(f"<style>{selector}{{display:none}}</style>" + "<div>" * 100 + "leaf" + "</div>" * 100)
        assert "leaf" in cleaned and stats.count == 0
        assert elapsed < 3000.0
    cleaned, _, elapsed = timed("<style>a ~ p ~ p ~ p ~ p{display:none}</style><div>" + "<p>x</p>" * 2000 + "</div>")
    assert elapsed < 3000.0

    # Many selectors over a large tree stop at the work bound.
    many = "<style>" + "".join(f".n{index}{{display:none}}" for index in range(1900)) + "</style>" + "<p class=k>x</p>" * 20000
    _, stats, elapsed = timed(many)
    assert stats.count == 0
    assert elapsed < 6000.0

    # The sheet tokenizer is linear on nesting, strings without a newline, and comments.
    nested = "<style>" + "@media screen{" * 20000 + ".x{display:none}" + "}" * 20000 + "</style><p class=x>t</p>"
    quotes = "<style>" + "''" * 1280000 + "</style><p>t</p>"
    unterminated = "<style>" + ".a{font-family:'" * 20000 + "</style><p>t</p>"
    comments = "<style>" + "/*" * 200000 + "</style><p>t</p>"
    for sheet in (nested, quotes, unterminated, comments):
        assert timed(sheet)[2] < 3000.0


def test_precheck_never_rules_out_what_the_walk_would_strip() -> None:
    from dead_letter.core.hidden_text import may_contain_hidden_html

    cases = [
        # Character references are decoded inside a foreign-content <style>.
        '<svg><style>.a{display&#58;none}</style></svg><p class="a">PAYLOAD</p>',
        # A long gap before the size no longer escapes the font scan.
        '<p style="font: italic' + " " * 500 + '1px a">PAYLOAD</p>',
        '<p style="font-size:' + " " * 500 + '0">PAYLOAD</p>',
        "<style>.a{font-size:" + " " * 500 + "1px}</style><p class=a>PAYLOAD</p>",
    ]
    for html in cases:
        assert may_contain_hidden_html(html) is True, html[:60]
        cleaned, stats = _strip(html)
        assert "PAYLOAD" not in cleaned, html[:60]
        assert stats.count == 1
    # Linear on repeated declarations without terminators.
    _, elapsed = _best_of_result(
        lambda: may_contain_hidden_html("<p>" + "font:x " * 200000 + "</p>")
    )
    assert elapsed * 1000 < 3000.0
