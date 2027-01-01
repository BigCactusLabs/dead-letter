"""Inline images embedded as data URIs carry only allowlisted, verified raster bytes."""

from __future__ import annotations

import base64
import json
import re
from email.message import EmailMessage
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st
from markdown_it import MarkdownIt

from dead_letter.core import ConvertOptions, convert
from dead_letter.core import attachments as attachments_module
from dead_letter.core import mime as mime_module
from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics
from dead_letter.core.attachments import (
    EMBEDDABLE_INLINE_IMAGE_TYPES,
    MAX_EMBEDDED_INLINE_IMAGE_BYTES,
    MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES,
    MAX_EMBEDDED_INLINE_IMAGE_REPEATS,
    MAX_INLINE_IMAGE_BYTES,
    collect_attachment_parts,
    collect_inline_cid_data_uris,
    collect_inline_cid_data_uris_with_skips,
    decode_mime_base64,
)
from dead_letter.core.mime import parse_eml_bytes

_TAGS = "".join(chr(0xE0000 + ord(c)) for c in "HIDDEN")
_CANONICAL_URI_RE = re.compile(
    r"data:image/(?:png|jpeg|gif|webp);base64,"
    r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?"
)
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff\xe0\x00\x10JFIF"
_GIF87A_SIG = b"GIF87a\x01\x00\x01\x00"
_GIF89A_SIG = b"GIF89a\x01\x00\x01\x00"
_WEBP_SIG = b"RIFF\x18\x00\x00\x00WEBPVP8 "


