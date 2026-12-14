"""Consecutive body parts of a non-alternative multipart are all content (#360)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dead_letter.core import convert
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
