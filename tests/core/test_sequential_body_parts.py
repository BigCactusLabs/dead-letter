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
