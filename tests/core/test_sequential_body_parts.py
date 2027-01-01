"""Consecutive body parts of a non-alternative multipart are all content (#360)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dead_letter.core import _pipeline, convert, convert_bytes, mime
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.types import ConvertOptions, ThreadMode


def _eml(content_type: str, *parts: str, boundary: str = "b") -> bytes:
    body = "".join(f"--{boundary}\n{part}\n" for part in parts)
    return (
        f"From: a@example.com\nSubject: parts\nMIME-Version: 1.0\n"
        f'Content-Type: {content_type}; boundary="{boundary}"\n\n{body}--{boundary}--\n'
    ).encode()


PLAIN = "Content-Type: text/plain\n\nfirst <part> & more\n\nsecond paragraph\nsame paragraph"
HTML = "Content-Type: text/html\n\n<p>third</p>"
IMAGE = "Content-Type: image/png\nContent-Transfer-Encoding: base64\n\naW1hZ2U="


def _parse(raw: bytes):
    return parse_eml_bytes(raw, source="parts.eml")


def test_mixed_plain_then_html_keeps_both_in_order() -> None:
    parsed = _parse(_eml("multipart/mixed", PLAIN, IMAGE, HTML))

    assert parsed.selected_body_kind == "html"
    assert parsed.html_body == (
        "<p>first &lt;part&gt; &amp; more</p>\n"
        "<p>second paragraph<br>\nsame paragraph</p>\n"
        "<p>third</p>"
    )
    assert "first <part> & more" in parsed.text_body


def test_mixed_html_parts_are_concatenated() -> None:
    parsed = _parse(_eml("multipart/mixed", "Content-Type: text/html\n\n<p>one</p>", IMAGE, HTML))

    assert parsed.html_body == "<p>one</p>\n<p>third</p>"


def test_alternative_still_selects_one_representation() -> None:
    parsed = _parse(_eml("multipart/alternative", "Content-Type: text/plain\n\nthird", HTML))

    assert parsed.html_body == "<p>third</p>"
    assert parsed.text_body.strip() == "third"


def test_alternative_followed_by_plain_footer_keeps_the_footer() -> None:
    alternative = (
        'Content-Type: multipart/alternative; boundary="alt"\n\n'
        "--alt\nContent-Type: text/plain\n\nbody text\n"
        "--alt\nContent-Type: text/html\n\n<p>body <b>text</b></p>\n--alt--\n"
    )
    footer = "Content-Type: text/plain\n\nlist footer"

    parsed = _parse(_eml("multipart/mixed", alternative, footer))

    assert parsed.html_body == "<p>body <b>text</b></p>\n<p>list footer</p>"


def test_plain_part_repeating_the_html_text_is_not_duplicated() -> None:
    plain = "Content-Type: text/plain\n\nHello  there,\nworld"
    html = "Content-Type: text/html\n\n<p>Hello there, <b>world</b></p>"

    parsed = _parse(_eml("multipart/mixed", plain, html))

    assert parsed.html_body == "<p>Hello there, <b>world</b></p>"


def test_text_attachments_are_not_body_parts() -> None:
    attachment = (
        'Content-Type: text/plain; name="notes.txt"\n'
        'Content-Disposition: attachment; filename="notes.txt"\n\nattached notes'
    )

    parsed = _parse(_eml("multipart/mixed", HTML, attachment))

    assert parsed.html_body == "<p>third</p>"
    assert parsed.attachments == ["notes.txt"]


def test_plain_only_mixed_parts_stay_plain() -> None:
    parsed = _parse(_eml("multipart/mixed", "Content-Type: text/plain\n\none", "Content-Type: text/plain\n\ntwo"))

    assert parsed.html_body is None
    assert parsed.selected_body_kind == "plain"
    assert parsed.text_body.split() == ["one", "two"]


@pytest.mark.parametrize("mode", [ThreadMode.LATEST, ThreadMode.STRUCTURED])
def test_convert_renders_escaped_plain_part_before_html_part(tmp_path: Path, mode: ThreadMode) -> None:
    source = tmp_path / "parts.eml"
    source.write_bytes(_eml("multipart/mixed", "Content-Type: text/plain\n\nfirst <script>x</script>", IMAGE, HTML))
    output = tmp_path / "parts.md"

    result = convert(source, output=output, options=ConvertOptions(thread_mode=mode))

    assert result.success
    body = output.read_text(encoding="utf-8").split("---\n", 2)[2]
    assert body.index("first") < body.index("third")
    # The plain part is escaped text, never markup.
    assert "first \\<script>x\\</script>" in body


HIDDEN = '<div style="display:none">HIDDEN</div>'
FALLBACK = "empty_visible_html_plain_text_fallback"


def _text(kind: str, content: str) -> str:
    return f"Content-Type: text/{kind}; charset=utf-8\n\n{content}"


def _multipart(subtype: str, *parts: str, boundary: str = "alt") -> str:
    body = "".join(f"--{boundary}\n{part}\n" for part in parts)
    return f'Content-Type: multipart/{subtype}; boundary="{boundary}"\n\n{body}--{boundary}--\n'


def _alt(plain: str, html: str, *, boundary: str = "alt") -> str:
    return _multipart("alternative", _text("plain", plain), _text("html", html), boundary=boundary)


def _render(raw: bytes, **options: Any) -> tuple[str, dict[str, Any]]:
    output = convert_bytes(raw, source_name="parts.eml", options=ConvertOptions(**options))
    assert output.success and output.markdown is not None and output.diagnostics is not None
    return output.markdown.split("---\n", 2)[2].strip(), output.diagnostics


def _segments(raw: bytes) -> list[tuple[str, str, str | None]]:
    return [(s.kind, s.text.strip(), s.fallback_plain) for s in _parse(raw).sequential_body_segments]


def test_segments_keep_mime_order_and_the_alternative_of_each_html_branch() -> None:
    raw = _eml("multipart/mixed", _text("html", "<p>H</p>"), _alt("ALT", "  "), IMAGE, _text("plain", "SIB"))

    assert _segments(raw) == [("html", "<p>H</p>", None), ("html", "", "ALT"), ("plain", "SIB", None)]
    # The composed body is unchanged: an unresolved branch is never in it.
    assert _parse(raw).html_body == "<p>H</p>\n<p>SIB</p>"


@pytest.mark.parametrize("raw", [
    _eml("multipart/alternative", _text("plain", "a"), HTML),
    _eml("multipart/mixed", HTML, IMAGE),
    _eml("multipart/mixed", _text("plain", "a"), _text("plain", "b")),
    _eml("multipart/mixed", _text("plain", "a"), _text("html", "  ")),
    _eml("multipart/mixed", _alt("a", "<p>b</p>")),
])
def test_ordinary_bodies_have_no_segments(raw: bytes) -> None:
    assert _parse(raw).sequential_body_segments == ()


@pytest.mark.parametrize("html", [
    "  ", HIDDEN, "<!-- only a comment -->", "<p>&nbsp;</p>", f"<table><tr><td>{HIDDEN}</td></tr></table>",
    "<html><head><title>Newsletter</title></head><body></body></html>",
    '<a href="https://t.example/"><img src="https://t.example/p.gif" width="1" height="1"></a>',
    "<p>\U000e0041\U000e0042</p>",
])
@pytest.mark.parametrize("sibling", ["html", "plain"])
@pytest.mark.parametrize("sibling_first", [True, False])
def test_an_invisible_branch_is_replaced_in_place(html: str, sibling: str, sibling_first: bool) -> None:
    parts = [_text(sibling, "SIB"), _alt("ALT", html)]
    raw = _eml("multipart/mixed", *(parts if sibling_first else reversed(parts)))

    body, diagnostics = _render(raw, strip_tracking_pixels=True)

    assert body.split() == (["SIB", "ALT"] if sibling_first else ["ALT", "SIB"])
    assert diagnostics["fallback_used"] == FALLBACK
    assert diagnostics["state"] == "review_recommended"


@pytest.mark.parametrize("html", ['<img src="https://x.example/photo.png" width="400" height="300">', "<p>VISIBLE</p>"])
def test_a_visible_branch_keeps_its_html(html: str) -> None:
    body, diagnostics = _render(_eml("multipart/mixed", _text("plain", "SIB"), _alt("ALT", html)))

    assert "SIB" in body and "ALT" not in body
    assert diagnostics["state"] == "normal" and diagnostics["warnings"] == []


@pytest.mark.parametrize("opening", ["<!-- unclosed", "<style>p{}", "<div hidden>", "<textarea>"])
def test_unclosed_markup_cannot_swallow_the_next_part(opening: str) -> None:
    raw = _eml("multipart/mixed", _text("html", f"<p>Intro</p>{opening}"), _alt("ALT", "  "), _text("plain", "END"))

    body, _diagnostics = _render(raw)

    assert body.split() == ["Intro", "ALT", "END"]


def test_an_unclosed_comment_part_leaves_only_the_plain_alternative() -> None:
    body, diagnostics = _render(_eml("multipart/mixed", _text("html", "<!-- unclosed"), _alt("ALT", "  ")))

    assert body == "ALT"
    assert diagnostics["fallback_used"] == FALLBACK


@pytest.mark.parametrize("strip_hidden_text", [True, False])
def test_a_branch_of_several_html_parts_is_replaced_only_as_a_whole(strip_hidden_text: bool) -> None:
    def raw(first: str, second: str) -> bytes:
        chosen = _multipart("mixed", _text("html", first), _text("html", second), boundary="in")
        return _eml(
            "multipart/mixed", _text("html", "<p>SIB</p>"),
            _multipart("alternative", _text("plain", "ALT"), chosen),
        )

    body, diagnostics = _render(raw("<!-- -->", "<p>SHOWN</p>"), strip_hidden_text=strip_hidden_text)
    assert body.split() == ["SIB", "SHOWN"]
    assert diagnostics["fallback_used"] is None

    body, diagnostics = _render(raw("<!-- -->", "  "), strip_hidden_text=strip_hidden_text)
    assert body.split() == ["SIB", "ALT"]
    assert diagnostics["fallback_used"] == FALLBACK


def test_nested_alternatives_use_the_innermost_plain_text_once() -> None:
    inner = _alt("INNER", HIDDEN, boundary="in")
    chosen = _multipart("mixed", _text("html", HIDDEN), inner, boundary="mid")
    outer = _multipart("alternative", _text("plain", "OUTER"), chosen)

    body, _diagnostics = _render(_eml("multipart/mixed", _text("plain", "SIB"), outer))

    assert body.split() == ["SIB", "INNER"]


def test_each_invisible_branch_gets_its_own_plain_text() -> None:
    raw = _eml(
        "multipart/mixed", _alt("ONE", HIDDEN, boundary="x"), _text("html", "<p>MID</p>"), _alt("TWO", "  ", boundary="y"),
    )

    body, diagnostics = _render(raw)

    assert body.split() == ["ONE", "MID", "TWO"]
    assert [w["code"] for w in diagnostics["warnings"]] == [FALLBACK]


def test_a_plain_part_repeating_hidden_html_is_kept() -> None:
    hidden_copy = _text("html", '<div style="display:none">P text</div>')

    for parts in ((_text("plain", "P text"), hidden_copy, _text("html", "<p>V</p>")), (_text("plain", "P text"), hidden_copy)):
        body, diagnostics = _render(_eml("multipart/mixed", *parts))
        assert body.splitlines()[0] == "P text"
        assert ("V" in body) == (len(parts) == 3)
        assert diagnostics["fallback_used"] is None
        assert diagnostics["stripped_hidden_text"]["count"] == 1


@pytest.mark.parametrize("html", [
    "<html><head><title>Subject line</title></head><body><p>Hello there</p></body></html>",
    "<p>Hel<font>lo</font> there</p>",
    "<p>Hello<custom-x>there</custom-x></p>",
    '<p>Hello there</p><div style="display:none">preheader</div>',
])
def test_a_plain_part_repeating_visible_html_is_still_left_out(html: str) -> None:
    body, _diagnostics = _render(_eml("multipart/mixed", _text("plain", "Hello there"), _text("html", html)))

    assert body.count("there") == 1


def test_text_recovered_only_by_mail_parser_keeps_its_alternative(monkeypatch: pytest.MonkeyPatch) -> None:
    # An alternative after the close delimiter whose boundary is too long to
    # restore: without mail-parser's own parts, only its texts are known.
    monkeypatch.setattr(mime, "_match_parser_reading", lambda *_args: None)
    late = _alt("ALT\U000e0041", HIDDEN, boundary="z" * 2_100)
    raw = _eml("multipart/mixed", _text("plain", "SIB")) + f"--b\n{late}--b--\n".encode()

    body, diagnostics = _render(raw)

    assert body.split() == ["SIB", "ALT"]
    assert diagnostics["fallback_used"] == FALLBACK
    assert diagnostics["stripped_hidden_text"] == {"count": 2, "reasons": ["css_display_none", "unicode_tag_smuggling"]}


def test_html_failure_keeps_its_own_fallback_and_the_branch_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    def panic(html: str, **_kwargs: Any) -> Any:
        raise RuntimeError("panic")

    monkeypatch.setattr(_pipeline, "html_to_markdown", panic)
    _body, diagnostics = _render(
        _eml("multipart/mixed", _text("html", "<p>H</p>"), _alt("ALT", HIDDEN)), allow_fallback_on_html_error=True,
    )

    assert diagnostics["fallback_used"] == "html_failure_plain_text_fallback"
    assert diagnostics["confidence"] == "low"
    assert {w["code"] for w in diagnostics["warnings"]} == {"html_markdown_failed", FALLBACK}


# --------------------------------------------------------------------------
# Cross-family review regressions (A01-01 .. A01-11)
# --------------------------------------------------------------------------


def test_top_level_multipart_alternative_isolates_html_parts_in_chosen_branch() -> None:
    """A01-01: whole-body multi-part HTML branches isolate styles and unclosed comments."""
    disclosure = _eml(
        "multipart/alternative",
        _text("plain", "ALT"),
        _multipart(
            "mixed",
            _text("html", "<style>.x{display:block!important}</style>"),
            _text("html", '<p class="x" style="display:none">SECRET</p>'),
            boundary="g",
        ),
    )
    body, diagnostics = _render(disclosure)
    assert body == "ALT"
    assert "SECRET" not in body
    assert diagnostics["fallback_used"] == FALLBACK
    assert diagnostics["confidence"] == "low"
    assert diagnostics["stripped_hidden_text"] == {"count": 1, "reasons": ["css_display_none"]}

    suppression = _eml(
        "multipart/alternative",
        _text("plain", "ALT"),
        _multipart(
            "mixed",
            _text("html", "<!-- unclosed"),
            _text("html", "<p>VISIBLE</p>"),
            boundary="g",
        ),
    )
    body, diagnostics = _render(suppression)
    assert body == "VISIBLE"
    assert diagnostics["fallback_used"] is None


@pytest.mark.parametrize("tail", ['<a href="cid:photo"></a>', "<hr>"])
def test_replaced_branch_suppresses_remaining_invisible_members_and_cids(tail: str) -> None:
    """A01-02: replacing an alternative suppresses every remaining invisible member and its CIDs."""
    img = (
        "Content-Type: image/png\nContent-ID: <photo>\n"
        "Content-Disposition: inline; filename=photo.png\n"
        "Content-Transfer-Encoding: base64\n\niVBORw0KGgo="
    )
    pixel = '<img src="https://t.example/p.gif" width="1" height="1">'
    raw = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _text("plain", "ALT"),
            _multipart("mixed", _text("html", " "), _text("html", pixel), _text("html", tail), boundary="g"),
            boundary="a",
        ),
        img,
    )
    body, diagnostics = _render(raw, embed_inline_images=True, strip_tracking_pixels=True)
    assert body == "H\n\nALT"
    assert "data:image" not in body and "---" not in body
    assert diagnostics["fallback_used"] == FALLBACK
    assert len(diagnostics["stripped_images"]) == 1
    assert diagnostics["stripped_images"][0]["category"] == "tracking_pixel"


def test_multipart_plain_fallback_cleans_each_part_independently_with_blank_lines() -> None:
    """A01-03: fallback plain parts cannot join escape sequences across MIME boundaries."""
    raw = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _multipart("mixed", _text("plain", "A\x1b]x"), _text("plain", "KEEP\x07C"), boundary="g"),
            _text("html", " "),
            boundary="a",
        ),
    )
    body, diagnostics = _render(raw)
    assert "KEEP" in body
    assert body == "H\n\nAx\n\nKEEPC"
    assert diagnostics["fallback_used"] == FALLBACK

    separated = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _multipart("mixed", _text("plain", "First para"), _text("plain", "Second para"), boundary="g"),
            _text("html", " "),
            boundary="a",
        ),
    )
    body, _ = _render(separated)
    assert body == "H\n\nFirst para\n\nSecond para"


def test_nested_alternative_falls_outward_when_inner_fallback_cleans_to_empty() -> None:
    """A01-04: when an inner plain fallback strips to empty, fall outward to enclosing alternatives."""
    raw = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _text("plain", "OUTER"),
            _alt("\U000e0041", HIDDEN, boundary="in"),
            boundary="a",
        ),
    )
    body, diagnostics = _render(raw)
    assert body == "H\n\nOUTER"
    assert diagnostics["fallback_used"] == FALLBACK
    assert diagnostics["confidence"] == "low"
    assert diagnostics["stripped_hidden_text"] == {
        "count": 2,
        "reasons": ["css_display_none", "unicode_tag_smuggling"],
    }


def test_plain_fallback_hidden_text_counted_by_part_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A01-05: non-contiguous text_body and substring-overlapping epilogue recovery count once per part."""
    tag = "\U000e0041"
    non_contiguous = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _multipart(
                "mixed",
                _text("plain", "X" + tag),
                _multipart("alternative", _text("plain", "OLD"), _text("plain", "Y"), boundary="i"),
                boundary="g",
            ),
            _text("html", " "),
            boundary="a",
        ),
    )
    body, diagnostics = _render(non_contiguous)
    assert body == "H\n\nX\n\nY"
    assert diagnostics["stripped_hidden_text"] == {"count": 1, "reasons": ["unicode_tag_smuggling"]}

    monkeypatch.setattr(mime, "_match_parser_reading", lambda *_args: None)
    late = _alt("ALT" + tag, HIDDEN, boundary="z" * 2_100)
    raw = (
        _eml(
            "multipart/mixed",
            _text("plain", "SIBALT" + tag + "Y"),
            "Content-Type: message/rfc822\n\nFrom: a@example.org\n\nbody",
        )
        + f"--b\n{late}--b--\n".encode()
    )
    body, diagnostics = _render(raw)
    assert "SIBALTY" in body and "ALT" in body
    assert diagnostics["stripped_hidden_text"] == {
        "count": 3,
        "reasons": ["css_display_none", "unicode_tag_smuggling"],
    }