def _convert_related(
    tmp_path: Path, payload: str, *, content_type: str = "image/png"
) -> str:
    source = tmp_path / "m.eml"
    source.write_bytes(
        (
            "From: alice@example.com\r\nSubject: test\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/related; boundary="R"\r\n\r\n'
            "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            '<p>Look</p><img alt="pic" src="cid:pic@x">\r\n'
            f"--R\r\nContent-Type: {content_type}; charset=utf-8\r\nContent-ID: <pic@x>\r\n"
            'Content-Disposition: inline; filename="pic.png"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
            f"{payload}\r\n--R--\r\n"
        ).encode("utf-8")
    )
    result = convert(
        source,
        output=tmp_path / "m.md",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert result.success, result.error
    return Path(result.output).read_text(encoding="utf-8")


def _write_related_bundle(
    tmp_path: Path,
    *,
    html: str,
    parts: list[tuple[str, str, str, bytes, str]],
) -> Path:
    """Write a multipart/related message with ``(cid, filename, content_type, raw_bytes, cte)`` parts."""
    chunks = [
        "From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Inline test\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="R"\r\n\r\n'
        "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        f"{html}\r\n"
    ]
    for cid, filename, content_type, raw_bytes, cte in parts:
        encoded = (
            base64.b64encode(raw_bytes).decode("ascii")
            if cte.lower() == "base64"
            else raw_bytes.decode("latin-1")
        )
        chunks.append(
            f"--R\r\nContent-Type: {content_type}\r\nContent-ID: <{cid}>\r\n"
            f'Content-Disposition: inline; filename="{filename}"\r\n'
            f"Content-Transfer-Encoding: {cte}\r\n\r\n"
            f"{encoded}\r\n"
        )
    chunks.append("--R--\r\n")
    source = tmp_path / "related.eml"
    source.write_bytes("".join(chunks).encode("utf-8"))
    return source


def _live_tokens(markdown: str) -> list[str]:
    md = MarkdownIt("commonmark")
    md.validateLink = lambda _url: True
    found = []
    stack = list(md.parse(markdown))
    while stack:
        token = stack.pop()
        if token.type in {"html_block", "html_inline", "link_open"}:
            found.append(token.type)
        stack.extend(token.children or [])
    return found


@pytest.mark.parametrize(
    "payload",
    [
        "iVBORw0KGgo=)<img/src=x/onerror=alert(1)>[click](javascript:alert(2))" + _TAGS,
        "iVBORw0KGgo=)<img/src=x/onerror=alert(1)>[click](javascript:alert(2))",
    ],
)
def test_text_after_inline_image_padding_never_reaches_the_markdown(tmp_path: Path, payload: str) -> None:
    markdown = _convert_related(tmp_path, payload)

    # The bytes before the padding are what a bundle would write; they are
    # embedded re-encoded, and nothing after the padding is copied.
    assert markdown.strip().splitlines()[-1] == "![pic](data:image/png;base64,iVBORw0KGgo=)"
    assert "onerror" not in markdown and "javascript" not in markdown
    assert not any(0xE0000 <= ord(c) <= 0xE007F for c in markdown)
    assert _live_tokens(markdown) == []


@pytest.mark.parametrize("payload", ["A", "A)<!>", "===="])
def test_undecodable_inline_image_is_not_embedded(tmp_path: Path, payload: str) -> None:
    markdown = _convert_related(tmp_path, payload)

    assert markdown.strip().splitlines()[-1] == "![pic](cid:pic@x)"
    assert "data:" not in markdown
    assert _live_tokens(markdown) == []


def test_inline_image_uri_is_reencoded_from_decoded_bytes(tmp_path: Path) -> None:
    # Decoders skip characters outside the base64 alphabet; the URI must not.
    markdown = _convert_related(tmp_path, "iVBO<>)Rw0K\r\n  Ggo=")

    assert (
        markdown.strip().splitlines()[-1]
        == "![pic](data:image/png;base64,iVBORw0KGgo=)"
    )
    assert _live_tokens(markdown) == []


@pytest.mark.parametrize(
    ("content_type", "raw_bytes"),
    [
        ("image/png", _PNG_SIG + b"tail"),
        ("IMAGE/PNG", _PNG_SIG + b"tail"),
        ("image/jpeg", _JPEG_SIG),
        ("Image/JPEG", _JPEG_SIG),
        ("image/gif", _GIF87A_SIG),
        ("image/gif", _GIF89A_SIG),
        ("image/webp", _WEBP_SIG),
        ("IMAGE/WEBP", _WEBP_SIG),
    ],
)
def test_allowlisted_raster_media_types_with_matching_magic_are_embedded(
    content_type: str, raw_bytes: bytes
) -> None:
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    uris, skipped = collect_inline_cid_data_uris_with_skips(
        [
            {
                "content-id": "<a@x>",
                "mail_content_type": content_type,
                "content_transfer_encoding": "base64",
                "payload": encoded[:4] + "\n" + encoded[4:],
            }
        ]
    )

    assert skipped == {}
    assert uris == {"a@x": f"data:{content_type.lower()};base64,{encoded}"}
    assert _CANONICAL_URI_RE.fullmatch(uris["a@x"])


@pytest.mark.parametrize(
    "content_type",
    [
        "image/svg+xml",
        "IMAGE/SVG+XML",
        "text/html",
        "application/xhtml+xml",
        "application/javascript",
        "text/javascript",
        "application/pdf",
        "image/tiff",
        "image/bmp",
        "image/x-icon",
        "application/x-thing.v1",
        "image/x-icon~1",
        "image/png; name=a.png",
        "image/png)",
        "image/png)<img src=x onerror=1>",
        "image/png(cid:b)",
        "image/<svg>",
        "image",
        "image/",
        "/png",
        "image/png/x",
        "image/pn g",
        "image/p\u00e9ng",
        "image/png\x00",
        '"image/png"',
        "image/[png]",
        "",
    ],
)
def test_non_allowlisted_and_invalid_media_types_are_not_embedded(
    content_type: str,
) -> None:
    assert content_type.strip().lower() not in EMBEDDABLE_INLINE_IMAGE_TYPES
    uris, skipped = collect_inline_cid_data_uris_with_skips(
        [
            {
                "content-id": "<a@x>",
                "mail_content_type": content_type,
                "content_transfer_encoding": "base64",
                "payload": base64.b64encode(_PNG_SIG).decode("ascii"),
            }
        ]
    )

    assert uris == {}
    assert skipped == {"a@x": "disallowed_media_type"}


@pytest.mark.parametrize(
    ("content_type", "spoofed_bytes"),
    [
        ("image/png", b"<svg onload=alert(1)></svg>"),
        ("image/png", b"<html><script>alert(1)</script></html>"),
        ("image/png", _JPEG_SIG),
        ("image/png", b"LOGO"),
        ("image/jpeg", _PNG_SIG),
        ("image/jpeg", b"\xff\xd8\x00\x00"),
        ("image/gif", _PNG_SIG),
        ("image/gif", b"GIF88a1234"),
        ("image/webp", b"RIFF\x18\x00\x00\x00WAVEfmt "),
        ("image/webp", b"RIFF\x00\x00\x00\x00WEB"),
    ],
)
def test_magic_byte_mismatch_is_rejected(content_type: str, spoofed_bytes: bytes) -> None:
    uris, skipped = collect_inline_cid_data_uris_with_skips(
        [
            {
                "content-id": "<spoof@x>",
                "mail_content_type": content_type,
                "content_transfer_encoding": "base64",
                "payload": base64.b64encode(spoofed_bytes).decode("ascii"),
            }
        ]
    )

    assert uris == {}
    assert skipped == {"spoof@x": "magic_byte_mismatch"}


@pytest.mark.parametrize(
    ("payload", "decoded"),
    [
        ("iVBORw0KGgo=TE9HTw==", _PNG_SIG + b"LOGO"),
        ("iVBORw0K\r\nGgo=TE9H\r\nTw==", _PNG_SIG + b"LOGO"),
        # Missing padding is recovered, as for the attachment a bundle writes.
        ("iVBORw0KGgo=", _PNG_SIG),
        ("iVBORw0KGgo", _PNG_SIG),
        ("i V B O R w 0 K G g o =", _PNG_SIG),
        ("iVBOR*w0KGgo=)", _PNG_SIG),
        # Text after the padding is dropped, never copied.
        ("iVBORw0KGgo=)<img src=x onerror=1>", _PNG_SIG),
        # 9-byte PNG prefix ("iVBORw0KGgoA") lets arbitrary 3-byte tails test full alphabet coverage.
        ("iVBORw0KGgoAAAAA", _PNG_SIG + b"\x00\x00\x00\x00"),
        ("iVBORw0KGgoA/+/+", _PNG_SIG + b"\x00\xff\xef\xfe"),
        ("_-_-", b""),
        ("A", b""),
        ("", b""),
    ],
)
def test_every_embedded_uri_is_canonical_base64_of_the_decoded_bytes(
    payload: str, decoded: bytes
) -> None:
    part = {
        "content-id": "<a@x>",
        "mail_content_type": "image/png",
        "content_transfer_encoding": "base64",
        "payload": payload,
    }

    uris = collect_inline_cid_data_uris([part])

    if not decoded:
        assert uris == {}
        return
    assert uris == {
        "a@x": "data:image/png;base64," + base64.b64encode(decoded).decode("ascii")
    }
    assert _CANONICAL_URI_RE.fullmatch(uris["a@x"])


def test_disallowed_and_spoofed_cids_stay_unembedded_for_img_and_a_and_preserve_attachments(
    tmp_path: Path,
) -> None:
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>'
    html_bytes = b"<html><body><script>alert(2)</script></body></html>"
    spoof_png_bytes = b"<svg onload=alert(3)></svg>"
    real_png = _PNG_SIG + b"valid"
    source = _write_related_bundle(
        tmp_path,
        html=(
            '<p><img alt="svg" src="cid:evil-svg@x">'
            '<a href="cid:evil-svg@x">open svg</a>'
            '<a href="cid:evil-html@x">open html</a>'
            '<img alt="spoof" src="cid:spoof-png@x">'
            '<a href="cid:spoof-png@x">open spoof</a>'
            '<img alt="good" src="cid:good-png@x">'
            '<a href="cid:good-png@x">open good</a></p>'
        ),
        parts=[
            ("evil-svg@x", "vector.svg", "image/svg+xml", svg_bytes, "base64"),
            ("evil-html@x", "payload.html", "text/html", html_bytes, "base64"),
            ("spoof-png@x", "spoof.png", "image/png", spoof_png_bytes, "base64"),
            ("good-png@x", "good.png", "image/png", real_png, "base64"),
        ],
    )

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    good_uri = "data:image/png;base64," + base64.b64encode(real_png).decode("ascii")
    assert f"![good]({good_uri})" in md
    assert f"[open good]({good_uri})" in md
    assert "![svg](cid:evil-svg@x)" in md
    assert "[open svg](cid:evil-svg@x)" in md
    assert "[open html](cid:evil-html@x)" in md
    assert "![spoof](cid:spoof-png@x)" in md
    assert "[open spoof](cid:spoof-png@x)" in md
    assert "data:image/svg+xml" not in md
    assert "data:text/html" not in md

    # Original attachment bytes are preserved untouched in the bundle.
    saved = {path.name: path.read_bytes() for path in result.attachments}
    assert saved == {
        "vector.svg": svg_bytes,
        "payload.html": html_bytes,
        "spoof.png": spoof_png_bytes,
        "good.png": real_png,
    }

    assert diag is not None
    assert diag["state"] == "degraded"
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert "5 inline cid: reference(s)" in skip_warnings[0]["message"]
    assert "disallowed_media_type" in skip_warnings[0]["message"]
    assert "magic_byte_mismatch" in skip_warnings[0]["message"]
    # Diagnostics must never echo CIDs, filenames, or payload content.
    serialized_diag = json.dumps(diag)
    assert "evil-svg" not in serialized_diag
    assert "vector.svg" not in serialized_diag
    assert "alert(" not in serialized_diag


def test_oversized_single_inline_image_is_skipped_and_attachment_preserved(tmp_path: Path) -> None:
    oversized = _PNG_SIG + b"\x00" * (MAX_INLINE_IMAGE_BYTES - len(_PNG_SIG) + 1)
    source = _write_related_bundle(
        tmp_path,
        html='<p><img alt="huge" src="cid:huge@x"></p>',
        parts=[("huge@x", "huge.png", "image/png", oversized, "base64")],
    )

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    assert "![huge](cid:huge@x)" in md
    assert "data:image/png" not in md
    assert [p.read_bytes() for p in result.attachments] == [oversized]
    assert diag is not None
    assert diag["state"] == "degraded"
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert "size_limit_exceeded" in skip_warnings[0]["message"]


def test_cumulative_payload_budget_caps_repeated_large_cid_expansion(tmp_path: Path) -> None:
    one_mib_png = _PNG_SIG + b"\x01" * (1024 * 1024 - len(_PNG_SIG))
    expected_allowed = MAX_EMBEDDED_INLINE_IMAGE_BYTES // len(one_mib_png)
    total_refs = expected_allowed + 2
    html = "<p>" + " ".join(f'<img alt="p{i}" src="cid:big@x">' for i in range(total_refs)) + "</p>"
    source = _write_related_bundle(
        tmp_path,
        html=html,
        parts=[("big@x", "big.png", "image/png", one_mib_png, "base64")],
    )

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    assert md.count("data:image/png;base64,") == expected_allowed
    assert md.count("(cid:big@x)") == 2
    assert diag is not None
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert "2 inline cid: reference(s)" in skip_warnings[0]["message"]
    assert "payload_budget_exceeded" in skip_warnings[0]["message"]


def test_repeat_limit_caps_repeated_cid_across_img_a_and_conversation_zones(tmp_path: Path) -> None:
    tiny_png = _PNG_SIG + b"\x00" * 16
    first_half = MAX_EMBEDDED_INLINE_IMAGE_REPEATS - 2
    second_half = 6
    body_refs = "".join(f'<img alt="b{i}" src="cid:icon@x">' for i in range(first_half))
    quote_refs = "".join(
        f'<a href="cid:icon@x">q{i}</a>' if i % 2 else f'<img alt="q{i}" src="cid:icon@x">'
        for i in range(second_half)
    )
    html = (
        f'<div dir="ltr"><p>Latest {body_refs}</p></div>'
        f'<div class="gmail_quote"><div class="gmail_attr">On Mon, Jan 1, 2026 Alice wrote:</div>'
        f'<blockquote class="gmail_quote"><p>{quote_refs}</p></blockquote></div>'
    )
    source = _write_related_bundle(
        tmp_path,
        html=html,
        parts=[("icon@x", "icon.png", "image/png", tiny_png, "base64")],
    )

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="structured"),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    expected_skipped = first_half + second_half - MAX_EMBEDDED_INLINE_IMAGE_REPEATS
    assert md.count("data:image/png;base64,") == MAX_EMBEDDED_INLINE_IMAGE_REPEATS
    assert md.count("(cid:icon@x)") == expected_skipped
    assert diag is not None
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert f"{expected_skipped} inline cid: reference(s)" in skip_warnings[0]["message"]
    assert "repeat_limit_exceeded" in skip_warnings[0]["message"]