def test_rejected_fallback_and_mixed_plain_plus_blank_html_do_not_claim_substitution() -> None:
    """A01-06: empty-after-clean fallback or visible plain sibling never triggers false fallback diagnostics."""
    empty_fallback = _eml("multipart/mixed", _text("plain", "SIB"), _alt("\U000e0041", " "))
    body, diagnostics = _render(empty_fallback)
    assert body == "SIB"
    assert diagnostics["fallback_used"] == "plain_text_reply_parser"
    assert diagnostics["warnings"] == []
    assert diagnostics["state"] == "normal"

    mixed_visible_plain_top = _eml(
        "multipart/alternative",
        _text("plain", "ALT"),
        _multipart("mixed", _text("plain", "VISIBLE"), _text("html", " "), boundary="g"),
    )
    body, diagnostics = _render(mixed_visible_plain_top)
    assert body == "VISIBLE" and "ALT" not in body
    assert diagnostics["fallback_used"] == "plain_text_reply_parser"
    assert diagnostics["warnings"] == []

    mixed_visible_plain_nested = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _text("plain", "ALT"),
            _multipart("mixed", _text("plain", "VISIBLE"), _text("html", " "), boundary="g"),
            boundary="a",
        ),
    )
    body, diagnostics = _render(mixed_visible_plain_nested)
    assert body == "H\n\nVISIBLE" and "ALT" not in body
    assert diagnostics["fallback_used"] is None
    assert diagnostics["warnings"] == []


def test_branch_visibility_matches_code_images_and_directional_marks() -> None:
    """A01-07: alt-less img inside code/pre and format-control-only HTML trigger fallback; visible ones stay."""
    for invisible_html in (
        '<code><img src="cid:photo"></code>',
        '<pre><img src="cid:photo"></pre>',
        "<p>\u200e</p>",
        "<p>\u200f\u202a\u202c</p>",
    ):
        body, diagnostics = _render(_eml("multipart/mixed", _text("html", "<p>H</p>"), _alt("ALT", invisible_html)))
        assert body == "H\n\nALT", invisible_html
        assert diagnostics["fallback_used"] == FALLBACK

    for visible_html, expected in (
        ('<code><img src="cid:photo" alt="diagram"></code>', "diagram"),
        ("<p>Hello\u200e</p>", "Hello\u200e"),
    ):
        body, diagnostics = _render(_eml("multipart/mixed", _text("html", "<p>H</p>"), _alt("ALT", visible_html)))
        assert expected in body and "ALT" not in body
        assert diagnostics["fallback_used"] is None


def test_cleaned_cid_ambiguity_is_established_before_signature_attachment_exclusion() -> None:
    """A01-08: a stripped signature CID cannot hide a cleaned-ID collision with another outer CID."""
    def img(cid: str) -> str:
        return (
            f"Content-Type: image/png\nContent-ID: <{cid}>\n"
            f"Content-Disposition: inline; filename={cid}.png\n"
            "Content-Transfer-Encoding: base64\n\niVBORw0KGgo="
        )

    sig = '<div class="gmail_signature"><img src="cid:photo"></div>'
    for raw in (
        _eml(
            "multipart/mixed",
            _text("html", '<img src="cid:ph\u200boto">'),
            _alt("ALT", sig),
            img("photo"),
            img("ph\u200boto"),
        ),
        _eml(
            "multipart/related",
            _text("html", f'<p><img src="cid:ph\u200boto"></p>{sig}'),
            img("photo"),
            img("ph\u200boto"),
        ),
    ):
        body, diagnostics = _render(raw, embed_inline_images=True)
        assert "data:image" not in body
        assert diagnostics["attachments"] == {"referenced": 2, "retained": 2}
        assert "inline_image_embed_skipped" in [w["code"] for w in diagnostics["warnings"]]