def test_total_occurrence_limit_caps_many_distinct_inline_images(tmp_path: Path) -> None:
    total = MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES + 5
    tiny_png = _PNG_SIG + b"\x00" * 8
    html = "<p>" + " ".join(f'<img alt="i{i}" src="cid:img{i}@x">' for i in range(total)) + "</p>"
    parts = [(f"img{i}@x", f"img{i}.png", "image/png", tiny_png, "base64") for i in range(total)]
    source = _write_related_bundle(tmp_path, html=html, parts=parts)

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    assert md.count("data:image/png;base64,") == MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES
    assert md.count("(cid:img") == 5
    assert diag is not None
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert "5 inline cid: reference(s)" in skip_warnings[0]["message"]
    assert "occurrence_limit_exceeded" in skip_warnings[0]["message"]


def test_unreferenced_stripped_or_literal_disallowed_cids_emit_no_spurious_skip_warning(
    tmp_path: Path,
) -> None:
    svg_bytes = b"<svg></svg>"
    source = _write_related_bundle(
        tmp_path,
        html=(
            "<p>Literal (cid:unreferenced@x) and <code>![x](cid:unreferenced@x)</code></p>"
            '<div class="gmail_signature"><img alt="sig" src="cid:sig-svg@x"></div>'
        ),
        parts=[
            ("unreferenced@x", "unused.svg", "image/svg+xml", svg_bytes, "base64"),
            ("sig-svg@x", "sig.svg", "image/svg+xml", svg_bytes, "base64"),
        ],
    )

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=True),
    )

    assert result.success and diag is not None
    assert diag["state"] == "normal"
    assert diag["warnings"] == []


def test_non_base64_inline_image_reports_skip_reason() -> None:
    uris, skipped = collect_inline_cid_data_uris_with_skips(
        [
            {
                "content-id": "<raw@x>",
                "mail_content_type": "image/png",
                "content_transfer_encoding": "quoted-printable",
                "payload": "=89PNG",
            }
        ]
    )

    assert uris == {}
    assert skipped == {"raw@x": "non_base64_payload"}


def test_attached_message_inline_cids_are_never_embedded(tmp_path: Path) -> None:
    from email.message import EmailMessage

    inner = EmailMessage()
    inner["From"] = "inner@example.com"
    inner["To"] = "outer@example.com"
    inner["Subject"] = "Inner with inline PNG"
    inner.set_content('<p>Inner <img alt="pic" src="cid:inner-pic@x"></p>', subtype="html")
    inner.add_related(
        _PNG_SIG + b"inner-bytes",
        maintype="image",
        subtype="png",
        cid="<inner-pic@x>",
        filename="inner.png",
        disposition="inline",
        cte="base64",
    )

    outer = EmailMessage()
    outer["From"] = "outer@example.com"
    outer["To"] = "reader@example.com"
    outer["Subject"] = "Fwd: Inner"
    outer.set_content("<p>Outer body.</p>", subtype="html")
    outer.add_attachment(inner)

    source = tmp_path / "attached_cid.eml"
    source.write_bytes(outer.as_bytes())

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )

    assert result.success and result.markdown is not None
    md = result.markdown.read_text(encoding="utf-8")
    assert "![pic](cid:inner-pic@x)" in md
    assert "data:image/png" not in md
    assert diag is not None
    assert diag["warnings"] == []


def test_outer_html_never_embeds_or_overwrites_with_attached_message_cid(tmp_path: Path) -> None:
    from email.message import EmailMessage

    outer_png = _PNG_SIG + b"OUTER-BYTES"
    inner_png = _PNG_SIG + b"INNER-BYTES"

    # Case 1: only attached message holds cid:x -> outer must not embed it.
    inner1 = EmailMessage()
    inner1["From"] = "inner@example.com"
    inner1["Subject"] = "Inner"
    inner1.set_content("<p>Inner text</p>", subtype="html")
    inner1.add_related(
        inner_png, maintype="image", subtype="png", cid="<x>", filename="inner.png",
        disposition="inline", cte="base64",
    )
    outer1 = EmailMessage()
    outer1["From"] = "outer@example.com"
    outer1["Subject"] = "Outer"
    outer1.set_content('<p>Outer <img alt="o" src="cid:x"></p>', subtype="html")
    outer1.add_attachment(inner1)
    src1 = tmp_path / "inner_only_cid.eml"
    src1.write_bytes(outer1.as_bytes())
    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1, bundle_root=tmp_path / "b1", source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res1.success and res1.markdown is not None
    md1 = res1.markdown.read_text(encoding="utf-8")
    assert "![o](cid:x)" in md1
    assert "data:image/png" not in md1
    assert any(p.name == "inner.png" and p.read_bytes() == inner_png for p in res1.attachments)
    assert diag1 is not None and diag1["warnings"] == []

    # Case 2: outer and inner both declare cid:x -> outer embeds outer bytes only.
    outer2 = EmailMessage()
    outer2["From"] = "outer@example.com"
    outer2["Subject"] = "Outer dup"
    outer2.set_content('<p>Outer <img alt="o" src="cid:x"></p>', subtype="html")
    outer2.add_related(
        outer_png, maintype="image", subtype="png", cid="<x>", filename="outer.png",
        disposition="inline", cte="base64",
    )
    outer2.add_attachment(inner1)
    src2 = tmp_path / "outer_and_inner_cid.eml"
    src2.write_bytes(outer2.as_bytes())
    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2, bundle_root=tmp_path / "b2", source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res2.success and res2.markdown is not None
    md2 = res2.markdown.read_text(encoding="utf-8")
    outer_uri = "data:image/png;base64," + base64.b64encode(outer_png).decode("ascii")
    inner_uri = "data:image/png;base64," + base64.b64encode(inner_png).decode("ascii")
    assert f"![o]({outer_uri})" in md2
    assert inner_uri not in md2
    assert diag2 is not None and diag2["warnings"] == []