def test_unusable_fallback_is_cleaned_once_regardless_of_blank_member_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A01-09: cleaning an unusable fallback is cached per alternative ID, not repeated per member."""
    payload = "\U000e0041" * 12
    calls = 0
    real_clean = _pipeline.clean_text

    def counted(text: str, *args: Any, **kwargs: Any) -> str:
        nonlocal calls
        if text == payload:
            calls += 1
        return real_clean(text, *args, **kwargs)

    monkeypatch.setattr(_pipeline, "clean_text", counted)
    raw = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _text("plain", payload),
            _multipart("mixed", *[_text("html", " ") for _ in range(9)], boundary="g"),
            boundary="a",
        ),
    )
    body, diagnostics = _render(raw)
    assert body == "H"
    assert diagnostics["fallback_used"] is None
    # One call in bottom-up fallback resolution + one call in ordinary text_body cleaning.
    assert calls == 2


def test_recovered_epilogue_alternative_remains_available_on_html_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A01-10: epilogue-recovered plain alternative survives into scoped panic recovery."""
    monkeypatch.setattr(mime, "_match_parser_reading", lambda *_args: None)
    monkeypatch.setattr(_pipeline, "html_to_markdown", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("panic")))
    late = _alt("ALT\U000e0041", HIDDEN, boundary="z" * 2_100)
    raw = (
        _eml(
            "multipart/mixed",
            _text("html", "<p>H</p>"),
            "Content-Type: message/rfc822\n\nFrom: a@example.org\n\nbody",
        )
        + f"--b\n{late}--b--\n".encode()
    )

    strict = convert_bytes(raw, source_name="t.eml", options=ConvertOptions(allow_fallback_on_html_error=False))
    assert not strict.success
    assert strict.error_code == "html_markdown_failed"
    assert strict.plain_text_fallback_available is True

    recovered = convert_bytes(raw, source_name="t.eml", options=ConvertOptions(allow_fallback_on_html_error=True))
    assert recovered.success and recovered.markdown is not None and recovered.diagnostics is not None
    assert "ALT" in recovered.markdown
    assert recovered.diagnostics["fallback_used"] == "html_failure_plain_text_fallback"


def test_partial_branch_fallback_warning_wording_covers_branch_substitution() -> None:
    """A01-11: warning message wording permits partial branch substitution alongside visible HTML."""
    _body, diagnostics = _render(_eml("multipart/mixed", _text("html", "<p>H</p>"), _alt("ALT", " ")))
    messages = [w["message"] for w in diagnostics["warnings"] if w["code"] == FALLBACK]
    assert len(messages) == 1
    assert "HTML body or branch" in messages[0]


# --------------------------------------------------------------------------
# Delta review regressions (G2-01 .. G2-05)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("stripped_ref", "attachment_cid"), [("photo", "ph\u200boto"), ("ph\u200boto", "photo")])
def test_unresolved_stripped_cid_never_excludes_unrelated_attachment_after_cleaning(
    stripped_ref: str, attachment_cid: str,
) -> None:
    """G2-01: a stripped signature CID that did not match originally never removes an unrelated attachment."""
    img = (
        f"Content-Type: image/png\nContent-ID: <{attachment_cid}>\n"
        "Content-Disposition: inline; filename=x.png\n"
        "Content-Transfer-Encoding: base64\n\niVBORw0KGgo="
    )
    raw = _eml(
        "multipart/mixed",
        _text("html", '<p>H</p><img src="cid:missing">'),
        _alt("ALT", f'<div class="gmail_signature"><img src="cid:{stripped_ref}"></div>'),
        img,
    )
    _body, diagnostics = _render(raw, embed_inline_images=True)
    assert diagnostics["attachments"] == {"referenced": 1, "retained": 1}