def test_exact_skipped_cid_wins_before_percent_decoding_to_eligible_cid(tmp_path: Path) -> None:
    svg_bytes = b"<svg onload=alert(1)></svg>"
    png_bytes = _PNG_SIG + b"REAL-PNG"
    source = _write_related_bundle(
        tmp_path,
        html=(
            '<p><img alt="s" src="cid:a%40b">'
            '<a href="CID:a%40b">link</a>'
            '<img alt="p" src="cid:a@b"></p>'
        ),
        parts=[
            ("a%40b", "exact.svg", "image/svg+xml", svg_bytes, "base64"),
            ("a@b", "other.png", "image/png", png_bytes, "base64"),
        ],
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    png_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    assert "![s](cid:a%40b)" in md
    assert "[link](CID:a%40b)" in md
    assert f"![p]({png_uri})" in md
    assert md.count(png_uri) == 1
    assert diag is not None and diag["state"] == "degraded"
    skip_warnings = [w for w in diag["warnings"] if w["code"] == "inline_image_embed_skipped"]
    assert len(skip_warnings) == 1
    assert "2 inline cid: reference(s)" in skip_warnings[0]["message"]
    assert "disallowed_media_type" in skip_warnings[0]["message"]


def test_dropped_empty_anchor_cannot_synthesize_cid_tag_collision(tmp_path: Path) -> None:
    x_png = _PNG_SIG + b"X-IMAGE"
    private_png = _PNG_SIG + b"PRIVATE-IMAGE"
    source = _write_related_bundle(
        tmp_path,
        html=(
            '<p>dlcid0<a title="noise"></a>- text '
            '(cid:dlcid0<a title="noise"></a>-private)</p>'
            '<img alt="x" src="cid:x">'
        ),
        parts=[
            ("x", "x.png", "image/png", x_png, "base64"),
            ("private", "private.png", "image/png", private_png, "base64"),
        ],
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    x_uri = "data:image/png;base64," + base64.b64encode(x_png).decode("ascii")
    private_uri = "data:image/png;base64," + base64.b64encode(private_png).decode("ascii")
    assert "dlcid0- text (cid:dlcid0-private)" in md
    assert f"![x]({x_uri})" in md
    assert private_uri not in md
    assert diag is not None and diag["warnings"] == []


def test_over_budget_rejections_do_not_slice_large_data_uri() -> None:
    import tracemalloc
    from dead_letter.core._pipeline import _InlineEmbedBudget, _data_uri_decoded_size

    assert _data_uri_decoded_size("data:image/png;base64,YQ==") == 1
    assert _data_uri_decoded_size("data:image/png;base64,YWI=") == 2
    assert _data_uri_decoded_size("data:image/png;base64,YWJj") == 3
    assert _data_uri_decoded_size("data:image/png;base64==,") == 0

    two_mib = _PNG_SIG + b"\x00" * (2 * 1024 * 1024 - len(_PNG_SIG))
    big_uri = "data:image/png;base64," + base64.b64encode(two_mib).decode("ascii")
    budget = _InlineEmbedBudget()
    assert budget.try_embed("big", big_uri) is True
    assert budget.try_embed("big", big_uri) is True

    tracemalloc.start()
    try:
        for _ in range(50):
            assert budget.try_embed("big", big_uri) is False
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 64 * 1024
    assert budget.skipped_reasons["payload_budget_exceeded"] == 50


def test_invisible_char_in_skipped_or_percent_encoded_cid_reports_ambiguity(tmp_path: Path) -> None:
    sub1 = tmp_path / "s1"
    sub1.mkdir()
    src1 = _write_related_bundle(
        sub1,
        html='<p><img alt="s" src="cid:x\u200b@y"></p>',
        parts=[("x@y", "x.svg", "image/svg+xml", b"<svg></svg>", "base64")],
    )
    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1, bundle_root=sub1 / "cab", source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res1.success and res1.markdown is not None
    assert "![s](cid:x@y)" in res1.markdown.read_text(encoding="utf-8")
    assert diag1 is not None
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag1["warnings"]
    )

    sub2 = tmp_path / "s2"
    sub2.mkdir()
    src2 = _write_related_bundle(
        sub2,
        html='<p><img alt="p" src="cid:x\u200b%40y"></p>',
        parts=[("x@y", "x.png", "image/png", _PNG_SIG + b"OK", "base64")],
    )
    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2, bundle_root=sub2 / "cab", source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res2.success and res2.markdown is not None
    md2 = res2.markdown.read_text(encoding="utf-8")
    assert "data:image/png" not in md2
    assert "![p](cid:x%40y)" in md2
    assert diag2 is not None
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag2["warnings"]
    )


@pytest.mark.parametrize("order", ["png_first", "svg_first", "two_pngs"])
def test_duplicate_same_scope_content_ids_are_rejected_as_ambiguous(
    tmp_path: Path, order: str
) -> None:
    png1 = _PNG_SIG + b"FIRST"
    png2 = _PNG_SIG + b"SECOND"
    svg = b"<svg onload=alert(1)></svg>"
    if order == "png_first":
        parts = [
            ("dup@x", "a.png", "image/png", png1, "base64"),
            ("dup@x", "b.svg", "image/svg+xml", svg, "base64"),
        ]
    elif order == "svg_first":
        parts = [
            ("dup@x", "b.svg", "image/svg+xml", svg, "base64"),
            ("dup@x", "a.png", "image/png", png1, "base64"),
        ]
    else:
        parts = [
            ("dup@x", "a.png", "image/png", png1, "base64"),
            ("dup@x", "b.png", "image/png", png2, "base64"),
        ]

    source = _write_related_bundle(
        tmp_path,
        html='<p><img alt="d" src="cid:dup@x"></p>',
        parts=parts,
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    assert "![d](cid:dup@x)" in md
    assert "data:image/" not in md
    assert len(res.attachments) == 2
    assert diag is not None and diag["state"] == "degraded"
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag["warnings"]
    )


def test_mime_quoted_printable_raster_gif_embeds_while_disallowed_svg_is_rejected(
    tmp_path: Path,
) -> None:
    gif = b"GIF89a12345"
    svg = b"<svg onload=alert(1)></svg>"
    source = _write_related_bundle(
        tmp_path,
        html='<p><img alt="g" src="cid:g@x"><img alt="s" src="cid:s@x"></p>',
        parts=[
            ("g@x", "anim.gif", "image/gif", gif, "quoted-printable"),
            ("s@x", "bad.svg", "image/svg+xml", svg, "quoted-printable"),
        ],
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None
    md = res.markdown.read_text(encoding="utf-8")
    gif_uri = "data:image/gif;base64," + base64.b64encode(gif).decode("ascii")
    assert f"![g]({gif_uri})" in md
    assert "![s](cid:s@x)" in md
    assert "data:image/svg+xml" not in md
    assert diag is not None
    assert any(
        w["code"] == "inline_image_embed_skipped" and "disallowed_media_type" in w["message"]
        for w in diag["warnings"]
    )


def test_latest_mode_ignores_dropped_quoted_cid_skips_and_preserves_quote_only_fallback(
    tmp_path: Path,
) -> None:
    tiny_png = _PNG_SIG + b"\x00" * 8
    svg = b"<svg></svg>"
    quoted_refs = "".join(f'<img alt="q{i}" src="cid:icon@x">' for i in range(MAX_EMBEDDED_INLINE_IMAGE_REPEATS + 2))
    html = (
        '<div dir="ltr"><p>Latest reply text.</p></div>'
        '<div class="gmail_quote"><div class="gmail_attr">On Mon, Jan 1, 2026 Alice wrote:</div>'
        f'<blockquote class="gmail_quote"><p>{quoted_refs}<img alt="s" src="cid:old-svg@x"></p></blockquote></div>'
    )
    source = _write_related_bundle(
        tmp_path,
        html=html,
        parts=[
            ("icon@x", "icon.png", "image/png", tiny_png, "base64"),
            ("old-svg@x", "old.svg", "image/svg+xml", svg, "base64"),
        ],
    )

    # Latest mode drops the quoted zone, so it must stay normal with no spurious skip warning.
    res_latest, diag_latest = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab_latest",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="latest"),
    )
    assert res_latest.success and diag_latest is not None
    assert diag_latest["state"] == "normal"
    assert diag_latest["warnings"] == []

    # Structured mode renders the quoted zone and reports both repeat and disallowed skips.
    res_struct, diag_struct = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab_struct",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="structured"),
    )
    assert res_struct.success and diag_struct is not None
    assert diag_struct["state"] == "degraded"
    assert any(
        w["code"] == "inline_image_embed_skipped"
        and "disallowed_media_type" in w["message"]
        and "repeat_limit_exceeded" in w["message"]
        for w in diag_struct["warnings"]
    )

    # Quote-only message in latest mode falls back to rendering the quoted zone and reports its skips.
    sub_quote = tmp_path / "quote_only"
    sub_quote.mkdir()
    quote_only_src = _write_related_bundle(
        sub_quote,
        html='<div class="gmail_quote"><blockquote class="gmail_quote"><p>Only quote <img alt="s" src="cid:old-svg@x"></p></blockquote></div>',
        parts=[("old-svg@x", "old.svg", "image/svg+xml", svg, "base64")],
    )
    res_qo, diag_qo = convert_to_bundle_with_diagnostics(
        quote_only_src,
        bundle_root=sub_quote / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="latest"),
    )
    assert res_qo.success and diag_qo is not None
    assert diag_qo["state"] == "degraded"
    assert any(w["code"] == "inline_image_embed_skipped" for w in diag_qo["warnings"])