def test_multipart_fallback_string_is_shared_across_html_members() -> None:
    """G2-02: materializing fallback_plain once per alternative prevents N * L memory growth."""
    raw = _eml(
        "multipart/mixed",
        _multipart(
            "alternative",
            _multipart("mixed", _text("plain", "X" * 1024), _text("plain", "Y"), boundary="g"),
            _multipart("mixed", *[_text("html", " ") for _ in range(20)], boundary="j"),
            boundary="o",
        ),
    )
    segments = _parse(raw).sequential_body_segments
    assert len(segments) == 20
    assert len({id(s.fallback_plain) for s in segments}) == 1
    assert segments[0].fallback_plain == ("X" * 1024) + "\n\nY"


def test_recovered_epilogue_alternative_does_not_merge_outer_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """G2-03: epilogue fallback integrates into its branch before root alternative selection."""
    monkeypatch.setattr(mime, "_match_parser_reading", lambda *_args: None)
    late = _alt("INNER", HIDDEN, boundary="z" * 2_100)
    raw = (
        _eml(
            "multipart/alternative",
            _text("plain", "OUTER"),
            "Content-Type: message/rfc822\n\nFrom: a@example.org\n\nbody",
        )
        + f"--b\n{late}--b--\n".encode()
    )
    parsed = _parse(raw)
    assert parsed.fallback_text_body == "INNER"
    body, _diagnostics = _render(raw)
    assert "INNER" in body and "OUTER" not in body