def test_signature_stripping_does_not_remove_attached_message_attachment_parts(
    tmp_path: Path,
) -> None:
    outer_png = _PNG_SIG + b"OUTER_SIG"
    inner_png = _PNG_SIG + b"INNER_IMG"

    def _build_attached_message() -> EmailMessage:
        inner = EmailMessage()
        inner["From"] = "inner@example.test"
        inner["Subject"] = "Inner"
        inner.set_content("Inner plain")
        inner.add_alternative('<p>Inner <img alt="in" src="cid:x"></p>', subtype="html")
        inner.get_payload()[1].add_related(
            inner_png, maintype="image", subtype="png", cid="<x>", filename="inner.png"
        )
        return inner

    sig_html = (
        '<div dir="ltr"><p>Main text.</p>'
        '<div class="gmail_signature"><img alt="sig" src="cid:x"></div></div>'
    )

    # Case 1: both outer and inner declare Content-ID <x>; only outer.png is stripped.
    sub1 = tmp_path / "both"
    sub1.mkdir()
    msg1 = EmailMessage()
    msg1["From"] = "outer@example.test"
    msg1["Subject"] = "Both X"
    msg1.set_content("Outer plain")
    msg1.add_alternative(sig_html, subtype="html")
    msg1.get_payload()[1].add_related(
        outer_png, maintype="image", subtype="png", cid="<x>", filename="outer.png"
    )
    msg1.add_attachment(_build_attached_message(), filename="inner.eml")
    src1 = sub1 / "both.eml"
    src1.write_bytes(msg1.as_bytes())

    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab",
        source_handling="copy",
        options=ConvertOptions(strip_signature_images=True),
    )
    assert res1.success and diag1 is not None
    written1 = sorted(p.name for p in res1.attachments)
    assert "outer.png" not in written1
    assert "inner.png" in written1
    assert any(name.endswith(".eml") for name in written1)
    assert diag1["attachments"]["retained"] == len(written1)

    # Case 2: only the attached message declares Content-ID <x>; nothing is stripped from attachment parts.
    sub2 = tmp_path / "inner_only"
    sub2.mkdir()
    msg2 = EmailMessage()
    msg2["From"] = "outer@example.test"
    msg2["Subject"] = "Inner Only X"
    msg2.set_content("Outer plain")
    msg2.add_alternative(sig_html, subtype="html")
    msg2.add_attachment(_build_attached_message(), filename="inner.eml")
    src2 = sub2 / "inner_only.eml"
    src2.write_bytes(msg2.as_bytes())

    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2,
        bundle_root=sub2 / "cab",
        source_handling="copy",
        options=ConvertOptions(strip_signature_images=True),
    )
    assert res2.success and diag2 is not None
    written2 = sorted(p.name for p in res2.attachments)
    assert "inner.png" in written2
    assert any(name.endswith(".eml") for name in written2)
    assert diag2["attachments"]["retained"] == len(written2)


def test_attached_message_invisible_char_cid_does_not_block_outer_embed_with_payloads(
    tmp_path: Path,
) -> None:
    outer_png = _PNG_SIG + b"OUTER_AB"
    inner_png = _PNG_SIG + b"INNER_ZWSP"

    inner = EmailMessage()
    inner["From"] = "inner@example.test"
    inner["Subject"] = "Inner"
    inner.set_content("Inner plain")
    inner.add_alternative('<p>Inner <img alt="in" src="cid:a\u200bb"></p>', subtype="html")
    inner.get_payload()[1].add_related(
        inner_png, maintype="image", subtype="png", cid="<a\u200bb>", filename="inner.png"
    )

    outer = EmailMessage()
    outer["From"] = "outer@example.test"
    outer["Subject"] = "Outer AB"
    outer.set_content("Outer plain")
    outer.add_alternative('<p>Outer <img alt="ok" src="cid:ab"></p>', subtype="html")
    outer.get_payload()[1].add_related(
        outer_png, maintype="image", subtype="png", cid="<ab>", filename="outer.png"
    )
    outer.add_attachment(inner, filename="inner.eml")
    source = tmp_path / "outer_ab_inner_zwsp.eml"
    source.write_bytes(outer.as_bytes())

    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None and diag is not None
    md = res.markdown.read_text(encoding="utf-8")
    expected_uri = "data:image/png;base64," + base64.b64encode(outer_png).decode("ascii")
    assert f"![ok]({expected_uri})" in md
    assert diag["state"] == "normal"
    assert diag["warnings"] == []


def test_markdown_url_encoding_does_not_retarget_sibling_cid(tmp_path: Path) -> None:
    png_literal = _PNG_SIG + b"LITERAL_EXACT"
    png_encoded = _PNG_SIG + b"ENCODED_SIBLING"
    svg_encoded = b"<svg onload=alert(1)></svg>"
    uri_literal = "data:image/png;base64," + base64.b64encode(png_literal).decode("ascii")
    uri_encoded = "data:image/png;base64," + base64.b64encode(png_encoded).decode("ascii")

    # Backtick in literal CID vs pre-encoded %60 sibling (both eligible PNGs).
    sub1 = tmp_path / "backtick_png"
    sub1.mkdir()
    src1 = _write_related_bundle(
        sub1,
        html='<p><img alt="i" src="cid:a`b@x"> <a href="cid:a`b@x">l</a></p>',
        parts=[
            ("a`b@x", "lit.png", "image/png", png_literal, "base64"),
            ("a%60b@x", "enc.png", "image/png", png_encoded, "base64"),
        ],
    )
    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res1.success and res1.markdown is not None and diag1 is not None
    md1 = res1.markdown.read_text(encoding="utf-8")
    assert f"![i]({uri_literal})" in md1
    assert f"[l]({uri_literal})" in md1
    assert uri_encoded not in md1
    assert diag1["state"] == "normal"

    # Backtick literal PNG vs %60 SVG sibling: literal PNG still embeds without warning.
    sub2 = tmp_path / "backtick_svg"
    sub2.mkdir()
    src2 = _write_related_bundle(
        sub2,
        html='<p><img alt="i" src="cid:a`b@x"> <a href="cid:a`b@x">l</a></p>',
        parts=[
            ("a`b@x", "lit.png", "image/png", png_literal, "base64"),
            ("a%60b@x", "enc.svg", "image/svg+xml", svg_encoded, "base64"),
        ],
    )
    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2,
        bundle_root=sub2 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res2.success and res2.markdown is not None and diag2 is not None
    md2 = res2.markdown.read_text(encoding="utf-8")
    assert f"![i]({uri_literal})" in md2
    assert f"[l]({uri_literal})" in md2
    assert diag2["state"] == "normal"
    assert diag2["warnings"] == []

    # Non-ASCII UTF-8 literal CID (café@x) vs percent-encoded sibling (caf%C3%A9@x).
    sub3 = tmp_path / "utf8_png"
    sub3.mkdir()
    src3 = _write_related_bundle(
        sub3,
        html='<p><img alt="c" src="cid:caf\u00e9@x"></p>',
        parts=[
            ("caf\u00e9@x", "lit.png", "image/png", png_literal, "base64"),
            ("caf%C3%A9@x", "enc.png", "image/png", png_encoded, "base64"),
        ],
    )
    res3, diag3 = convert_to_bundle_with_diagnostics(
        src3,
        bundle_root=sub3 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res3.success and res3.markdown is not None and diag3 is not None
    md3 = res3.markdown.read_text(encoding="utf-8")
    assert f"![c]({uri_literal})" in md3
    assert uri_encoded not in md3


def test_text_preserving_fallback_on_sentinel_exhaustion_never_rewrites_synthetic_cid(
    tmp_path: Path,
) -> None:
    from dead_letter.core.html_to_markdown_adapter import _LESS_THAN_SENTINEL_RANGES

    x_png = _PNG_SIG + b"X_OK"
    priv_png = _PNG_SIG + b"PRIVATE_SECRET"
    all_sentinels = "".join(
        chr(cp)
        for start, stop in _LESS_THAN_SENTINEL_RANGES
        for cp in range(start, stop)
    )
    html = (
        f'<p>{all_sentinels} ![lit](https://example.test)</p>'
        '<p><img src="q" alt="(cid:dlcid0">-private)</p>'
        '<p><img alt="ok" src="cid:x"></p>'
    )
    source = _write_related_bundle(
        tmp_path,
        html=html,
        parts=[
            ("x", "x.png", "image/png", x_png, "base64"),
            ("private", "priv.png", "image/png", priv_png, "base64"),
        ],
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_hidden_text=False),
    )
    assert res.success and res.markdown is not None and diag is not None
    md = res.markdown.read_text(encoding="utf-8")
    assert "(cid:dlcid0-private)" in md
    assert "data:image/png" not in md
    assert any(w["code"] == "html_content_skipped" for w in diag["warnings"])


def test_invisible_char_inside_percent_escape_and_leading_space_are_flagged_ambiguous(
    tmp_path: Path,
) -> None:
    png = _PNG_SIG + b"SAFE_PNG"
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    # Invisible character splitting %40 into %4<ZWSP>0 must not silently match a@b.
    sub1 = tmp_path / "split_escape"
    sub1.mkdir()
    src1 = _write_related_bundle(
        sub1,
        html='<p><img alt="p" src="cid:a%4\u200b0b"></p>',
        parts=[("a@b", "a.png", "image/png", png, "base64")],
    )
    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res1.success and res1.markdown is not None and diag1 is not None
    assert uri not in res1.markdown.read_text(encoding="utf-8")
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag1["warnings"]
    )

    # Leading whitespace before cid: combined with invisible character in target.
    sub2 = tmp_path / "leading_space"
    sub2.mkdir()
    src2 = _write_related_bundle(
        sub2,
        html='<p><img alt="p" src=" cid:a\u200bb"></p>',
        parts=[("ab", "ab.png", "image/png", png, "base64")],
    )
    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2,
        bundle_root=sub2 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res2.success and res2.markdown is not None and diag2 is not None
    assert uri not in res2.markdown.read_text(encoding="utf-8")
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag2["warnings"]
    )

    # Negative control: clean percent-encoded cid:photo%40phone still embeds when prose has ZWSP.
    sub3 = tmp_path / "clean_percent_with_prose_zwsp"
    sub3.mkdir()
    src3 = _write_related_bundle(
        sub3,
        html='<p>Hello\u200bworld <img alt="ok" src="cid:photo%40phone"></p>',
        parts=[("photo@phone", "p.png", "image/png", png, "base64")],
    )
    res3, diag3 = convert_to_bundle_with_diagnostics(
        src3,
        bundle_root=sub3 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res3.success and res3.markdown is not None and diag3 is not None
    assert f"![ok]({uri})" in res3.markdown.read_text(encoding="utf-8")
    assert not any(w["code"] == "inline_image_embed_skipped" for w in diag3["warnings"])


def test_duplicate_outer_cids_are_excluded_from_filename_map_and_protected_from_signature_stripping(
    tmp_path: Path,
) -> None:
    from dead_letter.core.mime import parse_eml

    gif1 = b"GIF89aFIRST"
    gif2 = b"GIF89aSECOND"
    html = (
        '<div dir="ltr"><p>Main message.</p>'
        '<div class="gmail_signature"><img alt="sig" src="cid:dup@x"></div></div>'
    )
    source = _write_related_bundle(
        tmp_path,
        html=html,
        parts=[
            ("dup@x", "x.gif", "image/gif", gif1, "base64"),
            ("dup@x", "y.gif", "image/gif", gif2, "base64"),
        ],
    )
    parsed = parse_eml(source, include_inline_data_uris=False)
    assert "dup@x" not in parsed.inline_cid_to_filename
    assert "dup@x" in parsed.ambiguous_inline_cids

    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab",
        source_handling="copy",
        options=ConvertOptions(strip_signature_images=True),
    )
    assert res.success and diag is not None
    written = sorted(p.name for p in res.attachments)
    assert written == ["x.gif", "y.gif"]
    assert diag["attachments"]["retained"] == 2


def test_outer_body_part_content_id_participates_in_ambiguity_and_exact_first_resolution(
    tmp_path: Path,
) -> None:
    gif = b"GIF89aBODYCID"
    gif_uri = "data:image/gif;base64," + base64.b64encode(gif).decode("ascii")

    # Case 1: outer HTML body and outer GIF share Content-ID <x@a> -> ambiguous, not embedded.
    sub1 = tmp_path / "body_dup"
    sub1.mkdir()
    src1 = sub1 / "body_dup.eml"
    src1.write_bytes(
        (
            "From: sender@example.test\r\n"
            "To: recipient@example.test\r\n"
            "Subject: Body CID dup\r\n"
            "MIME-Version: 1.0\r\n"
            'Content-Type: multipart/related; boundary="R"\r\n\r\n'
            "--R\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "Content-ID: <x@a>\r\n\r\n"
            '<p><img alt="g" src="cid:x@a"></p>\r\n'
            "--R\r\n"
            "Content-Type: image/gif\r\n"
            "Content-Transfer-Encoding: base64\r\n"
            "Content-ID: <x@a>\r\n"
            'Content-Disposition: inline; filename="x.gif"\r\n\r\n'
            + base64.b64encode(gif).decode("ascii")
            + "\r\n--R--\r\n"
        ).encode("utf-8")
    )
    res1, diag1 = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res1.success and res1.markdown is not None and diag1 is not None
    assert gif_uri not in res1.markdown.read_text(encoding="utf-8")
    assert any(
        w["code"] == "inline_image_embed_skipped" and "ambiguous_content_id" in w["message"]
        for w in diag1["warnings"]
    )

    # Case 2: outer HTML body has exact Content-ID <x%40a>, GIF has <x@a>;
    # cid:x%40a must match the HTML body (disallowed_media_type), not decode onto the GIF.
    sub2 = tmp_path / "body_exact"
    sub2.mkdir()
    src2 = sub2 / "body_exact.eml"
    src2.write_bytes(
        (
            "From: sender@example.test\r\n"
            "To: recipient@example.test\r\n"
            "Subject: Body CID exact\r\n"
            "MIME-Version: 1.0\r\n"
            'Content-Type: multipart/related; boundary="R"\r\n\r\n'
            "--R\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "Content-ID: <x%40a>\r\n\r\n"
            '<p><img alt="g" src="cid:x%40a"></p>\r\n'
            "--R\r\n"
            "Content-Type: image/gif\r\n"
            "Content-Transfer-Encoding: base64\r\n"
            "Content-ID: <x@a>\r\n"
            'Content-Disposition: inline; filename="x.gif"\r\n\r\n'
            + base64.b64encode(gif).decode("ascii")
            + "\r\n--R--\r\n"
        ).encode("utf-8")
    )
    res2, diag2 = convert_to_bundle_with_diagnostics(
        src2,
        bundle_root=sub2 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res2.success and res2.markdown is not None and diag2 is not None
    assert gif_uri not in res2.markdown.read_text(encoding="utf-8")
    assert any(
        w["code"] == "inline_image_embed_skipped" and "disallowed_media_type" in w["message"]
        for w in diag2["warnings"]
    )


def test_path_b_latest_mode_omits_quoted_cid_skips_and_preserves_structured_and_quote_only(
    tmp_path: Path,
) -> None:
    tiny_png = _PNG_SIG + b"\x00" * 8
    svg = b"<svg></svg>"
    quoted_refs = "".join(
        f'<img alt="q{i}" src="cid:icon@x">'
        for i in range(MAX_EMBEDDED_INLINE_IMAGE_REPEATS + 2)
    )
    generic_html = (
        "<p>Latest reply line.</p>"
        "<p>On Tue, Dec 1, 2026 at 2:00 PM Alice &lt;alice@example.com&gt; wrote:</p>"
        f'<p>{quoted_refs}<img alt="s" src="cid:old-svg@x"></p>'
    )
    sub1 = tmp_path / "generic_reply"
    sub1.mkdir()
    src1 = _write_related_bundle(
        sub1,
        html=generic_html,
        parts=[
            ("icon@x", "icon.png", "image/png", tiny_png, "base64"),
            ("old-svg@x", "old.svg", "image/svg+xml", svg, "base64"),
        ],
    )
    res_latest, diag_latest = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab_latest",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="latest"),
    )
    assert res_latest.success and res_latest.markdown is not None and diag_latest is not None
    assert "Latest reply line." in res_latest.markdown.read_text(encoding="utf-8")
    assert diag_latest["warnings"] == []

    res_struct, diag_struct = convert_to_bundle_with_diagnostics(
        src1,
        bundle_root=sub1 / "cab_struct",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="structured"),
    )
    assert res_struct.success and diag_struct is not None
    assert any(
        w["code"] == "inline_image_embed_skipped"
        and "disallowed_media_type" in w["message"]
        and "repeat_limit_exceeded" in w["message"]
        for w in diag_struct["warnings"]
    )

    # Outlook-style From/Sent headers on Path B also suppress dropped quoted skips in latest mode.
    outlook_html = (
        "<p>Latest Outlook reply.</p>"
        "<p>From: Alice &lt;alice@example.com&gt;<br>"
        "Sent: Tuesday, December 1, 2026 2:00 PM<br>"
        "To: Bob &lt;bob@example.com&gt;<br>"
        "Subject: Re: Budget</p>"
        f'<p><img alt="s" src="cid:old-svg@x">{quoted_refs}</p>'
    )
    sub2 = tmp_path / "outlook_reply"
    sub2.mkdir()
    src2 = _write_related_bundle(
        sub2,
        html=outlook_html,
        parts=[
            ("icon@x", "icon.png", "image/png", tiny_png, "base64"),
            ("old-svg@x", "old.svg", "image/svg+xml", svg, "base64"),
        ],
    )
    res_ol, diag_ol = convert_to_bundle_with_diagnostics(
        src2,
        bundle_root=sub2 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="latest"),
    )
    assert res_ol.success and diag_ol is not None
    assert diag_ol["warnings"] == []

    # Path B quote-only fallback still reports skips from the rendered quoted zone.
    sub3 = tmp_path / "path_b_quote_only"
    sub3.mkdir()
    src3 = _write_related_bundle(
        sub3,
        html='<blockquote><p>Only quoted <img alt="s" src="cid:old-svg@x"></p></blockquote>',
        parts=[("old-svg@x", "old.svg", "image/svg+xml", svg, "base64")],
    )
    res_qo, diag_qo = convert_to_bundle_with_diagnostics(
        src3,
        bundle_root=sub3 / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False, thread_mode="latest"),
    )
    assert res_qo.success and diag_qo is not None
    assert any(
        w["code"] == "inline_image_embed_skipped" and "disallowed_media_type" in w["message"]
        for w in diag_qo["warnings"]
    )