def test_panic_recovery_cleans_plain_parts_without_joining_escape_sequences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G2-04: cleaning parsed.text_body_parts independently prevents cross-part OSC swallowing on panic."""
    raw = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _multipart("mixed", _text("plain", "A\x1b]x"), _text("plain", "KEEP\x07C"), boundary="g"),
            _text("html", " "),
            boundary="o",
        ),
    )
    normal_body, normal_diag = _render(raw)
    assert normal_body == "H\n\nAx\n\nKEEPC"
    assert normal_diag["stripped_hidden_text"]["count"] == 2

    monkeypatch.setattr(_pipeline, "html_to_markdown", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("panic")))
    panic_body, panic_diag = _render(raw, allow_fallback_on_html_error=True)
    assert "Ax" in panic_body and "KEEPC" in panic_body
    assert panic_diag["fallback_used"] == "html_failure_plain_text_fallback"
    assert panic_diag["stripped_hidden_text"]["count"] == 2


@pytest.mark.parametrize("control", ["\u200e", "\u200f", "\u202a\u202c"])
def test_format_control_only_plain_parts_do_not_suppress_outer_fallback(control: str) -> None:
    """G2-05: format-control-only plain fallbacks and siblings fall outward to usable alternatives."""
    nested_fallback = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart("alternative", _text("plain", "OUTER"), _alt(control, HIDDEN, boundary="in"), boundary="o"),
    )
    body, diagnostics = _render(nested_fallback)
    assert body == "H\n\nOUTER"
    assert diagnostics["fallback_used"] == FALLBACK

    mixed_sibling = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart(
            "alternative",
            _text("plain", "OUTER"),
            _multipart("mixed", _text("plain", control), _text("html", HIDDEN), boundary="g"),
            boundary="o",
        ),
    )
    body, diagnostics = _render(mixed_sibling)
    assert body == "H\n\nOUTER"
    assert diagnostics["fallback_used"] == FALLBACK

    # Directional marks alongside visible text remain intact.
    visible_marked = _eml(
        "multipart/mixed",
        _text("html", "<p>H</p>"),
        _multipart("alternative", _text("plain", "OUTER"), _alt(f"IN{control}NER", HIDDEN, boundary="in"), boundary="o"),
    )
    body, diagnostics = _render(visible_marked)
    assert body == f"H\n\nIN{control}NER"
    assert diagnostics["fallback_used"] == FALLBACK