def test_dropped_code_and_pre_cid_destinations_do_not_emit_skip_warnings(
    tmp_path: Path,
) -> None:
    svg = b"<svg onload=alert(1)></svg>"
    source = _write_related_bundle(
        tmp_path,
        html='<pre><a href="cid:bad@x">content</a></pre><p><code><img src="cid:bad@x"></code></p>',
        parts=[("bad@x", "bad.svg", "image/svg+xml", svg, "base64")],
    )
    res, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cab",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True),
    )
    assert res.success and res.markdown is not None and diag is not None
    assert "content" in res.markdown.read_text(encoding="utf-8")
    assert diag["state"] == "normal"
    assert diag["warnings"] == []


def _inline_part(payload: str, content_type: str = "image/png", **extra: str) -> dict[str, str]:
    return {
        "content-id": "<pic@x>",
        "mail_content_type": content_type,
        "content_transfer_encoding": "base64",
        "payload": payload,
        **extra,
    }


class _DecodeSpy:
    """Record the input size of every decode made by the attachment helpers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lenient: list[int] = []
        self.raw: list[int] = []
        real_lenient = attachments_module.decode_mime_base64
        real_raw = base64.b64decode

        def lenient(payload: bytes | str, **kwargs: object) -> bytes:
            self.lenient.append(len(payload))
            return real_lenient(payload, **kwargs)  # type: ignore[arg-type]

        class Base64Proxy:
            b64encode = staticmethod(base64.b64encode)

            @staticmethod
            def b64decode(data: bytes, *args: object, **kwargs: object) -> bytes:
                self.raw.append(len(data))
                return real_raw(data, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(attachments_module, "decode_mime_base64", lenient)
        monkeypatch.setattr(attachments_module, "base64", Base64Proxy)


_OVERSIZED = MAX_INLINE_IMAGE_BYTES + 1


@pytest.mark.parametrize("line_length", [0, 76], ids=["unwrapped", "crlf-wrapped"])
@pytest.mark.parametrize(
    ("content_type", "leading", "reason"),
    [
        ("image/png", _PNG_SIG, "size_limit_exceeded"),
        ("image/jpeg", _JPEG_SIG, "size_limit_exceeded"),
        ("image/gif", _GIF89A_SIG, "size_limit_exceeded"),
        ("image/webp", _WEBP_SIG, "size_limit_exceeded"),
        ("image/webp", b"RIFF\x18\x00\x00\x00WAVEfmt ", "magic_byte_mismatch"),
        ("image/png", b"<svg xmlns='http://www.w3.org/2000/svg'>", "magic_byte_mismatch"),
        ("image/png", b"<html><script>alert(1)</script>", "magic_byte_mismatch"),
    ],
)
def test_oversized_strict_base64_is_rejected_from_its_leading_bytes(
    monkeypatch: pytest.MonkeyPatch, content_type: str, leading: bytes, reason: str, line_length: int,
) -> None:
    payload = base64.b64encode(leading.ljust(_OVERSIZED, b"\x00")).decode("ascii")
    if line_length:
        payload = "\r\n".join(payload[i:i + line_length] for i in range(0, len(payload), line_length))
    spy = _DecodeSpy(monkeypatch)

    result = collect_inline_cid_data_uris_with_skips([_inline_part(payload, content_type)])

    assert result == ({}, {"pic@x": reason})
    assert spy.lenient == []
    assert spy.raw == [16]


@pytest.mark.parametrize("remainder", [0, 1, 2])
def test_strict_base64_size_limit_is_exact(remainder: int) -> None:
    # Each remainder gives a different amount of padding.
    limit = 300 + remainder
    at_limit = _PNG_SIG.ljust(limit, b"\x01")
    payloads = [base64.b64encode(image).decode("ascii") for image in (at_limit, at_limit + b"\x01")]

    assert [
        collect_inline_cid_data_uris_with_skips([_inline_part(payload)], max_image_bytes=limit)
        for payload in payloads
    ] == [
        ({"pic@x": f"data:image/png;base64,{payloads[0]}"}, {}),
        ({}, {"pic@x": "size_limit_exceeded"}),
    ]


def test_small_image_with_megabytes_of_trailing_text_is_still_embedded() -> None:
    encoded = base64.b64encode(_PNG_SIG + b"tiny!").decode("ascii")
    assert encoded.endswith("==")

    uris, skipped = collect_inline_cid_data_uris_with_skips(
        [_inline_part(encoded + "\r\n" + "trailing text " * (3 * 1024 * 1024 // 14))]
    )

    assert uris == {"pic@x": f"data:image/png;base64,{encoded}"}
    assert skipped == {}


@pytest.mark.parametrize("junk", ["!", "\u00e9", "\ud800", " "])
def test_megabytes_of_junk_are_undecodable_not_oversized(junk: str) -> None:
    result = collect_inline_cid_data_uris_with_skips([_inline_part(junk * (3 * 1024 * 1024))])

    assert result == ({}, {"pic@x": "undecodable_payload"})


def _reference_result(payload: str, content_type: str, limit: int) -> tuple[dict[str, str], dict[str, str]]:
    """Decode in full first, then check magic and size."""
    try:
        decoded = decode_mime_base64(payload)
    except ValueError:
        decoded = b""
    if not decoded:
        return {}, {"pic@x": "undecodable_payload"}
    if not attachments_module._matches_raster_magic(content_type, decoded):
        return {}, {"pic@x": "magic_byte_mismatch"}
    if len(decoded) > limit:
        return {}, {"pic@x": "size_limit_exceeded"}
    return {"pic@x": f"data:{content_type};base64,{base64.b64encode(decoded).decode('ascii')}"}, {}


_LEADING = st.sampled_from([_PNG_SIG, _JPEG_SIG, _GIF87A_SIG, _WEBP_SIG, b"RIFF1234WAVE", b"<svg>", b""])
_ENCODED = st.builds(
    lambda lead, tail: base64.b64encode(lead + tail).decode("ascii"), _LEADING, st.binary(max_size=40),
)
_BASE64ISH = st.text(alphabet="ABCQRSabcz019+/== \r\n\t\v\f!-_\x00\u00e9\ud800", max_size=12)


@settings(max_examples=1000, deadline=None)
@given(
    payload=st.one_of(
        _ENCODED,
        _BASE64ISH,
        st.builds("".join, st.tuples(_ENCODED, _BASE64ISH)),
        st.builds(lambda text, cut, noise: text[:cut] + noise + text[cut:], _ENCODED, st.integers(0, 60), _BASE64ISH),
        st.builds(lambda text, cut: text[:-cut], _ENCODED, st.integers(1, 3)),
    ),
    content_type=st.sampled_from(sorted(EMBEDDABLE_INLINE_IMAGE_TYPES)),
    limit=st.integers(0, 48),
)
def test_bounded_decode_matches_full_decode(payload: str, content_type: str, limit: int) -> None:
    raw = [_inline_part(payload, content_type, filename="pic.png")]
    expected = _reference_result(payload, content_type, limit)

    assert collect_inline_cid_data_uris_with_skips(raw, max_image_bytes=limit) == expected

    base64_parts: dict = {}
    collect_attachment_parts(raw, base64_parts=base64_parts)
    decoded_payloads = {key: part.payload for key, part in base64_parts.items()}
    assert collect_inline_cid_data_uris_with_skips(
        raw, max_image_bytes=limit, decoded_payloads=decoded_payloads
    ) == expected


def _mixed_bundle_message() -> tuple[bytes, dict[str, bytes]]:
    """A message above the stub threshold with every kind of inline part."""
    images = {
        "good": _PNG_SIG + b"good" * 40_000,
        "unnamed": _GIF89A_SIG + b"unnamed",
        "huge": _PNG_SIG.ljust(_OVERSIZED, b"\x07"),
        "spoofed": b"<svg>" + b" " * 100,
        "report": b"%PDF-" + b"stubbed" * 30_000,
        "stubbed-png": _PNG_SIG + b"no content id" * 10_000,
    }

    def part(name: str, body: str, *, kind: str = "image/png", cid: bool = True, cte: str = "base64",
             named: bool = True, disposition: str = "inline") -> str:
        filename = f'; filename="{name}.bin"' if named else ""
        return (
            f"--R\r\nContent-Type: {kind}\r\n"
            + (f"Content-ID: <{name}@x>\r\n" if cid else "")
            + f"Content-Disposition: {disposition}{filename}\r\n"
            f"Content-Transfer-Encoding: {cte}\r\n\r\n{body}\r\n"
        )

    encoded = {name: base64.encodebytes(data).decode("ascii").replace("\n", "\r\n") for name, data in images.items()}
    message = (
        "From: alice@example.com\r\nSubject: Mixed\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="R"\r\n\r\n'
        "--R\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        + "".join(f'<img alt="{n}" src="cid:{n}@x">' for n in ("good", "unnamed", "huge", "spoofed", "empty", "junk"))
        + "\r\n"
        + part("good", encoded["good"])
        + part("unnamed", encoded["unnamed"], kind="image/gif", named=False)
        + part("huge", encoded["huge"])
        + part("spoofed", encoded["spoofed"])
        + part("empty", "")
        + part("junk", "A")
        + part("report", encoded["report"], kind="application/pdf", cid=False, disposition="attachment")
        + part("stubbed-png", encoded["stubbed-png"], cid=False, disposition="attachment")
        + "--R--\r\n"
    )
    return message.encode("ascii"), images


def test_bundle_parse_reuses_decoded_attachment_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    raw, images = _mixed_bundle_message()
    real_collect = mime_module.collect_inline_cid_data_uris_with_skips

    def parse(**kwargs: bool) -> tuple:
        parsed = parse_eml_bytes(raw, source="mixed.eml", include_inline_data_uris=True, **kwargs)
        return parsed, (parsed.inline_cid_to_data_uri, parsed.inline_cid_skip_reasons)

    def without_reuse(*args: object, **kwargs: object) -> object:
        kwargs.pop("decoded_payloads")
        return real_collect(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(mime_module, "collect_inline_cid_data_uris_with_skips", without_reuse)
        baseline, baseline_inline = parse(include_attachment_payloads=True)
    _, plain_inline = parse(include_attachment_payloads=False)

    seen: list[tuple[set[bytes], list[int], list[int]]] = []
    spy = _DecodeSpy(monkeypatch)

    def recorded(*args: object, **kwargs: object) -> object:
        lenient, strict = len(spy.lenient), len(spy.raw)
        result = real_collect(*args, **kwargs)  # type: ignore[arg-type]
        seen.append((set(kwargs["decoded_payloads"].values()), spy.lenient[lenient:], spy.raw[strict:]))  # type: ignore[attr-defined]
        return result

    monkeypatch.setattr(mime_module, "collect_inline_cid_data_uris_with_skips", recorded)
    parsed, inline = parse(include_attachment_payloads=True)

    assert parsed == baseline
    assert inline == baseline_inline == plain_inline
    assert inline == (
        {
            "good@x": "data:image/png;base64," + base64.b64encode(images["good"]).decode("ascii"),
            "unnamed@x": "data:image/gif;base64," + base64.b64encode(images["unnamed"]).decode("ascii"),
        },
        {
            "huge@x": "size_limit_exceeded",
            "spoofed@x": "magic_byte_mismatch",
            "empty@x": "undecodable_payload",
            "junk@x": "undecodable_payload",
        },
    )
    payloads = {part.filename: part.payload for part in parsed.attachment_parts}
    for name in ("good", "huge", "spoofed", "report", "stubbed-png"):
        assert payloads[f"{name}.bin"] == images[name]
    assert payloads["empty.bin"] == b""

    [(reused, lenient, strict)] = seen
    # Restored bytes only: no stub marker, empty payload or failed decode.
    assert {images[name] for name in ("good", "huge", "spoofed", "report", "stubbed-png")} <= reused
    assert b"" not in reused
    assert not any(value.startswith(b"\x00DLSTUB:") for value in reused)
    # Only parts the attachment pass did not decode to bytes are decoded here.
    assert max([0, *lenient, *strict]) < 100


def test_bundle_conversion_decodes_each_named_inline_image_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    images = [_PNG_SIG + bytes([index]) * (5_000 + 3 * index) for index in range(3)]
    source = _write_related_bundle(
        tmp_path,
        html="".join(f'<img alt="p{i}" src="cid:p{i}@x">' for i in range(3)),
        parts=[(f"p{i}@x", f"p{i}.png", "image/png", image, "base64") for i, image in enumerate(images)],
    )
    spy = _DecodeSpy(monkeypatch)

    result, diag = convert_to_bundle_with_diagnostics(
        source,
        bundle_root=tmp_path / "cabinet",
        source_handling="copy",
        options=ConvertOptions(embed_inline_images=True, strip_signature_images=False),
    )

    assert result.success and result.markdown is not None and diag is not None
    assert diag["warnings"] == []
    markdown = result.markdown.read_text(encoding="utf-8")
    assert all(
        f"![p{i}](data:image/png;base64,{base64.b64encode(image).decode('ascii')})" in markdown
        for i, image in enumerate(images)
    )
    assert [path.read_bytes() for path in result.attachments] == images
    assert len(spy.lenient) == len(spy.raw) == len(images)


def test_reused_payloads_never_bypass_the_transfer_encoding_check() -> None:
    raw = [_inline_part("\x89PNG", filename="pic.png", content_transfer_encoding="8bit")]
    base64_parts: dict = {}

    assert len(collect_attachment_parts(raw, base64_parts=base64_parts)) == 1
    assert base64_parts == {}
    assert collect_inline_cid_data_uris_with_skips(
        raw, decoded_payloads={id(raw[0]): _PNG_SIG}
    ) == ({}, {"pic@x": "non_base64_payload"})
